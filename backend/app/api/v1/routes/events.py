"""``GET /api/v1/events/stream`` — role-scoped SSE with ``Last-Event-ID`` resume (N8 §6)."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.desktop import runtime_for
from app.event_feed import EventCursorError, parse_cursor
from app.role_context import require_role_context

router = APIRouter(prefix="/events", tags=["events"])
HEARTBEAT_SECONDS = 15.0
WAIT_SECONDS = 1.0


def _sse(event_id: str | None, name: str, payload: dict) -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return head + f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _cursor_error(error: EventCursorError) -> HTTPException:
    if error.code == "EVENT_CURSOR_EXPIRED":
        return HTTPException(410, detail={"code": "EVENT_CURSOR_EXPIRED"})
    return HTTPException(422, detail={"code": "INVALID_INPUT", "field": "Last-Event-ID"})


@router.get("/stream")
async def stream(request: Request, role_id: str = Query(..., min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$"),
                 scope_id: str | None = Query(None, min_length=1, max_length=128)):
    runtime_for(request)
    feed = getattr(request.app.state, "event_feed", None)
    if feed is None:
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    # The caller's role and scope are checked as requested; the active role never substitutes.
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,) if scope_id else ())
    try:
        cursor = parse_cursor(request.headers.get("Last-Event-ID"))
    except EventCursorError as error:
        raise _cursor_error(error) from None
    await feed.flush()
    try:
        # Preflight before HTTP 200 so an expired cursor is a real 410.
        first, position = await run_in_threadpool(lambda: feed.read(role_id=role_id, scope_id=scope_id,
                                                                    after=cursor))
    except EventCursorError as error:
        raise _cursor_error(error) from None

    # Tests bound the otherwise endless stream (count of business events, wall time).
    limit = getattr(request.app.state, "event_stream_limit", None)
    deadline = getattr(request.app.state, "event_stream_deadline_seconds", None)
    started = time.monotonic()

    async def body():
        nonlocal position
        sent = 0
        yield _sse(f"evt_{position}" if position else None, "stream.ready",
                   {"role_id": role_id, "scope_id": scope_id, "cursor": f"evt_{position}" if position else None})
        pending = first
        heartbeat = time.monotonic()
        while True:
            for item in pending:
                yield _sse(item["id"], item["event"], item)
                sent += 1
                heartbeat = time.monotonic()
                if limit is not None and sent >= limit:
                    return
            if deadline is not None and time.monotonic() - started > deadline:
                return
            if await request.is_disconnected():
                return
            if time.monotonic() - heartbeat >= HEARTBEAT_SECONDS:
                yield ": heartbeat\n\n"
                heartbeat = time.monotonic()
            wait = WAIT_SECONDS
            if deadline is not None:
                wait = max(0.01, min(wait, deadline - (time.monotonic() - started)))
            await feed.wait_for_change(wait)
            try:
                pending, position = await run_in_threadpool(
                    lambda: feed.read(role_id=role_id, scope_id=scope_id, after=position))
            except EventCursorError:
                yield _sse(None, "stream.error", {"code": "EVENT_CURSOR_EXPIRED"})
                return

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


__all__ = ["router"]
