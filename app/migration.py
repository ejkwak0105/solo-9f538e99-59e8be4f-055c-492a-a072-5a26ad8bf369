"""部署耗时「秒 → 毫秒」迁移演练。

旧客户端只会读写整秒列 ``duration_seconds``，新客户端写入毫秒列
``duration_ms``。迁移期间两版客户端必须同时可用：

* 毫秒列为 NULL 时，新客户端按 ``duration_seconds * 1000`` 读取；
* 新客户端写入毫秒后，同时把整秒列改成 ``floor(毫秒 / 1000)``，旧客户端
  因此读到向下取整的秒数；
* 旧客户端仍可用普通 ``UPDATE`` 只改整秒列。数据库触发器负责兼容：
  - 旧客户端写回的整秒等于原毫秒值向下取整的秒数时，保留原毫秒值
    （例如 1750 ms 被旧端写回 1 秒，仍是 1750 ms）；
  - 旧客户端改了秒数时，按整秒换算（例如改成 2 秒，毫秒变为 2000）。

补齐（backfill）只处理 ``duration_ms IS NULL`` 的行，单批最多 20 行，
用 ``FOR UPDATE SKIP LOCKED`` 跳过被其他事务锁住的行。整批在一个事务中
执行：任何一步失败都会回滚整批。迁移进度完全保存在 PostgreSQL 中，Web
重启后可以继续补齐。
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import psycopg

from .config import settings
from .db import connect

logger = logging.getLogger("lockdrill.migration")

MAX_BACKFILL_BATCH = 20
MAX_SECONDS = 2_147_483_647
MAX_MILLISECONDS = MAX_SECONDS * 1000 + 999

SAMPLE_ROW_COUNT = 30
FIRST_DEPLOY_NO = 1001
_SERVICES = ("checkout", "search", "billing", "auth", "gateway")


class MigrationError(Exception):
    """A user-facing migration page error."""

    status_code = 400

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS deploy_duration_sample (
    deploy_no integer PRIMARY KEY,
    service text NOT NULL,
    duration_seconds integer NOT NULL,
    duration_ms bigint,
    last_writer text NOT NULL DEFAULT 'seed',
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT deploy_duration_seconds_nonnegative
        CHECK (duration_seconds >= 0),
    CONSTRAINT deploy_duration_ms_nonnegative
        CHECK (duration_ms IS NULL OR duration_ms >= 0),
    -- The legacy column always holds floor(duration_ms / 1000), so a plain
    -- SELECT of the original column sees exactly what the new side wrote.
    CONSTRAINT deploy_duration_seconds_match_ms
        CHECK (duration_ms IS NULL OR duration_seconds = duration_ms / 1000)
)
"""

# Columns added after the first version of the sample table was created.
_ADD_COLUMNS_SQL = (
    "ALTER TABLE deploy_duration_sample "
    "ADD COLUMN IF NOT EXISTS duration_ms bigint",
    "ALTER TABLE deploy_duration_sample "
    "ADD COLUMN IF NOT EXISTS last_writer text NOT NULL DEFAULT 'seed'",
    "ALTER TABLE deploy_duration_sample "
    "ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now()",
)

# NOT VALID: existing rows are left alone (the migration itself does not need
# to rewrite them); every subsequent insert/update is still checked.
_ADD_CONSTRAINT_SQL = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'deploy_duration_seconds_match_ms'
          AND conrelid = 'deploy_duration_sample'::regclass
    ) THEN
        ALTER TABLE deploy_duration_sample
            ADD CONSTRAINT deploy_duration_seconds_match_ms
            CHECK (duration_ms IS NULL OR duration_seconds = duration_ms / 1000)
            NOT VALID;
    END IF;
END
$$
"""

_LEGACY_COMPAT_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION deploy_duration_legacy_compat()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    -- Only statements that leave duration_ms untouched are legacy writes of
    -- the original seconds column.  New-side writes set both columns.
    IF NEW.duration_ms IS NOT DISTINCT FROM OLD.duration_ms
       AND OLD.duration_ms IS NOT NULL THEN
        IF NEW.duration_seconds = OLD.duration_ms / 1000 THEN
            -- Legacy client wrote back the whole second it read: keep the
            -- finer value it never saw (e.g. 1750 ms + legacy 1 s = 1750 ms).
            NEW.duration_ms := OLD.duration_ms;
        ELSE
            -- Legacy client changed the second: convert whole seconds.
            NEW.duration_ms := NEW.duration_seconds::bigint * 1000;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
"""

_DEFAULT_TRIGGER_SQL = """
DO $$
BEGIN
    -- Only (re)create when missing: creating a trigger locks the table, and a
    -- long-running transaction elsewhere must not block application startup.
    IF NOT EXISTS (
        SELECT 1
        FROM pg_trigger
        WHERE tgname = 'deploy_duration_legacy_compat'
          AND tgrelid = 'deploy_duration_sample'::regclass
    ) THEN
        CREATE TRIGGER deploy_duration_legacy_compat
        BEFORE UPDATE OF duration_seconds ON deploy_duration_sample
        FOR EACH ROW
        EXECUTE FUNCTION deploy_duration_legacy_compat();
    END IF;
END
$$
"""

_INSERT_SAMPLE_SQL = """
INSERT INTO deploy_duration_sample
    (deploy_no, service, duration_seconds, last_writer)
VALUES (%s, %s, %s, 'seed')
ON CONFLICT (deploy_no) DO NOTHING
"""


def ensure_migration_schema() -> None:
    """Create/upgrade and seed the sample table.  Safe to call on every boot."""
    with connect(application_name=f"{settings.session_prefix}:migration-setup") as conn:
        conn.execute(_CREATE_TABLE_SQL)
        for statement in _ADD_COLUMNS_SQL:
            conn.execute(statement)
        conn.execute(_LEGACY_COMPAT_FUNCTION_SQL)
        conn.execute(_DEFAULT_TRIGGER_SQL)
        conn.execute(_ADD_CONSTRAINT_SQL)
        # Old records deliberately have no millisecond value yet.  Existing
        # rows (including already backfilled ones) are never touched, so a
        # restart resumes where the previous process stopped.
        sample = [
            (
                FIRST_DEPLOY_NO + index,
                _SERVICES[index % len(_SERVICES)],
                (index * 7) % 31,
            )
            for index in range(SAMPLE_ROW_COUNT)
        ]
        with conn.cursor() as cur:
            cur.executemany(_INSERT_SAMPLE_SQL, sample)
        conn.commit()


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

# Both read shapes are computed by PostgreSQL from the stored row:
# * legacy: floor(ms / 1000) when the row is migrated, otherwise seconds;
# * new:    ms when present, otherwise seconds * 1000.
_SELECT_COLUMNS = """
    deploy_no,
    service,
    duration_seconds,
    duration_ms,
    (duration_ms IS NOT NULL) AS backfilled,
    duration_seconds AS legacy_read_seconds,
    COALESCE(duration_ms, duration_seconds::bigint * 1000) AS new_read_ms,
    last_writer,
    updated_at
"""

_ROWS_SQL = f"""
SELECT {_SELECT_COLUMNS}
FROM deploy_duration_sample
ORDER BY deploy_no
"""

_ROW_SQL = f"""
SELECT {_SELECT_COLUMNS}
FROM deploy_duration_sample
WHERE deploy_no = %(deploy_no)s
"""

_STATS_SQL = """
SELECT count(*) AS total,
       count(*) FILTER (WHERE duration_ms IS NOT NULL) AS backfilled,
       count(*) FILTER (WHERE duration_ms IS NULL) AS missing
FROM deploy_duration_sample
"""


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    return str(value)


def _row_payload(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def overview() -> dict[str, Any]:
    """Current sample rows plus overall backfill statistics."""
    try:
        with connect(application_name=f"{settings.session_prefix}:migration") as conn:
            rows = conn.execute(_ROWS_SQL).fetchall()
            stats = conn.execute(_STATS_SQL).fetchone()
    except psycopg.Error as exc:
        raise MigrationError(
            f"读取迁移样例表失败：{_db_message(exc)}", 500
        ) from exc
    return {
        "rows": [_row_payload(row) for row in rows],
        "stats": dict(stats),
        "batch_limit": MAX_BACKFILL_BATCH,
    }


# ---------------------------------------------------------------------------
# Client simulations
# ---------------------------------------------------------------------------

# Deliberately plain SQL: this is what an old client still runs.  The trigger
# on duration_seconds handles the millisecond column for us.
_LEGACY_WRITE_SQL = """
UPDATE deploy_duration_sample
SET duration_seconds = %(seconds)s,
    last_writer = 'legacy',
    updated_at = now()
WHERE deploy_no = %(deploy_no)s
RETURNING deploy_no
"""

# The new client writes milliseconds and keeps the original seconds column at
# floor(ms / 1000), so an old client reading that column sees whole seconds.
_NEW_WRITE_SQL = """
UPDATE deploy_duration_sample
SET duration_ms = %(ms)s,
    duration_seconds = (%(ms)s::bigint / 1000)::integer,
    last_writer = 'new',
    updated_at = now()
WHERE deploy_no = %(deploy_no)s
RETURNING deploy_no
"""


def simulate_write(deploy_no: int, client: str, value: int) -> dict[str, Any]:
    """Write through one client version and return both sides' actual reads."""
    if client not in ("legacy", "new"):
        raise MigrationError("client 必须是 legacy 或 new。")
    if not isinstance(value, int) or isinstance(value, bool):
        raise MigrationError("写入值必须是整数。")
    if value < 0:
        raise MigrationError("写入值不能为负数。")

    if client == "legacy":
        if value > MAX_SECONDS:
            raise MigrationError(f"整秒值不能超过 {MAX_SECONDS}。")
        sql = _LEGACY_WRITE_SQL
        params = {"deploy_no": deploy_no, "seconds": value}
    else:
        if value > MAX_MILLISECONDS:
            raise MigrationError(f"毫秒值不能超过 {MAX_MILLISECONDS}。")
        sql = _NEW_WRITE_SQL
        params = {"deploy_no": deploy_no, "ms": value}

    try:
        with connect(
            application_name=f"{settings.session_prefix}:migration-write"
        ) as conn:
            try:
                with conn.transaction():
                    # Do not let the drill page hang behind another session.
                    conn.execute(
                        "SELECT set_config('lock_timeout', %s, true)",
                        (f"{settings.migration_lock_timeout_ms}ms",),
                    )
                    updated = conn.execute(sql, params).fetchone()
                    if updated is None:
                        raise MigrationError(
                            f"部署编号 {deploy_no} 不在样例表中。", 404
                        )
                    row = conn.execute(
                        _ROW_SQL, {"deploy_no": deploy_no}
                    ).fetchone()
            except MigrationError:
                raise
            except psycopg.errors.LockNotAvailable as exc:
                raise MigrationError(
                    f"部署编号 {deploy_no} 正被其他事务锁定，本次写入未生效。",
                    409,
                ) from exc
            except psycopg.Error as exc:
                raise MigrationError(
                    f"写入失败，已回滚：{_db_message(exc)}", 500
                ) from exc
    except psycopg.Error as exc:  # connection-level failure
        raise MigrationError(
            f"写入失败，数据库连接异常：{_db_message(exc)}", 503
        ) from exc

    return {
        "client": client,
        "value": value,
        "row": _row_payload(row),
    }


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------

# One statement, one transaction:
# * pick at most N rows that still lack milliseconds, locking them;
# * SKIP LOCKED leaves rows held by other transactions for a later batch
#   (they remain NULL, so the next batch can still pick them up);
# * re-check duration_ms IS NULL in the update so a value written by the new
#   client while the batch is running is never overwritten;
# * RETURNING gives the number of rows this batch actually filled.
_BACKFILL_SQL = """
WITH picked AS MATERIALIZED (
    SELECT deploy_no
    FROM deploy_duration_sample
    WHERE duration_ms IS NULL
    ORDER BY deploy_no
    LIMIT %(limit)s
    FOR UPDATE SKIP LOCKED
), filled AS (
    UPDATE deploy_duration_sample AS target
    SET duration_ms = target.duration_seconds::bigint * 1000,
        last_writer = 'backfill',
        updated_at = now()
    FROM picked
    WHERE target.deploy_no = picked.deploy_no
      AND target.duration_ms IS NULL
    RETURNING target.deploy_no, target.duration_ms
)
SELECT deploy_no, duration_ms
FROM filled
ORDER BY deploy_no
"""


def backfill_batch(limit: int = MAX_BACKFILL_BATCH) -> dict[str, Any]:
    """Backfill one batch (never more than 20 rows), all-or-nothing."""
    try:
        requested = int(limit)
    except (TypeError, ValueError) as exc:
        raise MigrationError("补齐行数必须是整数。") from exc
    batch_limit = min(max(requested, 1), MAX_BACKFILL_BATCH)

    try:
        with connect(
            application_name=f"{settings.session_prefix}:migration-backfill"
        ) as conn:
            try:
                with conn.transaction():
                    filled_rows = conn.execute(
                        _BACKFILL_SQL, {"limit": batch_limit}
                    ).fetchall()
                    stats = conn.execute(_STATS_SQL).fetchone()
            except Exception as exc:  # anything at all: the transaction rolls back
                raise MigrationError(
                    "补齐失败，整批已回滚：" + _db_message(exc), 500
                ) from exc
    except MigrationError:
        raise
    except psycopg.Error as exc:  # connection-level failure
        raise MigrationError(
            f"补齐失败，数据库连接异常：{_db_message(exc)}", 503
        ) from exc

    filled = [
        {"deploy_no": row["deploy_no"], "duration_ms": row["duration_ms"]}
        for row in filled_rows
    ]
    return {
        "filled": len(filled),
        "filled_rows": filled,
        "remaining": stats["missing"],
        "stats": dict(stats),
        "batch_limit": batch_limit,
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _db_message(exc: BaseException) -> str:
    if isinstance(exc, psycopg.Error):
        primary = exc.diag.message_primary if exc.diag is not None else None
        message = (primary or str(exc)).strip() or type(exc).__name__
        if exc.sqlstate:
            return f"{message}（SQLSTATE {exc.sqlstate}）"
        return message
    return f"{type(exc).__name__}: {exc}"
