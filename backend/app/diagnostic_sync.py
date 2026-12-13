"""K27 (v1.1.6): copy runtime warnings to the on-disk diagnostic index in the background.

Before this, runtime log entries reached the index only when someone opened the
diagnostics page, so warnings logged shortly before the app quit were lost. Now the
index is synced every ``app.state.diagnostic_sync_seconds`` (default 30) and once more
at shutdown. A sync is skipped while the database is being reopened (restore).
"""
from __future__ import annotations

import asyncio
import logging

from starlette.concurrency import run_in_threadpool

logger = logging.getLogger("stella_desktop_api.diagnostics")


def _sync(app) -> None:
    from app.api.v1.routes.diagnostics import _audit_item
    from app.diagnostic_index import index_for
    runtime = getattr(app.state, "stella_runtime", None)
    buffer = getattr(app.state, "runtime_log_buffer", None)
    if runtime is None or buffer is None or getattr(runtime, "store", None) is None:
        return
    index_for(runtime).sync(runtime, buffer, _audit_item)


async def sync_once(app) -> bool:
    active = getattr(app.state, "database_maintenance_active", None)
    if callable(active) and active():
        return False
    try:
        await run_in_threadpool(_sync, app)
    except Exception as exc:  # the next round tries again; logging must never break the app
        logger.warning("diagnostic_sync_failed", extra={"error_type": type(exc).__name__})
        return False
    return True


async def run(app) -> None:
    while True:
        await asyncio.sleep(max(1.0, float(app.state.diagnostic_sync_seconds)))
        await sync_once(app)
