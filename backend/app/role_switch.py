"""Coordinates durable API jobs with Core's rollback-capable role switch."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
from typing import Any

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.role_registry import RoleRegistryStore, role_error


_STAGES = {
    "validating": "正在校验角色包",
    "draining": "正在等待当前对话完成",
    "loading_role": "正在加载新角色",
    "starting": "正在启动新角色",
    "rolling_back": "正在恢复原角色",
}

_ERROR_LABELS = {
    "ROLE_SWITCH_DRAIN_TIMEOUT": ("原伴侣仍有对话未结束，已取消切换", "原伴侣的对话未能及时结束，切换已取消"),
    "ROLE_SWITCH_ROLLBACK_FAILED": ("角色切换与恢复均失败", "角色切换失败，原角色也未能恢复"),
    "ROLE_SWITCH_FAILED": ("角色切换失败，已恢复原角色", "新角色启动失败，已恢复原角色"),
}


class RoleSwitchCoordinator:
    def __init__(self, app) -> None:
        self.app = app
        self._tasks: dict[str, asyncio.Task] = {}
        self.logger = logging.getLogger("stella.role_switch")

    def _service(self):
        return getattr(self.app.state, "stella_service", None)

    def _registry(self) -> RoleRegistryStore:
        registry = getattr(self.app.state, "role_registry", None)
        if registry is not None:
            return registry
        runtime = getattr(self.app.state, "stella_runtime", None)
        if runtime is None:
            raise role_error(503, "SERVICE_UNAVAILABLE")
        from app.api.v1.routes.roles import ROLE_ROOT
        registry = RoleRegistryStore(runtime, bundled_root=ROLE_ROOT)
        registry.ensure_migrated()
        self.app.state.role_registry = registry
        return registry

    def capability(self) -> dict[str, Any]:
        service = self._service()
        if service is None:
            return {"supported": False, "blocked_channels": []}
        method = getattr(service, "role_switch_capability", None)
        if not callable(method):
            return {"supported": False, "blocked_channels": []}
        try:
            value = method()
        except Exception:
            return {"supported": False, "blocked_channels": []}
        if not isinstance(value, dict) or type(value.get("supported")) is not bool:
            return {"supported": False, "blocked_channels": []}
        blocked = value.get("blocked_channels", [])
        return {"supported": value["supported"], "blocked_channels": blocked if isinstance(blocked, list) else []}

    async def create_job(self, role_id: str) -> dict[str, Any]:
        service = self._service()
        runtime = getattr(self.app.state, "stella_runtime", None)
        if service is None or runtime is None or not callable(getattr(service, "switch_role", None)):
            raise role_error(503, "SERVICE_UNAVAILABLE")
        registry = self._registry()
        lifecycle_lock = getattr(service, "_lifecycle_lock", None)
        if lifecycle_lock is not None and lifecycle_lock.locked():
            raise role_error(409, "RESTART_IN_PROGRESS")
        active_role_id = getattr(getattr(runtime, "config", None), "role_id", None)
        # 下面的注册表、待重启清单、任务表都会取锁并执行 SQL，只能在线程池里做（F13 B1）
        jobs = self.app.state.restart_jobs
        all_pending = await run_in_threadpool(self.app.state.desktop.pending_restarts)
        pending = [item for item in all_pending if item.get("role_id") == role_id]
        registry_active = await run_in_threadpool(registry.active_role_id)
        if (active_role_id == role_id and registry_active == role_id and not pending):
            result = await run_in_threadpool(lambda: jobs.create_external(
                kind="role_activation", stage_label="已是当前伴侣", result={"target_role_id": role_id},
                estimated_seconds=0,
            ))
            await run_in_threadpool(lambda: jobs.update_job(
                result["job_id"], status="succeeded", stage="completed", stage_label="已是当前伴侣",
                error=None, rolled_back=False,
            ))
            return result

        capability = self.capability()
        if not capability["supported"]:
            raise role_error(409, "ROLE_SWITCH_UNSUPPORTED", blocked_channels=capability["blocked_channels"])

        package_path = await run_in_threadpool(registry.package_path, role_id)
        display = (await run_in_threadpool(registry.require_role, role_id))["name"]
        drain_seconds = float(getattr(getattr(service, "config", None), "role_switch_drain_seconds", 30))
        result = await run_in_threadpool(lambda: jobs.create_external(
            kind="role_activation", stage_label="等待切换", result={"target_role_id": role_id},
            estimated_seconds=max(5, int(math.ceil(drain_seconds)) + 5),
        ))
        task = asyncio.create_task(
            self._run(result["job_id"], role_id, display, package_path, tuple(pending)),
            name=f"stella-role-activation-{result['job_id']}",
        )
        self._tasks[result["job_id"]] = task
        task.add_done_callback(lambda _task, job_id=result["job_id"]: self._tasks.pop(job_id, None))
        return result

    def _scope_ids(self, service) -> tuple[str, ...]:
        role_id = service.runtime.config.role_id
        scopes: set[str] = set()
        try:
            for context in service.runtime.store.list_role_contexts():
                if context.get("role_id") == role_id:
                    scopes.update(value for value in context.get("scope_ids", []) if isinstance(value, str))
        except Exception:
            self.logger.warning("role_scope_snapshot_failed", extra={"role_id": role_id})
        for target in getattr(service, "_proactive_targets", ()):
            value = getattr(target, "scope_id", None)
            if isinstance(value, str) and value.strip():
                scopes.add(value.strip())
        return tuple(sorted(scopes))

    async def _run(self, job_id: str, role_id: str, display: str, package_path, captured_pending) -> None:
        service = self._service()
        registry = self._registry()
        manager = self.app.state.restart_jobs
        prior_runtime = service.runtime
        scope_ids = await run_in_threadpool(self._scope_ids, service)
        receipt: dict[str, Any] | None = None

        async def update(**changes: Any) -> None:
            # 任务表写入取 store 锁，放进线程池；shield 保证任务被取消时终态仍能落盘
            await asyncio.shield(run_in_threadpool(lambda: manager.update_job(job_id, **changes)))

        async def progress(stage: str) -> None:
            await update(status="running", stage=stage,
                         stage_label=(f"正在加载{display}" if stage == "loading_role" else _STAGES.get(stage, "正在切换伴侣")))

        async def commit(_ready_service) -> None:
            nonlocal receipt
            receipt = await run_in_threadpool(registry.activate_after_ready, role_id, scope_ids)
            target_runtime = service.runtime
            from app.setup_state import is_setup_runtime
            if is_setup_runtime(prior_runtime):
                # N13 K70b: the placeholder owns no scope; the first role gets the one a normal start registers (D24).
                await run_in_threadpool(lambda: target_runtime.store.register_role_scope(
                    role_id=role_id, scope_id="wechatauto"))
            registry.runtime = target_runtime
            self.app.state.stella_runtime = target_runtime
            self.app.state.desktop.runtime = target_runtime
            self.app.state.restore_coordinator = getattr(service, "restore_database_backup", None)
            manager = getattr(self.app.state, "channel_manager", None)
            if manager is not None:
                # D16: the next companion gets the same 「这就是我」 minimum.
                await run_in_threadpool(manager.sync_relationship_min_tiers)

        async def rollback(_restored_service, _failure) -> None:
            registry.runtime = prior_runtime
            self.app.state.stella_runtime = prior_runtime
            self.app.state.desktop.runtime = prior_runtime
            self.app.state.restore_coordinator = getattr(service, "restore_database_backup", None)
            if receipt is not None:
                await run_in_threadpool(registry.rollback_activation, receipt)

        await update(status="running", stage="validating", stage_label=_STAGES["validating"])
        try:
            await service.switch_role(role_id, package_path, job_id=job_id, commit=commit,
                                      rollback=rollback, progress=progress)
            desktop = getattr(self.app.state, "desktop", None)
            cleared = await run_in_threadpool(desktop.clear_applied_pending_restarts, list(captured_pending)) if desktop else []
            pending = await run_in_threadpool(desktop.pending_restarts) if desktop else []
            await update(status="succeeded", stage="completed", stage_label=f"已切换为{display}",
                               error=None, rolled_back=False, applied_pending_restart=cleared,
                               pending_restart_remaining=[item for item in pending if item.get("role_id") == role_id])
        except asyncio.CancelledError:
            await update(status="failed", stage="failed", stage_label="角色切换被中断",
                               error={"code": "ROLE_SWITCH_FAILED", "message": "角色切换任务被中断"},
                               rolled_back=False)
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if not isinstance(code, str) or code not in _ERROR_LABELS:
                code = "ROLE_SWITCH_FAILED"
            if code == "ROLE_SWITCH_ROLLBACK_FAILED":
                failed_runtime = getattr(service, "runtime", None)
                if failed_runtime is not None:
                    registry.runtime = failed_runtime
                    self.app.state.stella_runtime = failed_runtime
                    self.app.state.desktop.runtime = failed_runtime
                await run_in_threadpool(registry.clear_active_role)
            label, message = _ERROR_LABELS[code]
            rolled_back = code == "ROLE_SWITCH_FAILED" and bool(getattr(exc, "rolled_back", False))
            if code == "ROLE_SWITCH_FAILED" and not rolled_back:
                actual = getattr(getattr(service, "runtime", None), "config", None)
                actual = getattr(actual, "role_id", None)
                if getattr(service, "running", False) and actual != role_id:
                    label, message = "角色未切换，原伴侣仍在运行", "角色切换未能完成，原伴侣仍在运行"
                else:
                    label, message = "角色切换失败，Core 状态待恢复", "角色切换未能完成，Core 状态需要恢复"
            await update(status="failed", stage="failed", stage_label=label,
                               error={"code": code, "message": message}, rolled_back=rolled_back)
            self.logger.warning("role_activation_failed", extra={"job_id": job_id, "role_id": role_id,
                                                                  "error_code": code, "error_type": type(exc).__name__})

    async def recover(self, job_id: str) -> dict[str, Any] | None:
        service = self._service()
        if service is None:
            return None
        method = getattr(service, "recover_role_switch", None)
        if not callable(method):
            return None
        result = method(job_id)
        if inspect.isawaitable(result):
            result = await result
        if not isinstance(result, dict):
            return None
        actual_role_id = getattr(getattr(service, "runtime", None), "config", None)
        actual_role_id = getattr(actual_role_id, "role_id", None)
        if result.get("status") == "succeeded" and isinstance(actual_role_id, str):
            registry = self._registry()
            if await run_in_threadpool(registry.active_role_id) != actual_role_id:
                await run_in_threadpool(registry.set_active_role, actual_role_id)
            desktop = getattr(self.app.state, "desktop", None)
            if desktop is not None:
                pending = await run_in_threadpool(desktop.pending_restarts)
                captured = [item for item in pending if item.get("role_id") == actual_role_id]
                await run_in_threadpool(desktop.clear_applied_pending_restarts, captured)
        return result


__all__ = ["RoleSwitchCoordinator"]
