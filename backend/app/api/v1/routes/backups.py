from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import envelope, runtime_for

router = APIRouter(prefix="/config/backup", tags=["configuration backups"])
BACKUP_ID = re.compile(r"^stella-[0-9]{8}-[0-9]{6}(?:-[0-9a-f]{8})?$")
PROJECT_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
BACKUP_KINDS = frozenset({"manual", "auto", "rollback"})
SOURCE_LOCK = threading.RLock()
RESTORE_INTENT = ".restore-source-intent.json"


async def _finish_restore_after_cancellation(coordinator, target: Path):
    task = asyncio.create_task(coordinator(target), name="stella-database-restore")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        # Shield every cleanup await too: repeated cancellation must not release
        # the maintenance barrier while an uncancellable worker is still writing.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        try:
            task.result()
        except BaseException as restore_error:
            raise cancelled from restore_error
        raise


def _backup_directory(runtime) -> Path:
    store_path = Path(runtime.store.path)
    if str(store_path) == ":memory:":
        raise HTTPException(409, "Persistent SQLite backups are unavailable for an in-memory Core store")
    root = store_path.parent / "backups"
    if root.is_symlink() or bool(getattr(root, "is_junction", lambda: False)()):
        raise HTTPException(422, "Backup directory must not be a link")
    return root


def _source_path(root: Path, backup_id: str) -> Path:
    if not BACKUP_ID.fullmatch(backup_id):
        raise ValueError("invalid_backup_id")
    return root / f"{backup_id}.source.json"


def _atomic_source_json(root: Path, destination: Path, value: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".backup-source-", dir=root)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        # Atomic replacement never follows a pre-existing metadata symlink.
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _write_kind(root: Path, backup_id: str, kind: str) -> None:
    if kind not in BACKUP_KINDS:
        raise ValueError("invalid_backup_kind")
    _atomic_source_json(root, _source_path(root, backup_id), {"version": 1, "kind": kind})


def _read_restore_intent(root: Path) -> set[str] | None:
    path = root / RESTORE_INTENT
    if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()):
        raise ValueError("invalid_restore_source_intent")
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError("invalid_restore_source_intent")
    with path.open("rb") as stream:
        raw = stream.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("invalid_restore_source_intent")
    value = json.loads(raw)
    before = value.get("before") if isinstance(value, dict) else None
    if (not isinstance(value, dict) or set(value) != {"version", "before"}
            or type(value["version"]) is not int or value["version"] != 1
            or not isinstance(before, list) or len(before) > 10000
            or any(not isinstance(item, str) or not BACKUP_ID.fullmatch(item) for item in before)):
        raise ValueError("invalid_restore_source_intent")
    return set(before)


def _read_kind(root: Path, backup_id: str) -> tuple[str, str | None]:
    path = _source_path(root, backup_id)
    if not path.exists() and not path.is_symlink():
        return "manual", "备份来源未记录，按手动备份兼容显示。"
    try:
        if path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)()) or not path.is_file():
            raise ValueError("invalid_backup_metadata")
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise ValueError("invalid_backup_metadata")
        value = json.loads(raw)
        if (not isinstance(value, dict) or type(value.get("version")) is not int
                or value["version"] != 1 or value.get("kind") not in BACKUP_KINDS):
            raise ValueError("invalid_backup_metadata")
        return value["kind"], None
    except (OSError, ValueError, TypeError):
        return "manual", "备份来源元数据无效，按手动备份兼容显示。"


def _snapshot_paths(root: Path) -> dict[str, Path]:
    return {path.stem: path for path in root.glob("stella-*.sqlite3")
            if BACKUP_ID.fullmatch(path.stem) and not path.is_symlink() and path.is_file()
            and path.resolve().parent == root.resolve()}


def _reconcile_restore_sources(root: Path) -> tuple[set[str], bool]:
    """Retry sidecars; the durable intent remains authoritative until all finish."""
    with SOURCE_LOCK:
        before = _read_restore_intent(root)
        if before is None:
            return set(), True
        rollback_ids = {backup_id for backup_id, path in _snapshot_paths(root).items()
                        if backup_id not in before and _verify_snapshot(path)}
        complete = True
        for backup_id in rollback_ids:
            try:
                _write_kind(root, backup_id, "rollback")
            except Exception:
                complete = False
        if complete:
            try:
                (root / RESTORE_INTENT).unlink(missing_ok=True)
            except OSError:
                complete = False
        return rollback_ids, complete


def _settle_restore_sources(root: Path) -> None:
    try:
        _ids, complete = _reconcile_restore_sources(root)
        if not complete:
            raise OSError("restore_source_metadata_pending")
    except (OSError, ValueError, TypeError):
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"}) from None


def _prepare_restore_sources(root: Path, desktop) -> None:
    with SOURCE_LOCK:
        _settle_restore_sources(root)
        # Preserve legacy DB-only onboarding before overwriting the business DB.
        if desktop is not None:
            desktop.onboarding_complete(False)
        before = sorted(_snapshot_paths(root))
        if len(before) > 10000:
            raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
        _atomic_source_json(root, root / RESTORE_INTENT, {"version": 1, "before": before})


async def _restore_with_source_receipt(coordinator, target: Path, root: Path, desktop):
    await run_in_threadpool(_prepare_restore_sources, root, desktop)
    try:
        return await coordinator(target)
    finally:
        try:
            await run_in_threadpool(_reconcile_restore_sources, root)
        except Exception:
            # The prewritten intent is retry evidence. Bookkeeping failure must
            # not change the result of an already completed database restore.
            pass


def _backup_id() -> str:
    from uuid import uuid4
    return datetime.now(timezone.utc).strftime("stella-%Y%m%d-%H%M%S-") + uuid4().hex[:8]


def _create(runtime) -> dict:
    with SOURCE_LOCK:
        _settle_restore_sources(_backup_directory(runtime))
        return _create_snapshot(runtime)


def _create_snapshot(runtime) -> dict:
    root = _backup_directory(runtime)
    backup_id = _backup_id()
    target = root / f"{backup_id}.sqlite3"
    runtime.store.backup(target)
    try:
        with closing(sqlite3.connect(f"file:{target.as_posix()}?mode=ro", uri=True)) as conn:
            result = conn.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise HTTPException(500, "SQLite backup integrity check failed")
        _write_kind(root, backup_id, "manual")
    except Exception:
        target.unlink(missing_ok=True)
        raise
    source_size = Path(runtime.store.path).stat().st_size
    return {"backup_id": backup_id, "backup_path": str(target), "kind": "manual", "timestamp": datetime.fromtimestamp(target.stat().st_mtime, PROJECT_TZ).isoformat(timespec="seconds"),
            "database_size_bytes": source_size, "backup_size_bytes": target.stat().st_size}


def _list(runtime) -> list[dict]:
    root = _backup_directory(runtime)
    if not root.exists():
        return []
    try:
        pending_rollback, _complete = _reconcile_restore_sources(root)
    except (OSError, ValueError, TypeError):
        pending_rollback = set()
    items = []
    for backup_id, path in _snapshot_paths(root).items():
        try:
            with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
                check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                continue
        except sqlite3.Error:
            continue
        size = path.stat().st_size
        kind, notes = _read_kind(root, backup_id)
        if backup_id in pending_rollback:
            kind, notes = "rollback", None
        items.append({"backup_id": backup_id, "kind": kind, "timestamp": datetime.fromtimestamp(path.stat().st_mtime, PROJECT_TZ).isoformat(timespec="seconds"),
                      "database_size_bytes": size, "backup_size_bytes": size, "notes": notes})
    return sorted(items, key=lambda item: item["timestamp"], reverse=True)


@router.post("/create")
async def create_backup(request: Request):
    runtime = runtime_for(request)
    value = await run_in_threadpool(_create, runtime)
    return envelope(request, {"success": True, **value})


@router.get("/list")
async def list_backups(request: Request):
    runtime = runtime_for(request)
    items = await run_in_threadpool(_list, runtime)
    return envelope(request, {"backups": items, "count": len(items)})


@router.delete("/{backup_id}")
async def delete_backup(backup_id: str, request: Request):
    runtime = runtime_for(request)
    if not BACKUP_ID.fullmatch(backup_id):
        raise HTTPException(404, "Backup not found")
    pending = await run_in_threadpool(_delete_backup_files, runtime, backup_id)
    return envelope(request, {"success": True, "backup_id": backup_id, "deleted": True,
                              "metadata_cleanup_pending": pending})


def _delete_backup_files(runtime, backup_id: str) -> bool:
    root = _backup_directory(runtime).resolve()
    candidate = root / f"{backup_id}.sqlite3"
    if candidate.is_symlink():
        raise HTTPException(404, "Backup not found")
    target = candidate.resolve()
    if target.parent != root or (target.exists() and not target.is_file()):
        raise HTTPException(404, "Backup not found")
    source = _source_path(root, backup_id)
    with SOURCE_LOCK:
        if not target.exists() and not source.exists() and not source.is_symlink():
            raise HTTPException(404, "Backup not found")
        target.unlink(missing_ok=True)
        try:
            # Never recurse into a directory masquerading as metadata.
            source.unlink(missing_ok=True)
        except OSError:
            return True
    return False


@router.post("/{backup_id}/restore")
async def restore_backup(backup_id: str, request: Request):
    runtime = runtime_for(request)
    if not BACKUP_ID.fullmatch(backup_id):
        raise HTTPException(404, "Backup not found")
    root = _backup_directory(runtime).resolve()
    candidate = root / f"{backup_id}.sqlite3"
    if candidate.is_symlink():
        raise HTTPException(404, "Backup not found")
    target = candidate.resolve()
    if target.parent != root or not target.is_file():
        raise HTTPException(404, "Backup not found")
    if not await run_in_threadpool(_verify_snapshot, target):
        raise HTTPException(422, "Backup is not a valid Stella SQLite snapshot")
    coordinator = getattr(request.app.state, "restore_coordinator", None)
    if not callable(coordinator):
        raise HTTPException(503, "Core maintenance barrier is required before restoring the shared SQLite database")
    try:
        await request.app.state.enter_database_maintenance()
    except RuntimeError as exc:
        raise HTTPException(503, "Database maintenance is already in progress") from exc
    try:
        async def restore_and_record(snapshot):
            from app.notebook_operations import advance_generation
            from app.role_registry import RoleRegistryStore
            await run_in_threadpool(advance_generation, RoleRegistryStore(runtime))
            return await _restore_with_source_receipt(
                coordinator, snapshot, root, getattr(request.app.state, "desktop", None),
            )
        result = await _finish_restore_after_cancellation(restore_and_record, target)
    except ValueError as exc:
        raise HTTPException(422, "Backup schema does not match the active Core database") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, "SQLite restore or rollback failed; inspect the local database before further use") from exc
    finally:
        await request.app.state.exit_database_maintenance()
    return envelope(request, {
        "success": True,
        "backup_id": backup_id,
        "restored": True,
        "rollback_backup_id": result.get("rollback_backup_id") if isinstance(result, dict) else None,
    })


def _verify_snapshot(path: Path) -> bool:
    try:
        with closing(sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            foreign_key_errors = conn.execute("PRAGMA foreign_key_check").fetchone()
        return bool(integrity and integrity[0] == "ok" and {"memories", "audit_log"}.issubset(tables) and foreign_key_errors is None)
    except sqlite3.Error:
        return False
