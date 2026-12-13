"""Persistent role-scoped event feed behind ``GET /api/v1/events/stream`` (N8 §6).

Producers (Core's event sink, the channel manager) may run on the event loop or
on worker threads; ``submit`` only queues. One writer task persists batches in a
worker thread, so no producer ever enters ``store.transaction()`` on the loop.
Events are kept at least 24 hours; a cursor older than the retained range is
reported as ``EVENT_CURSOR_EXPIRED`` instead of being silently skipped.
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.concurrency import run_in_threadpool

PROJECT_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
RETENTION = timedelta(hours=24)
INBOUND_TEXT_LIMIT = 500
REPLY_PREVIEW_LIMIT = 200
EVENT_NAMES = frozenset({
    "channel.status_changed", "wechat.inbound_message", "wechat.reply_sent", "memory.written",
    "mood.changed", "schedule.changed", "run.log",
})
WRITE_ATTEMPTS = 3
_CURSOR = re.compile(r"^evt_([1-9][0-9]{0,17})$")
logger = logging.getLogger("stella.event_feed")


class EventCursorError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def now_text() -> str:
    return datetime.now(PROJECT_TZ).isoformat(timespec="seconds")


def truncate(text: str, limit: int) -> tuple[str, bool]:
    value = str(text or "")
    return (value, False) if len(value) <= limit else (value[:limit], True)


def parse_cursor(value: str | None) -> int | None:
    if value is None or value == "":
        return None
    match = _CURSOR.fullmatch(value.strip())
    if match is None:
        raise EventCursorError("INVALID_INPUT")
    return int(match.group(1))


class EventFeed:
    def __init__(self, app) -> None:
        self.app = app
        self._pending: queue.SimpleQueue = queue.SimpleQueue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._changed: asyncio.Condition | None = None
        self._writer: asyncio.Task | None = None
        self._schema_connection = None
        self._lock = threading.Lock()
        self._retry: list[tuple] = []          # (event, role_id, scope_id, data_json, attempts)
        self._flush_lock: asyncio.Lock | None = None

    # -- storage (worker threads only) -------------------------------------------------
    def _store(self):
        runtime = getattr(self.app.state, "stella_runtime", None)
        if runtime is None:
            raise RuntimeError("event_feed_runtime_unavailable")
        return runtime.store

    def _schema(self, tx) -> None:
        if self._schema_connection is tx:
            return
        tx.execute("""CREATE TABLE IF NOT EXISTS channel_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            role_id TEXT NOT NULL,
            scope_id TEXT,
            data_json TEXT NOT NULL,
            created_epoch REAL NOT NULL)""")
        tx.execute("CREATE INDEX IF NOT EXISTS idx_channel_events_role ON channel_events(role_id, seq)")
        tx.execute("""CREATE TABLE IF NOT EXISTS channel_event_meta (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            pruned_through INTEGER NOT NULL DEFAULT 0)""")
        tx.execute("INSERT OR IGNORE INTO channel_event_meta(singleton, pruned_through) VALUES(1, 0)")
        self._schema_connection = tx

    def write_batch(self, items: list[tuple[str, str, str | None, dict]]) -> None:
        cutoff = (datetime.now(timezone.utc) - RETENTION).timestamp()
        with self._lock, self._store().transaction() as tx:
            self._schema(tx)
            for event, role_id, scope_id, data_json, _attempts in items:
                tx.execute("INSERT INTO channel_events(event,occurred_at,role_id,scope_id,data_json,created_epoch) "
                           "VALUES(?,?,?,?,?,?)", (event, now_text(), role_id, scope_id, data_json,
                                                  datetime.now(timezone.utc).timestamp()))
            expired = tx.execute("SELECT MAX(seq) FROM channel_events WHERE created_epoch < ?", (cutoff,)).fetchone()[0]
            if expired is not None:
                tx.execute("DELETE FROM channel_events WHERE seq <= ?", (expired,))
                tx.execute("UPDATE channel_event_meta SET pruned_through=MAX(pruned_through, ?) WHERE singleton=1",
                           (expired,))

    def read(self, *, role_id: str, scope_id: str | None, after: int | None, limit: int = 100) -> tuple[list[dict], int]:
        """Events after the cursor for one role (optionally one scope) and the new cursor."""
        with self._lock, self._store().transaction() as tx:
            self._schema(tx)
            pruned, latest = tx.execute(
                "SELECT m.pruned_through, (SELECT COALESCE(MAX(seq), 0) FROM channel_events) "
                "FROM channel_event_meta m WHERE m.singleton=1").fetchone()
            if after is None:
                return [], max(int(latest), int(pruned))
            if after < pruned:
                raise EventCursorError("EVENT_CURSOR_EXPIRED")
            if after > max(int(latest), int(pruned)):
                # A cursor from before a backup restore: the client must resync.
                raise EventCursorError("EVENT_CURSOR_EXPIRED")
            # Role filtering happens in SQL: another role's rows never leave the store.
            rows = tx.execute(
                "SELECT seq,event,occurred_at,role_id,scope_id,data_json FROM channel_events "
                "WHERE seq > ? AND role_id = ? AND (? IS NULL OR scope_id IS NULL OR scope_id = ?) "
                "ORDER BY seq LIMIT ?", (after, role_id, scope_id, scope_id, limit)).fetchall()
        items = [{"id": f"evt_{row[0]}", "event": row[1], "occurred_at": row[2], "role_id": row[3],
                  "scope_id": row[4], "data": json.loads(row[5])} for row in rows]
        # Fewer rows than the limit means every matching row up to ``latest`` was
        # read; other roles' rows cannot trap the reader behind them.
        cursor = int(rows[-1][0]) if len(rows) == limit else max(int(latest), after)
        return items, cursor

    # -- producers ---------------------------------------------------------------------
    def submit(self, event: str, *, role_id: str, scope_id: str | None, data: dict[str, Any]) -> None:
        if event not in EVENT_NAMES or not isinstance(role_id, str) or not role_id:
            return
        try:
            # Serialize now: one bad payload is dropped alone, never its whole batch.
            data_json = json.dumps(data, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            logger.warning("channel_event_write_failed error_type=%s", type(exc).__name__)
            return
        self._pending.put((event, role_id, scope_id, data_json, 0))
        loop, wake = self._loop, self._wake
        if loop is not None and wake is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:
                pass

    def _drain(self) -> list:
        items, self._retry = self._retry, []
        while True:
            try:
                items.append(self._pending.get_nowait())
            except queue.Empty:
                return items

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        if self._writer is not None and self._loop is loop and not self._writer.done():
            return
        # A new lifespan (e.g. a second test client) runs on a new loop.
        self._loop = loop
        self._wake = asyncio.Event()
        self._changed = asyncio.Condition()
        self._flush_lock = asyncio.Lock()
        self._writer = asyncio.create_task(self._run(), name="stella-event-feed-writer")
        if not self._pending.empty():
            self._wake.set()

    async def _run(self) -> None:
        assert self._wake is not None
        while True:
            await self._wake.wait()
            self._wake.clear()
            await self.flush()

    async def flush(self) -> None:
        lock = self._flush_lock
        if lock is None or self._loop is not asyncio.get_running_loop():
            lock = self._flush_lock = asyncio.Lock()
        # One flush at a time so sequence numbers follow drain order.
        async with lock:
            items = self._drain()
            if not items:
                return
            try:
                await run_in_threadpool(self.write_batch, items)
            except Exception as exc:
                logger.warning("channel_event_write_failed error_type=%s", type(exc).__name__)
                # Transient (e.g. database maintenance): keep the batch, bounded.
                self._retry = [(*item[:4], item[4] + 1) for item in items if item[4] + 1 < WRITE_ATTEMPTS] + self._retry
                if self._retry and self._wake is not None and self._loop is not None and not self._loop.is_closed():
                    self._loop.call_later(0.5, self._wake.set)
                return
        if self._changed is not None:
            async with self._changed:
                self._changed.notify_all()

    async def wait_for_change(self, timeout: float) -> None:
        if self._changed is None:
            await asyncio.sleep(timeout)
            return
        async with self._changed:
            try:
                await asyncio.wait_for(self._changed.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    async def stop(self) -> None:
        task, self._writer = self._writer, None
        if task is not None and self._loop is asyncio.get_running_loop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.flush()
