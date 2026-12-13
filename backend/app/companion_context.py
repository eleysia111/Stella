"""Pin a runtime during companion reads and explicit generation."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from functools import wraps
import inspect
import json
from app.role_context import role_error


async def _try_runtime_lease(lock):
    """Bound the last-reader/queued-writer handoff, including acquisition races."""
    task = asyncio.create_task(lock.acquire())
    try:
        done, _ = await asyncio.wait({task}, timeout=0.05)
        if not done:
            raise role_error(503, "SERVICE_UNAVAILABLE", "Runtime lifecycle is busy")
        task.result()
    except BaseException:
        task.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        # Cancellation/timeout can race a successful acquisition. Its caller
        # has not joined the read group yet, so it must relinquish that lease.
        if not task.cancelled() and task.exception() is None and task.result():
            lock.release()
        raise


async def _join_read_group(service, lock):
    group = getattr(service, "_companion_read_group", None)
    if group is None:
        group = {"count": 0, "lock": lock, "gate": asyncio.Lock()}
        service._companion_read_group = group
    async with group["gate"]:
        if group["count"] == 0:
            if lock.locked():
                # Reload may hold this lock while waiting for HTTP to drain.
                raise role_error(503, "SERVICE_UNAVAILABLE", "Runtime lifecycle is busy")
            # locked() alone is insufficient: an unlocked asyncio.Lock may
            # already have a queued writer which must acquire it first.
            await _try_runtime_lease(lock)
            group["lock"] = lock
        # Readers share one pinned runtime. Serialize only lease entry,
        # never their SQL reads or provider calls.
        group["count"] += 1
    return group


def _leave_read_group(group):
    group["count"] -= 1
    if group["count"] == 0:
        group["lock"].release()


@asynccontextmanager
async def runtime_lease(service):
    """Background work (N9 schedule) pins the runtime like a request does.

    Role switch, reload and restore take the lifecycle lock, so they wait for
    the lease and a generation never runs against a half-replaced runtime.
    Raises ``503 SERVICE_UNAVAILABLE`` while a lifecycle operation is active.
    """
    lock = getattr(service, "_lifecycle_lock", None)
    if not isinstance(lock, asyncio.Lock):
        yield
        return
    group = await _join_read_group(service, lock)
    try:
        yield
    finally:
        _leave_read_group(group)


def stable_runtime_request(handler):
    """A switch/reload must not close a runtime used by an in-flight request."""
    @wraps(handler)
    async def wrapped(*args, **kwargs):
        request = kwargs["request"]
        service = getattr(request.app.state, "stella_service", None)
        lock = getattr(service, "_lifecycle_lock", None)
        if not isinstance(lock, asyncio.Lock):
            return await handler(*args, **kwargs)
        group = await _join_read_group(service, lock)
        try:
            task = asyncio.create_task(handler(*args, **kwargs))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                # Blocking work may still own the store. Join it before releasing
                # the lifetime lock, even when the HTTP client disconnects.
                while not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if not task.cancelled():
                    task.exception()
                raise
        finally:
            _leave_read_group(group)
    # Resolve annotations in the original module, not this decorator's globals.
    wrapped.__signature__ = inspect.signature(handler, eval_str=True)
    return wrapped


def read_documents(runtime, kind, scope_id, *, role_id):
    """GET paths never run DesktopStore's lazy schema migration."""
    with runtime.store.transaction() as tx:
        if tx.execute("SELECT 1 FROM sqlite_master WHERE name='desktop_documents'").fetchone() is None:
            return []
        columns = {row[1] for row in tx.execute("PRAGMA table_info(desktop_documents)")}
        if "role_id" not in columns:
            return []
        rows = tx.execute(
            "SELECT payload_json FROM desktop_documents WHERE kind=? AND scope_id=? AND role_id=? ORDER BY id",
            (kind, scope_id, role_id),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]
