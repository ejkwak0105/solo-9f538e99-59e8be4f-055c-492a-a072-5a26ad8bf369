"""End-to-end tests for the seconds -> milliseconds migration drill.

Like ``test_drill.py`` this needs a real PostgreSQL via ``TEST_DATABASE_URL``.
The suite provisions its own role/database so it cannot disturb the row-lock
tests.
"""

from __future__ import annotations

import importlib
import os
import sys

import psycopg
import pytest
from fastapi.testclient import TestClient

from dbhelpers import provision

ADMIN_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not ADMIN_URL, reason="TEST_DATABASE_URL not set; real-database tests skipped"
)

ROLE = "migration_drill_test"
PASSWORD = "migration_drill_test"
DB = "migration_drill_test"


@pytest.fixture(scope="session")
def database_url() -> str:
    assert ADMIN_URL
    return provision(ADMIN_URL, ROLE, PASSWORD, DB)


def _load_app(database_url: str):
    for name in list(sys.modules):
        if name.startswith("app."):
            del sys.modules[name]
    import app.config
    import app.db
    import app.migration
    import app.main

    importlib.reload(app.config)
    importlib.reload(app.db)
    app.migration = importlib.reload(app.migration)
    app.main = importlib.reload(app.main)
    return app


@pytest.fixture()
def web(database_url, monkeypatch):
    """Fresh app + sample table, mimicking an application restart per test."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("MIGRATION_LOCK_TIMEOUT_MS", "1500")
    app = _load_app(database_url)
    client = TestClient(app.main.app)
    with client:
        # Start every test from a deterministic sample table.
        with psycopg.connect(database_url, autocommit=True) as conn:
            conn.execute("TRUNCATE deploy_duration_sample")
        app.migration.ensure_migration_schema()
        yield client, app


@pytest.fixture()
def admin(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        yield conn


def _state(client) -> dict:
    res = client.get("/api/migration/state")
    assert res.status_code == 200, res.text
    return res.json()


def _write(client, deploy_no: int, value: int, client_version: str) -> dict:
    res = client.post(
        "/api/migration/write",
        data={"deploy_no": deploy_no, "client": client_version, "value": value},
    )
    assert res.status_code == 200, res.text
    return res.json()


def _row(state: dict, deploy_no: int) -> dict:
    return next(row for row in state["rows"] if row["deploy_no"] == deploy_no)


def _missing(admin) -> int:
    return admin.execute(
        "SELECT count(*) FROM deploy_duration_sample WHERE duration_ms IS NULL"
    ).fetchone()[0]


def test_new_write_is_read_as_floor_seconds_by_legacy(web):
    client, _app = web
    state = _state(client)
    assert state["stats"]["missing"] == state["stats"]["total"] > 0

    out = _write(client, 1001, 1750, "new")
    row = out["row"]
    assert row["duration_seconds"] == 1
    assert row["duration_ms"] == 1750
    assert row["backfilled"] is True
    # Actual reads for both clients, computed from the stored row.
    assert row["legacy_read_seconds"] == 1
    assert row["new_read_ms"] == 1750
    assert _state(client)["stats"]["missing"] == 29


def test_legacy_writeback_keeps_milliseconds_and_changed_seconds_convert(web):
    client, _app = web
    _write(client, 1002, 1750, "new")

    # Old client still runs a plain UPDATE of the seconds column.
    row = _write(client, 1002, 1, "legacy")["row"]
    assert row["duration_ms"] == 1750, "writing back the same second must keep 1750 ms"
    assert row["new_read_ms"] == 1750
    assert row["legacy_read_seconds"] == 1

    # Changing the second means the old client really changed the duration.
    row = _write(client, 1002, 2, "legacy")["row"]
    assert row["duration_ms"] == 2000
    assert row["new_read_ms"] == 2000
    assert row["duration_seconds"] == 2


def test_legacy_write_on_missing_row_stays_missing(web):
    client, _app = web
    row = _write(client, 1003, 7, "legacy")["row"]
    assert row["duration_seconds"] == 7
    assert row["duration_ms"] is None
    assert row["backfilled"] is False
    # New client falls back to seconds * 1000 while ms is NULL.
    assert row["new_read_ms"] == 7000


def test_backfill_is_capped_at_20_and_reports_real_counts(web):
    client, _app = web
    first = client.post("/api/migration/backfill", data={"batch_limit": 100})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["batch_limit"] == 20
    assert body["filled"] == 20
    assert body["remaining"] == 10
    assert len(body["filled_rows"]) == 20
    assert all(row["duration_ms"] == row["duration_ms"] // 1000 * 1000 for row in body["filled_rows"])

    second = client.post("/api/migration/backfill").json()
    assert second["filled"] == 10
    assert second["remaining"] == 0

    third = client.post("/api/migration/backfill").json()
    assert third["filled"] == 0
    assert third["remaining"] == 0

    stats = _state(client)["stats"]
    assert stats == {"total": 30, "backfilled": 30, "missing": 0}


def test_backfill_skips_locked_rows_and_later_batch_fills_them(web, database_url):
    client, _app = web
    locker = psycopg.connect(database_url, autocommit=False)
    try:
        locker.execute(
            "SELECT 1 FROM deploy_duration_sample WHERE deploy_no = 1001 FOR UPDATE"
        )
        first = client.post("/api/migration/backfill").json()
        assert first["filled"] == 20
        assert 1001 not in [row["deploy_no"] for row in first["filled_rows"]]
        assert _missing_with(database_url) >= 10

        # A later batch (still while the row is locked) can still fill others.
        second = client.post("/api/migration/backfill").json()
        assert second["filled"] == 9
        assert second["remaining"] == 1
        assert _state(client)["rows"][0]["backfilled"] is False
    finally:
        locker.rollback()
        locker.close()

    third = client.post("/api/migration/backfill").json()
    assert third["filled"] == 1
    assert third["remaining"] == 0
    assert _state(client)["rows"][0]["backfilled"] is True


def _missing_with(database_url: str) -> int:
    with psycopg.connect(database_url, autocommit=True) as conn:
        return conn.execute(
            "SELECT count(*) FROM deploy_duration_sample WHERE duration_ms IS NULL"
        ).fetchone()[0]


def test_backfill_never_overwrites_milliseconds_that_arrived_meanwhile(web):
    client, _app = web
    # A new-client write lands before the backfill runs: that row is complete
    # and must keep its exact milliseconds, not be "normalised" from seconds.
    _write(client, 1005, 1750, "new")
    client.post("/api/migration/backfill")
    state = _state(client)
    row = _row(state, 1005)
    assert row["duration_ms"] == 1750
    assert row["duration_seconds"] == 1
    # And its value does not silently change when the rest is backfilled.
    assert row["last_writer"] == "new"


def test_failed_batch_reports_error_and_rolls_back_whole_batch(web, admin):
    client, _app = web
    admin.execute(
        """
        CREATE OR REPLACE FUNCTION migration_test_boom()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.deploy_no = 1004 THEN
                RAISE EXCEPTION 'simulated failure on 1004';
            END IF;
            RETURN NEW;
        END $$;
        """
    )
    admin.execute(
        "CREATE TRIGGER migration_test_boom BEFORE UPDATE ON deploy_duration_sample "
        "FOR EACH ROW EXECUTE FUNCTION migration_test_boom()"
    )
    try:
        res = client.post("/api/migration/backfill")
        assert res.status_code == 500
        body = res.json()
        assert body["ok"] is False
        assert "整批已回滚" in body["error"]
        assert _missing(admin) == 30, "no row may be filled when the batch fails"

        page = client.post("/migration/backfill")
        assert page.status_code == 500
        assert "整批已回滚" in page.text
        assert _missing(admin) == 30
    finally:
        admin.execute(
            "DROP TRIGGER migration_test_boom ON deploy_duration_sample"
        )
        admin.execute("DROP FUNCTION migration_test_boom()")


def test_progress_survives_web_restart(web, database_url, monkeypatch):
    client, _app = web
    first = client.post("/api/migration/backfill").json()
    assert first["filled"] == 20 and first["remaining"] == 10

    # Simulate restarting the web process: in-memory state is gone, but the
    # migration progress lives in PostgreSQL.
    app = _load_app(database_url)
    with TestClient(app.main.app) as restarted:
        state = _state(restarted)
        assert state["stats"]["backfilled"] == 20
        assert state["stats"]["missing"] == 10
        second = restarted.post("/api/migration/backfill").json()
        assert second["filled"] == 10
        assert second["remaining"] == 0


def test_plain_sql_legacy_update_keeps_milliseconds(web, database_url):
    """An old client is just plain SQL; no helper code is involved."""
    client, _app = web
    _write(client, 1007, 1750, "new")

    with psycopg.connect(database_url, autocommit=True) as conn:
        # Exactly what an old client still runs: touch the seconds column only.
        conn.execute(
            "UPDATE deploy_duration_sample SET duration_seconds = 1 "
            "WHERE deploy_no = 1007"
        )
        stored = conn.execute(
            "SELECT duration_seconds, duration_ms FROM deploy_duration_sample "
            "WHERE deploy_no = 1007"
        ).fetchone()
        assert stored == (1, 1750)

        conn.execute(
            "UPDATE deploy_duration_sample SET duration_seconds = 2 "
            "WHERE deploy_no = 1007"
        )
        stored = conn.execute(
            "SELECT duration_seconds, duration_ms FROM deploy_duration_sample "
            "WHERE deploy_no = 1007"
        ).fetchone()
        assert stored == (2, 2000)

    assert _row(_state(client), 1007)["new_read_ms"] == 2000


def test_page_shows_rows_reads_and_backfill_result(web):
    client, _app = web
    _write(client, 1006, 1750, "new")
    page = client.get("/migration")
    assert page.status_code == 200
    html = page.text
    assert "deploy_duration_sample" in html
    assert "#1006" in html
    assert "1750 ms" in html
    assert "已补齐" in html and "未补齐" in html

    res = client.post(
        "/migration/backfill", data={"batch_limit": 5}, follow_redirects=True
    )
    assert res.status_code == 200
    assert "本批实际补齐 5 行" in res.text
    assert "剩余缺失 24 行" in res.text


def test_write_form_reports_missing_row_and_keeps_table_unchanged(web, admin):
    client, _app = web
    res = client.post(
        "/migration/write",
        data={"deploy_no": 999999, "client": "new", "value": 1},
    )
    assert res.status_code == 404
    assert "不在样例表中" in res.text
    assert _missing(admin) == 30
