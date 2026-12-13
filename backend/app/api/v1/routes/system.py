from __future__ import annotations

import asyncio
import inspect
import json
import threading
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import envelope, runtime_for

router = APIRouter(prefix="/system", tags=["system"])
PROJECT_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")
ESTIMATED_RESTART_SECONDS = 5


def _now() -> str:
    return datetime.now(PROJECT_TZ).isoformat(timespec="seconds")


def _localize(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(PROJECT_TZ).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return value


def _latest_backup_at(runtime) -> str | None:
    try:
        from app.api.v1.routes.backups import _list

        items = _list(runtime)
    except Exception:
        return None
    return _localize(items[0].get("timestamp")) if items else None


def _provider_ready(request: Request, store) -> bool:
    try:
        settings = store.public_settings()
        active_id = settings.get("active_provider_id")
        provider = next((item for item in settings.get("providers", [])
                         if item.get("id") == active_id and item.get("enabled") is not False), None)
        if provider is None or not isinstance(provider.get("selected_model"), str) or not provider["selected_model"].strip():
            return False
        # D10: the generation entry decides; a later models test no longer hides it.
        result = (provider.get("last_tests") or {}).get("generation")
        if not isinstance(result, dict) or result.get("ok") is not True:
            return False
        return getattr(request.app.state, "active_provider_applied", False) is True
    except Exception:
        return False


def _role_ready(runtime, service) -> bool:
    if service is not None and getattr(service, "_role_unavailable", False):
        return False
    role_id = getattr(getattr(runtime, "config", None), "role_id", None)
    if not isinstance(role_id, str) or not role_id.strip():
        return False
    package = getattr(service, "role_package", None) if service is not None else None
    package_role_id = getattr(package, "role_id", role_id)
    return package_role_id == role_id


def _onboarding_state(request: Request, *, allow_latch: bool = True) -> dict[str, bool]:
    runtime = getattr(request.app.state, "stella_runtime", None)
    service = getattr(request.app.state, "stella_service", None)
    store = getattr(request.app.state, "desktop", None)
    state = {"backend_ok": False, "provider_ready": False, "role_ready": False,
             "companion_active": False, "complete": False}
    if runtime is None or store is None:
        return state
    # API binding updates and test commits use this same short configuration lock.
    with store.lock:
        try:
            with runtime.store.transaction() as tx:
                tx.execute("SELECT 1").fetchone()
            state["backend_ok"] = True
        except Exception:
            pass
        state["provider_ready"] = _provider_ready(request, store)
        state["role_ready"] = _role_ready(runtime, service)
        state["companion_active"] = bool(service is not None and getattr(service, "running", False))

        def confirm_ready():
            return (getattr(request.app.state, "stella_runtime", None) is runtime
                    and store.runtime is runtime and _role_ready(runtime, service)
                    and getattr(service, "running", False) is True
                    and getattr(request.app.state, "active_provider_applied", False) is True)

        state["complete"] = store.onboarding_complete(
            allow_latch and all(state[key] for key in ("backend_ok", "provider_ready", "role_ready", "companion_active")),
            confirm_ready=confirm_ready,
        )
    return state


async def _controlled_onboarding_state(request: Request) -> dict[str, bool]:
    service = getattr(request.app.state, "stella_service", None)
    lock = getattr(service, "_lifecycle_lock", None)
    if lock is None:
        return await run_in_threadpool(_onboarding_state, request)
    if lock.locked():
        # A lifecycle operation may be lengthy: report live checks without waiting
        # for its lock or treating an in-flight state as first-time completion.
        return await run_in_threadpool(_onboarding_state, request, allow_latch=False)
    await lock.acquire()
    task = asyncio.create_task(run_in_threadpool(_onboarding_state, request))
    try:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as cancelled:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            try:
                task.result()
            except BaseException as failure:
                raise cancelled from failure
            raise
    finally:
        lock.release()


def build_system_state(request: Request, onboarding: dict[str, bool] | None = None) -> dict[str, Any]:
    runtime = getattr(request.app.state, "stella_runtime", None)
    store = getattr(request.app.state, "desktop", None)

    active_role_id = getattr(getattr(runtime, "config", None), "role_id", None) if runtime is not None else None
    registry = getattr(request.app.state, "role_registry", None)
    if registry is not None:
        try:
            active_role_id = registry.active_role_id()
        except Exception:
            active_role_id = None
    pending = store.pending_restarts() if store is not None else []
    coordinator = getattr(request.app.state, "role_switch_coordinator", None)
    capability_method = getattr(coordinator, "capability", None)
    role_switch_capability = capability_method() if callable(capability_method) else {
        "supported": False, "blocked_channels": []
    }
    from app.setup_state import is_setup_runtime
    return {
        "active_role_id": active_role_id,
        # N13 K70b: release build without any role; the frontend shows the welcome page.
        "setup_required": is_setup_runtime(runtime),
        "current_task": request.app.state.restart_jobs.current_task(),
        "role_switch_capability": role_switch_capability,
        "onboarding": onboarding if onboarding is not None else _onboarding_state(request, allow_latch=False),
        "pending_restart": pending,
        "last_backup_at": _latest_backup_at(runtime) if runtime is not None else None,
    }


class RestartJobManager:
    def __init__(self, app) -> None:
        self.app = app
        self._lock = threading.RLock()

    def _runtime(self):
        return getattr(self.app.state, "stella_runtime", None)

    @staticmethod
    def _rollback_confirmed(service, was_running, error: BaseException) -> bool:
        # Core issues this exact receipt only after restoring the original state.
        return (type(error) is RuntimeError and error.args == ("service_reload_failed",)
                and type(was_running) is bool
                and getattr(service, "running", None) is was_running)

    def _ensure_schema(self) -> None:
        runtime = self._runtime()
        if runtime is None:
            return
        with runtime.store.transaction() as tx:
            tx.execute("""CREATE TABLE IF NOT EXISTS desktop_lifecycle_jobs (
                job_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('restart','role_activation')),
                status TEXT NOT NULL CHECK(status IN ('pending','running','succeeded','failed')),
                stage TEXT NOT NULL,
                stage_label TEXT NOT NULL,
                error_json TEXT,
                rolled_back INTEGER NOT NULL DEFAULT 0,
                result_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                terminal_at TEXT
            )""")
            tx.execute("""CREATE TABLE IF NOT EXISTS desktop_lifecycle_lock (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                job_id TEXT NOT NULL UNIQUE REFERENCES desktop_lifecycle_jobs(job_id)
            )""")
            tx.execute("CREATE INDEX IF NOT EXISTS idx_lifecycle_jobs_retention ON desktop_lifecycle_jobs(terminal_at)")

    @staticmethod
    def _decode(row) -> dict[str, Any] | None:
        if row is None:
            return None
        value = {
            "job_id": row[0], "kind": row[1], "status": row[2], "stage": row[3],
            "stage_label": row[4], "error": json.loads(row[5]) if row[5] else None,
            "rolled_back": bool(row[6]), "created_at": row[8], "updated_at": row[9],
        }
        value.update(json.loads(row[7] or "{}"))
        if (value["kind"] == "restart" and value["status"] == "failed"
                and isinstance(value["error"], dict) and value["error"].get("code") == "CORE_RELOAD_FAILED"):
            value["error"] = {**value["error"], "code": "RESTART_FAILED"}
        return value

    def _get(self, job_id: str) -> dict[str, Any] | None:
        self.expire_terminal()
        runtime = self._runtime()
        if runtime is None:
            return None
        with runtime.store.transaction() as tx:
            row = tx.execute("""SELECT job_id,kind,status,stage,stage_label,error_json,rolled_back,
                result_json,created_at,updated_at FROM desktop_lifecycle_jobs WHERE job_id=?""", (job_id,)).fetchone()
        return self._decode(row)

    def _write(self, job_id: str, **changes: Any) -> dict[str, Any]:
        self._ensure_schema()
        runtime = self._runtime()
        if runtime is None:
            raise RuntimeError("lifecycle_runtime_unavailable")
        now = _now()
        with self._lock, runtime.store.transaction() as tx:
            row = tx.execute("""SELECT job_id,kind,status,stage,stage_label,error_json,rolled_back,
                result_json,created_at,updated_at FROM desktop_lifecycle_jobs WHERE job_id=?""", (job_id,)).fetchone()
            current = self._decode(row)
            if current is None:
                raise KeyError(job_id)
            result = {key: value for key, value in current.items() if key not in {
                "job_id", "kind", "status", "stage", "stage_label", "error", "rolled_back", "created_at", "updated_at"
            }}
            result.update({key: value for key, value in changes.items() if key not in {
                "job_id", "kind", "status", "stage", "stage_label", "error", "rolled_back", "created_at", "updated_at"
            }})
            updated = {**current, **changes, "updated_at": now}
            terminal_at = now if updated["status"] in {"succeeded", "failed"} else None
            tx.execute("""UPDATE desktop_lifecycle_jobs SET status=?,stage=?,stage_label=?,error_json=?,
                rolled_back=?,result_json=?,updated_at=?,terminal_at=? WHERE job_id=?""",
                (updated["status"], updated["stage"], updated["stage_label"],
                 json.dumps(updated.get("error"), ensure_ascii=False) if updated.get("error") is not None else None,
                 int(bool(updated.get("rolled_back"))), json.dumps(result, ensure_ascii=False), now,
                 terminal_at, job_id))
            if terminal_at is not None:
                tx.execute("DELETE FROM desktop_lifecycle_lock WHERE singleton=1 AND job_id=?", (job_id,))
        return updated

    def _update(self, job_id: str, **changes: Any) -> None:
        self._write(job_id, **changes)

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        return deepcopy(self._get(job_id))

    def current_task(self) -> dict[str, Any] | None:
        self.expire_terminal()
        runtime = self._runtime()
        if runtime is None:
            return None
        with runtime.store.transaction() as tx:
            row = tx.execute("""SELECT j.job_id,j.kind,j.status,j.stage,j.stage_label,j.error_json,
                j.rolled_back,j.result_json,j.created_at,j.updated_at
                FROM desktop_lifecycle_lock l JOIN desktop_lifecycle_jobs j ON j.job_id=l.job_id
                WHERE l.singleton=1""").fetchone()
        job = self._decode(row)
        if job is None or job["status"] not in {"pending", "running"}:
            return None
        fields = ("job_id", "kind", "status", "stage", "stage_label", "created_at", "updated_at")
        return {field: deepcopy(job[field]) for field in fields}

    def create_external(self, *, kind: str, stage_label: str = "等待执行", result: dict | None = None,
                        estimated_seconds: int = ESTIMATED_RESTART_SECONDS) -> dict[str, Any]:
        self.expire_terminal()
        if kind not in {"restart", "role_activation"}:
            raise ValueError("unsupported_lifecycle_job_kind")
        runtime = self._runtime()
        if runtime is None:
            raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
        job_id, now = uuid4().hex, _now()
        with self._lock, runtime.store.transaction() as tx:
            active = tx.execute("SELECT job_id FROM desktop_lifecycle_lock WHERE singleton=1").fetchone()
            if active:
                raise HTTPException(409, detail={"code": "RESTART_IN_PROGRESS"})
            tx.execute("""INSERT INTO desktop_lifecycle_jobs
                (job_id,kind,status,stage,stage_label,error_json,rolled_back,result_json,created_at,updated_at,terminal_at)
                VALUES(?,?, 'pending','queued',?,NULL,0,?,?,?,NULL)""",
                (job_id, kind, stage_label, json.dumps(result or {}, ensure_ascii=False), now, now))
            try:
                tx.execute("INSERT INTO desktop_lifecycle_lock(singleton,job_id) VALUES(1,?)", (job_id,))
            except Exception:
                tx.execute("DELETE FROM desktop_lifecycle_jobs WHERE job_id=?", (job_id,))
                raise HTTPException(409, detail={"code": "RESTART_IN_PROGRESS"}) from None
        return {"job_id": job_id, "estimated_seconds": max(0, int(estimated_seconds))}

    def update_job(self, job_id: str, **changes: Any) -> dict[str, Any]:
        """Persist a lifecycle transition for the Core role-switch coordinator."""
        return self._write(job_id, **changes)

    def expire_terminal(self) -> int:
        self._ensure_schema()
        runtime = self._runtime()
        if runtime is None:
            return 0
        cutoff = (datetime.now(PROJECT_TZ) - timedelta(days=30)).isoformat(timespec="seconds")
        with runtime.store.transaction() as tx:
            result = tx.execute("DELETE FROM desktop_lifecycle_jobs WHERE terminal_at IS NOT NULL AND terminal_at < ?", (cutoff,))
            return result.rowcount

    async def recover_interrupted(self) -> None:
        """Recover an unfinished lifecycle operation before accepting new ones.

        All store access below goes through the threadpool: these locks must never be taken on the
        event loop, or one waiting request freezes the whole API (F13 B1).
        """
        job = await run_in_threadpool(self.current_task)
        if job is None:
            return
        if job["kind"] == "role_activation":
            coordinator = getattr(self.app.state, "role_switch_coordinator", None)
            recover = getattr(coordinator, "recover", None)
            if not callable(recover):
                # Keep the durable lock and visible job until Core can inspect its switch journal.
                return
            result = recover(job["job_id"])
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, dict):
                await run_in_threadpool(lambda: self._write(job["job_id"], **result))
            return

        service = getattr(self.app.state, "stella_service", None)
        try:
            reload_service = getattr(service, "reload", None)
            if not callable(reload_service):
                raise RuntimeError("core_reload_unavailable")
            result = reload_service()
            if inspect.isawaitable(result):
                result = await result
            await run_in_threadpool(lambda: self._write(
                job["job_id"], status="succeeded", stage="completed", stage_label="重启恢复完成",
                error=None, rolled_back=False, recovered_after_process_restart=True))
        except asyncio.CancelledError:
            # 取消时也要落终态；shield 保证线程池写入不被同一次取消打断
            await asyncio.shield(run_in_threadpool(lambda: self._write(
                job["job_id"], status="failed", stage="failed", stage_label="重启恢复被取消",
                error={"code": "RESTART_FAILED", "message": "重启恢复任务被取消"},
                rolled_back=False, recovered_after_process_restart=True)))
            raise
        except Exception:
            await run_in_threadpool(lambda: self._write(
                job["job_id"], status="failed", stage="failed", stage_label="重启未能恢复",
                error={"code": "RESTART_FAILED", "message": "Core 重启任务中断，恢复失败"},
                rolled_back=False, recovered_after_process_restart=True))
        finally:
            await run_in_threadpool(self.expire_terminal)

    async def create(self) -> dict[str, Any]:
        service = getattr(self.app.state, "stella_service", None)
        if service is None or not callable(getattr(service, "reload", None)):
            raise HTTPException(503, detail={"code": "CORE_RELOAD_UNAVAILABLE"})
        result = await run_in_threadpool(lambda: self.create_external(kind="restart", stage_label="等待重启"))
        job_id = result["job_id"]
        asyncio.create_task(self._run(job_id), name=f"stella-restart-{job_id}")
        return result

    async def _run(self, job_id: str) -> None:
        service = getattr(self.app.state, "stella_service", None)
        was_running = getattr(service, "running", None)
        store = getattr(self.app.state, "desktop", None)
        captured = await run_in_threadpool(store.pending_restarts) if store is not None else []
        await run_in_threadpool(lambda: self._update(job_id, status="running", stage="reloading",
                                                     stage_label="正在重启 Stella Service"))
        try:
            result = service.reload()
            if inspect.isawaitable(result):
                result = await result
            # A database-only reload is not a receipt for any configuration.
            receipts = result.get("applied_pending_restart", []) if isinstance(result, dict) else []
            applied = [item for item in captured if item in receipts]
            cleared = await run_in_threadpool(store.clear_applied_pending_restarts, applied) if store is not None else []
            pending = await run_in_threadpool(store.pending_restarts) if store is not None else []
            label = "服务已重启，角色文件仍待应用" if pending else "重启完成"
            await run_in_threadpool(lambda: self._update(
                job_id, status="succeeded", stage="completed", stage_label=label, error=None, rolled_back=False,
                applied_pending_restart=cleared, pending_restart_remaining=pending))
        except asyncio.CancelledError:
            # 取消时也要落终态；shield 保证线程池写入不被同一次取消打断
            await asyncio.shield(run_in_threadpool(lambda: self._update(
                job_id, status="failed", stage="failed", stage_label="重启失败",
                error={"code": "RESTART_FAILED", "message": "重启任务被取消"}, rolled_back=False)))
            raise
        except Exception as exc:
            rolled_back = self._rollback_confirmed(service, was_running, exc)
            await run_in_threadpool(lambda: self._update(
                job_id, status="failed", stage="failed", stage_label="重启失败",
                error={"code": "RESTART_FAILED", "message": "Core 重启失败"}, rolled_back=rolled_back))
        finally:
            await run_in_threadpool(self.expire_terminal)


@router.get("/state")
async def get_system_state(request: Request):
    runtime_for(request)
    onboarding = await _controlled_onboarding_state(request)
    value = await run_in_threadpool(build_system_state, request, onboarding)
    from app.person_scope import ok_state
    # D24 §6.1: the frontend shows 「数据升级没完成，微信回复已暂停」 while state is failed.
    value = {**value, "data_upgrade": dict(getattr(request.app.state, "data_upgrade", None) or ok_state())}
    return envelope(request, value)


@router.post("/restart", status_code=202)
async def restart_system(request: Request):
    runtime_for(request)
    manager: RestartJobManager = request.app.state.restart_jobs
    value = await manager.create()
    return envelope(request, value)


@router.get("/jobs/{job_id}")
async def get_system_job(job_id: str, request: Request):
    runtime_for(request)
    manager: RestartJobManager = request.app.state.restart_jobs
    value = await run_in_threadpool(manager.snapshot, job_id)
    if value is None:
        raise HTTPException(404, detail={"code": "JOB_NOT_FOUND"})
    return envelope(request, value)


__all__ = ["RestartJobManager", "build_system_state", "router"]
