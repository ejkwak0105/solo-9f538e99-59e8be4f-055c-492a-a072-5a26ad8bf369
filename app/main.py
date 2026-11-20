"""FastAPI application for the PostgreSQL row-lock drill."""

from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import settings
from .db import connect, ensure_schema
from .drill import DrillError, store
from .migration import (
    MAX_BACKFILL_BATCH,
    MigrationError,
    backfill_batch,
    ensure_migration_schema,
    overview as migration_overview,
    simulate_write,
)

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("lockdrill.web")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    for attempt in range(1, 31):
        try:
            ensure_schema()
            logger.info("drill schema ready")
            break
        except Exception as exc:  # database may still be starting
            logger.warning("database not ready (attempt %s): %s", attempt, exc)
            if attempt == 30:
                raise
            time.sleep(1)
    # The migration drill must not stop the row-lock drill from booting; if it
    # cannot be prepared the migration page reports the database error.
    for attempt in range(1, 11):
        try:
            ensure_migration_schema()
            logger.info("migration schema ready")
            break
        except Exception as exc:
            logger.warning(
                "migration schema not ready (attempt %s): %s", attempt, exc
            )
            if attempt == 10:
                logger.error("could not prepare the migration sample table")
            time.sleep(1)
    # Any session naming this app instance is a leftover from a previous
    # process (a restart loses the in-memory registry): end it and start clean.
    try:
        with connect(application_name="lockdrill:startup", autocommit=True) as conn:
            rows = conn.execute(
                """
                SELECT pid FROM pg_stat_activity
                WHERE application_name LIKE %s
                  AND pid <> pg_backend_pid()
                """,
                (f"{settings.session_prefix}:drill:%",),
            ).fetchall()
            for row in rows:
                conn.execute("SELECT pg_terminate_backend(%s)", (row["pid"],))
            if rows:
                logger.info("terminated %s orphaned drill session(s)", len(rows))
    except Exception:
        logger.exception("could not clean up orphaned drill sessions")
    try:
        yield
    finally:
        logger.info("shutting down: releasing drill sessions")
        store.shutdown()


app = FastAPI(title="PostgreSQL 行锁演练台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


def _json_error(exc: DrillError | MigrationError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": str(exc), "kind": type(exc).__name__},
        status_code=getattr(exc, "status_code", 400),
    )


def _resolve(drill_id: str | None):
    if drill_id is None:
        return store.active()
    return store.get(drill_id)


def _render(
    request: Request,
    *,
    drill_id: str | None = None,
    message: str | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    drill = _resolve(drill_id)
    snapshot = store.snapshot(drill) if drill is not None else None
    context: dict[str, Any] = {
        "request": request,
        "snapshot": snapshot,
        # The page token is bound to this drill round; old pages carry old
        # tokens and are rejected by the server.
        "token": drill.token if drill is not None else None,
        "recent": [store.snapshot(item) for item in store.recent()],
        "message": message,
        "error": error,
    }
    return templates.TemplateResponse(request, "index.html", context, status_code=status_code)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return _render(request)


@app.get("/drill/{drill_id}", response_class=HTMLResponse)
async def drill_page(request: Request, drill_id: str) -> HTMLResponse:
    if store.get(drill_id) is None:
        return _render(
            request,
            error="该演练记录已不存在（服务可能已重启或记录已清理），页面不再可操作。",
            status_code=410,
        )
    return _render(request, drill_id=drill_id)


@app.post("/drill/start")
async def start_drill(request: Request) -> HTMLResponse:
    try:
        drill = store.start()
    except DrillError as exc:
        return _render(request, error=f"未能开始演练：{exc}", status_code=409)
    return RedirectResponse(url=f"/drill/{drill.id}", status_code=303)


@app.post("/drill/{drill_id}/release", response_class=HTMLResponse)
async def release_form(request: Request, drill_id: str, token: str = Form(...)) -> HTMLResponse:
    try:
        store.release(drill_id, token)
    except DrillError as exc:
        return _render(request, drill_id=drill_id, error=str(exc), status_code=exc.status_code)
    return _render(
        request,
        drill_id=drill_id,
        message="解锁操作已完成，下方为以受阻更新真实提交结果作出的判定。",
    )


@app.post("/drill/{drill_id}/end", response_class=HTMLResponse)
async def end_form(request: Request, drill_id: str, token: str = Form(...)) -> HTMLResponse:
    try:
        store.end(drill_id, token)
    except DrillError as exc:
        return _render(request, drill_id=drill_id, error=str(exc), status_code=exc.status_code)
    return RedirectResponse(url="/", status_code=303)


# ---------------------------------------------------------------------------
# JSON API (used by the live poller and by automated checks)
# ---------------------------------------------------------------------------


@app.get("/api/state", response_class=JSONResponse)
async def api_state(drill_id: str | None = None) -> JSONResponse:
    active = store.active()
    drill = store.get(drill_id) if drill_id is not None else active
    return JSONResponse(
        {
            "ok": True,
            "active_drill_id": active.id if active else None,
            "drill": store.snapshot(drill) if drill is not None else None,
            "recent": [store.snapshot(item) for item in store.recent()],
        }
    )


@app.get("/api/drills/{drill_id}", response_class=JSONResponse)
async def api_drill(drill_id: str) -> JSONResponse:
    drill = store.get(drill_id)
    if drill is None:
        return _json_error(
            DrillError("该演练记录已不存在，未执行任何操作。")
        )
    return JSONResponse({"ok": True, "drill": store.snapshot(drill)})


@app.post("/api/drills/{drill_id}/release", response_class=JSONResponse)
async def api_release(drill_id: str, token: str = Form(...)) -> JSONResponse:
    try:
        result = store.release(drill_id, token)
    except DrillError as exc:
        return _json_error(exc)
    return JSONResponse(
        {
            "ok": True,
            "release": result,
            "drill": store.snapshot(store.require(drill_id)),
        }
    )


@app.post("/api/drills/{drill_id}/end", response_class=JSONResponse)
async def api_end(drill_id: str, token: str = Form(...)) -> JSONResponse:
    try:
        store.end(drill_id, token)
    except DrillError as exc:
        return _json_error(exc)
    return JSONResponse({"ok": True, "drill": store.snapshot(store.require(drill_id))})


def _render_migration(
    request: Request,
    *,
    message: str | None = None,
    error: str | None = None,
    highlight: int | None = None,
    result: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    page_error = error
    try:
        data = migration_overview()
    except MigrationError as exc:
        data = {"rows": [], "stats": {"total": 0, "backfilled": 0, "missing": 0}}
        page_error = page_error or str(exc)
        status_code = max(status_code, exc.status_code)
    context: dict[str, Any] = {
        "request": request,
        "rows": data["rows"],
        "stats": data["stats"],
        "batch_limit": data["batch_limit"],
        "max_backfill_batch": MAX_BACKFILL_BATCH,
        "highlight": highlight,
        "result": result,
        "message": message,
        "error": page_error,
    }
    return templates.TemplateResponse(
        request, "migration.html", context, status_code=status_code
    )


# ---------------------------------------------------------------------------
# Deploy-duration migration drill (seconds -> milliseconds)
# ---------------------------------------------------------------------------


@app.get("/migration", response_class=HTMLResponse)
async def migration_page(request: Request) -> HTMLResponse:
    return _render_migration(request)


@app.post("/migration/write", response_class=HTMLResponse)
async def migration_write(
    request: Request,
    deploy_no: int = Form(...),
    client: str = Form(...),
    value: int = Form(...),
) -> HTMLResponse:
    try:
        outcome = simulate_write(deploy_no, client, value)
    except MigrationError as exc:
        return _render_migration(
            request,
            error=str(exc),
            highlight=deploy_no,
            status_code=exc.status_code,
        )
    row = outcome["row"]
    version = "旧客户端（整秒）" if outcome["client"] == "legacy" else "新客户端（毫秒）"
    message = (
        f"{version}已写入部署 #{deploy_no}。"
        f"旧端实际读到 {row['legacy_read_seconds']} 秒，"
        f"新端实际读到 {row['new_read_ms']} 毫秒，"
        + ("该行毫秒值已存在。" if row["backfilled"] else "该行毫秒值仍缺失（等待补齐）。")
    )
    return _render_migration(request, message=message, highlight=deploy_no)


@app.post("/migration/backfill", response_class=HTMLResponse)
async def migration_backfill(
    request: Request,
    batch_limit: int = Form(MAX_BACKFILL_BATCH),
) -> HTMLResponse:
    try:
        result = backfill_batch(batch_limit)
    except MigrationError as exc:
        return _render_migration(request, error=str(exc), status_code=exc.status_code)
    if result["filled"]:
        message = (
            f"本批实际补齐 {result['filled']} 行，"
            f"剩余缺失 {result['remaining']} 行。"
        )
    else:
        message = (
            "本批没有可补齐的行（缺失的行可能正被其他事务锁定，"
            f"剩余缺失 {result['remaining']} 行）。"
        )
    return _render_migration(
        request, message=message, result=result, status_code=200
    )


@app.get("/api/migration/state", response_class=JSONResponse)
async def api_migration_state() -> JSONResponse:
    try:
        data = migration_overview()
    except MigrationError as exc:
        return _json_error(exc)
    return JSONResponse({"ok": True, **data})


@app.post("/api/migration/backfill", response_class=JSONResponse)
async def api_migration_backfill(batch_limit: int = Form(MAX_BACKFILL_BATCH)) -> JSONResponse:
    try:
        result = backfill_batch(batch_limit)
    except MigrationError as exc:
        return _json_error(exc)
    return JSONResponse({"ok": True, **result})


@app.post("/api/migration/write", response_class=JSONResponse)
async def api_migration_write(
    deploy_no: int = Form(...),
    client: str = Form(...),
    value: int = Form(...),
) -> JSONResponse:
    try:
        outcome = simulate_write(deploy_no, client, value)
    except MigrationError as exc:
        return _json_error(exc)
    return JSONResponse({"ok": True, **outcome})


@app.get("/healthz", response_class=JSONResponse)
async def healthz() -> JSONResponse:
    try:
        with connect(application_name="lockdrill:health", autocommit=True) as conn:
            conn.execute("SELECT 1").fetchone()
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
    active = store.active()
    return JSONResponse({"ok": True, "active_drill_id": active.id if active else None})
