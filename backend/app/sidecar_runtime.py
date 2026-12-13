"""The desktop-local Core host. No inherited production configuration or channel."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
import inspect
import json
import os
from dataclasses import replace
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from stella.capabilities import CapabilityStatus, report_capabilities
from stella.memory import MemoryStore
from stella.observability import process_resource_snapshot
from stella.proactive import PollConfig
from stella.roles import load_role_package
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig


class RuntimeStartupError(RuntimeError):
    """Only this fixed code, never the original exception, crosses the protocol."""


class UnconfiguredProvider:
    def complete(self, request):
        raise RuntimeError("NO_ACTIVE_PROVIDER")

    def capability_status(self):
        return {"text_generation": CapabilityStatus("text_generation", "disabled", "provider_not_configured")}


class DisabledChannel:
    def send_text(self, *args, **kwargs):
        raise RuntimeError("DESKTOP_CHANNEL_DISABLED")

    send_sticker = send_text

    def capability_status(self):
        return {name: CapabilityStatus(name, "disabled", "desktop_local_mode")
                for name in ("normalize", "send_text", "send_sticker", "media_understanding")}


async def _finish_task(task, *, propagate_cancel=True):
    """等待实际操作结束；取消不能让持久写入越过生命周期锁继续运行。"""
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            cancelled = exc
        except BaseException:
            if cancelled is not None and propagate_cancel:
                raise cancelled
            raise
    if cancelled is not None and propagate_cancel:
        raise cancelled
    return result


async def _blocking(function, /, *args, dispose=None, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await _finish_task(task)
    except asyncio.CancelledError:
        # 构造已完成但调用方被取消时，线程返回的连接仍必须有人关闭。
        if dispose is not None and not task.cancelled() and task.exception() is None:
            await _finish_task(asyncio.create_task(asyncio.to_thread(dispose, task.result())),
                               propagate_cancel=False)
        raise


async def _callback(function, *args):
    async def invoke():
        if inspect.iscoroutinefunction(function):
            return await function(*args)
        result = await _blocking(function, *args)
        return await result if inspect.isawaitable(result) else result
    # commit可能先在工作线程落库，再在协程里登记补偿receipt；两步作为整体收尾。
    return await _finish_task(asyncio.create_task(invoke()))


class DesktopHostLifecycle:
    """Database reopen/restore lifecycle shared by the desktop-local and desktop-full hosts.

    Both hosts run on the API's maintenance barrier; only their start/stop and
    channel graphs differ. Methods call ``self.stop``/``self.start`` so each host
    keeps its own service lifecycle.
    """

    def _reopen_databases(self):
        self._close_database_connections()
        self._open_database_connections()
        self.runtime.invalidate_database_caches()

    def bind_database_maintenance(self, enter, exit):
        """API宿主绑定短暂重开窗口；没有API宿主时不需要请求屏障。"""
        self._database_maintenance_hooks = (enter, exit)

    @asynccontextmanager
    async def _database_reopen_window(self):
        hooks = getattr(self, "_database_maintenance_hooks", None)
        if hooks is None:
            yield
            return
        enter, exit = hooks
        await enter()
        try:
            yield
        finally:
            await _finish_task(asyncio.create_task(exit()), propagate_cancel=False)

    async def _reload_connections(self, was_running):
        # 请求只在连接可能关闭的阶段被挡住；后续start/任务进度仍可正常轮询。
        async with self._database_reopen_window():
            # 先等在途HTTP请求排空，窗口获取失败/取消不能先停止原服务。
            if was_running:
                await self.stop()
            try:
                await _blocking(self._reopen_databases)
            except BaseException as error:
                try:
                    await _finish_task(asyncio.create_task(_blocking(self._reopen_databases)),
                                       propagate_cancel=False)
                except BaseException as recovery_error:
                    raise RuntimeError("service_reload_and_recovery_failed") from recovery_error
                return error
        return None

    async def reload(self):
        async with self._lifecycle_lock:
            was_running = self._started
            error = await self._reload_connections(was_running)
            try:
                if was_running:
                    await self.start()
            except BaseException as startup_error:
                async def recover():
                    if self._started:
                        await self.stop()
                    async with self._database_reopen_window():
                        await _blocking(self._reopen_databases)
                    if was_running:
                        await self.start()
                try:
                    await _finish_task(asyncio.create_task(recover()), propagate_cancel=False)
                except BaseException as recovery_error:
                    raise RuntimeError("service_reload_and_recovery_failed") from recovery_error
                error = startup_error
            if error is not None:
                if isinstance(error, asyncio.CancelledError):
                    raise error
                raise RuntimeError("service_reload_failed") from error

    def _prepare_restore(self, backup_path):
        """沿用Core的完整schema/完整性校验和SQLite快照，不触碰事件循环。"""
        from datetime import datetime, timezone
        from uuid import uuid4

        source = Path(backup_path).expanduser().resolve()
        database = Path(self.runtime.store.path).expanduser().resolve()
        if source == database or not source.is_file():
            raise ValueError("invalid_restore_snapshot_path")
        schema_sql = ("SELECT type, name, sql FROM sqlite_master "
                      "WHERE type IN ('table', 'index', 'trigger', 'view') "
                      "AND name NOT LIKE 'sqlite_%' "
                      # API-owned tables, created on demand; backups from before B4
                      # (notebook) or K4 (channel events) lack them and must stay
                      # restorable. Core tables stay strict.
                      "AND tbl_name NOT IN ('notebook_operations', 'channel_events', 'channel_event_meta') "
                      "ORDER BY type, name")
        with self.runtime.store.transaction() as tx:
            expected_schema = set(map(tuple, tx.execute(schema_sql).fetchall()))

        def verify(path):
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as tx:
                    integrity = tx.execute("PRAGMA integrity_check").fetchone()
                    schema = set(map(tuple, tx.execute(schema_sql).fetchall()))
                    foreign_keys = tx.execute("PRAGMA foreign_key_check").fetchone()
                return bool(integrity and integrity[0] == "ok" and schema == expected_schema
                            and foreign_keys is None)
            except sqlite3.Error:
                return False

        if not verify(source):
            raise ValueError("invalid_restore_snapshot")
        backup_id = datetime.now(timezone.utc).strftime("stella-%Y%m%d-%H%M%S-") + uuid4().hex[:8]
        rollback = database.parent / "backups" / f"{backup_id}.sqlite3"
        staged = rollback.with_name(f".{backup_id}.restore.sqlite3")
        result = {"backup_id": backup_id, "rollback": rollback, "staged": staged}
        try:
            self.runtime.store.backup(rollback)
            if not verify(rollback):
                raise RuntimeError("rollback_snapshot_integrity_failed")
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as source_tx:
                with closing(sqlite3.connect(staged)) as staged_tx:
                    source_tx.backup(staged_tx)
            if not verify(staged):
                raise ValueError("invalid_restore_snapshot")
            return result
        except BaseException:
            self._remove_restore_files(result, rollback=True)
            raise

    @staticmethod
    def _remove_restore_files(prepared, *, rollback=False):
        prepared["staged"].unlink(missing_ok=True)
        if rollback:
            prepared["rollback"].unlink(missing_ok=True)

    def _restore_snapshot(self, path):
        self._close_database_connections()
        self.runtime.store.open()
        self.runtime.store.restore(path)
        self.runtime.history.open()
        self.runtime.invalidate_database_caches()

    async def restore_database_backup(self, backup_path):
        async with self._lifecycle_lock:
            was_running = self._started
            if was_running:
                await self.stop()
            try:
                prepared = await _blocking(self._prepare_restore, backup_path,
                    dispose=lambda value: self._remove_restore_files(value, rollback=True))
            except BaseException:
                if was_running:
                    await _finish_task(asyncio.create_task(self.start()), propagate_cancel=False)
                raise
            try:
                await _blocking(self._restore_snapshot, prepared["staged"])
                if was_running:
                    await self.start()
            except BaseException as error:
                async def recover():
                    if self._started:
                        await self.stop()
                    await _blocking(self._restore_snapshot, prepared["rollback"])
                    if was_running:
                        await self.start()
                try:
                    await _finish_task(asyncio.create_task(recover()), propagate_cancel=False)
                except BaseException as recovery_error:
                    raise RuntimeError("database_restore_and_rollback_failed") from recovery_error
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise RuntimeError("database_restore_failed_rolled_back") from error
            finally:
                await _finish_task(asyncio.create_task(_blocking(self._remove_restore_files, prepared)),
                                   propagate_cancel=False)
            return {"rollback_backup_id": prepared["backup_id"]}


class DesktopLocalService(DesktopHostLifecycle, StellaService):
    """Real service/provider graph with explicitly no inbound replay or workers.

    Core's ordinary channel lifecycle replays the durable inbox, even without a
    listener. Local management must leave that inbox untouched. This host uses
    a management-only lifecycle and implements the no-channel graph replacement;
    journal/commit/rollback are the same callbacks used by the API coordinator.
    """

    def _capabilities(self):
        capabilities = super()._capabilities()
        for group, name in (("persona", "primary_user_mapping"), ("proactive", "poller"),
                            ("embedding_provider", "embedding")):
            capabilities[group][name] = CapabilityStatus(name, "disabled", "desktop_local_mode")
        return capabilities

    async def start(self):
        if self._started:
            return
        self._role_activation_paused = True
        self._accepting = False
        await _blocking(self._prepare_local_start)
        self._stop_event = asyncio.Event()
        self._started = True

    def _prepare_local_start(self):
        recovered = self.runtime.store.recover_unqueued_extraction_jobs(
            role_id=self.runtime.config.role_id, memory_enabled=False, belief_enabled=False)
        if any(recovered.values()):
            self.logger.warning("stella_extraction_jobs_recovered", extra=recovered)
        resources = process_resource_snapshot()
        self.logger.info("stella_service_started", extra={
            "listener_enabled": False, "proactive_targets": 0, "resources": resources})
        capabilities = report_capabilities(self._capabilities())
        self.logger.info("stella_capability_status", extra={
            "overall": capabilities["overall"], "groups": capabilities["groups"]})
        for group, entries in capabilities["groups"].items():
            for name, status in entries.items():
                if status["state"] in {"degraded", "unavailable"}:
                    detail = {"state": status["state"], "reason": status["reason"]}
                    self.logger.warning("stella_capability_not_ready", extra={
                        "group": group, "capability": name, **detail})
                    self.runtime.record_diagnostic("capability_not_ready", f"{group}:{name}", detail)

    async def recover_role_switch(self, job_id):
        return await _blocking(super().recover_role_switch, job_id)

    def _candidate(self, role_id, package_path):
        package = load_role_package(role_id, override_path=package_path)
        from app.stickers import ensure_manifest
        # N11: the library switches with the companion (stickers are not shared).
        runtime = StellaRuntime(replace(self.runtime.config, role_id=role_id,
            world_role_id=role_id, role_package=package, role_package_root=package.root,
            sticker_manifest=ensure_manifest(self.runtime.data_dir, role_id)))
        try:
            binding = self.text_provider_snapshot()
            config = replace(self.config, role_package=package, role_prompt="", model=binding.model)
            poller = runtime.create_proactive_poller(binding.provider, self.channel,
                model=binding.model, config=self.poller.config, role_package=package)
            return type(self)(runtime, binding.provider, self.channel, config=config, poller=poller)
        except BaseException:
            runtime.close()
            raise

    async def switch_role(self, role_id, package_path, *, job_id, commit, rollback=None, progress=None):
        from stella.role_lifecycle import RoleSwitchError, journal

        if self._lifecycle_lock.locked():
            raise RoleSwitchError("RESTART_IN_PROGRESS")
        async with self._lifecycle_lock:
            async def report(stage):
                if progress is not None:
                    await _callback(progress, stage)

            await report("validating")
            old_runtime = self.runtime
            old_role = old_runtime.config.role_id
            candidate = await _blocking(self._candidate, role_id, package_path,
                                         dispose=lambda value: value.runtime.close())
            candidate_runtime = candidate.runtime
            lock = self._lifecycle_lock
            old_state = None
            committed = False
            try:
                await _blocking(journal, self, job_id=job_id, old_role_id=old_role, target_role_id=role_id, stage="draining")
                await report("draining")
                await self.stop()
                old_state = dict(self.__dict__)
                await report("loading_role")
                self.__dict__.update(candidate.__dict__)
                self._lifecycle_lock = lock
                self._provider_router = old_state["_provider_router"]
                self.provider = self._provider_router
                self.runtime.conversation_context.provider = self.provider
                self.poller.generator.provider = self.provider
                self._refresh_mood_expression_binding()
                await _blocking(journal, self, job_id=job_id, old_role_id=old_role, target_role_id=role_id, stage="starting")
                await report("starting")
                await self.start()
                committed = True
                await _callback(commit, self)
                await _blocking(journal, self, job_id=job_id, old_role_id=old_role, target_role_id=role_id, stage="committed")
            except BaseException as failure:
                try:
                    await report("rolling_back")
                except BaseException as progress_failure:
                    self.logger.warning("local_role_rollback_progress_failed error_type=%s", type(progress_failure).__name__)
                async def recover():
                    await self.stop()
                    if old_state is not None:
                        self.__dict__.clear()
                        self.__dict__.update(old_state)
                    self._lifecycle_lock = lock
                    if committed and rollback is not None:
                        await _callback(rollback, self, failure)
                    await self.start()
                    await _blocking(journal, self, job_id=job_id, old_role_id=old_role, target_role_id=role_id, stage="rolled_back")
                    await _blocking(candidate_runtime.close)
                try:
                    await _finish_task(asyncio.create_task(recover()), propagate_cancel=False)
                except BaseException as recovery_failure:
                    self._role_unavailable = True
                    self._started = False
                    # 当前runtime仍供coordinator清理active标记与持久失败任务。
                    # 每个旧图独立清理，不能让二次故障覆盖真正的回滚失败码。
                    for unused in (candidate_runtime, old_runtime):
                        if unused is self.runtime:
                            continue
                        try:
                            await _blocking(unused.close)
                        except BaseException as cleanup_failure:
                            self.logger.warning("local_role_rollback_cleanup_failed error_type=%s",
                                                type(cleanup_failure).__name__)
                    raise RoleSwitchError("ROLE_SWITCH_ROLLBACK_FAILED") from recovery_failure
                raise RoleSwitchError("ROLE_SWITCH_FAILED", rolled_back=True) from failure
            # Commit and its journal are durable. Old-graph cleanup cannot turn
            # a successful switch into a rollback to a partly closed runtime.
            try:
                await _blocking(old_runtime.close)
            except asyncio.CancelledError:
                # 线程已经收尾，持久提交不能被清理阶段的取消改报为失败。
                pass
            except Exception as cleanup_failure:
                self.logger.warning("local_role_previous_runtime_close_failed error_type=%s", type(cleanup_failure).__name__)
            return {"role_id": role_id}


def _saved_role(data_dir: Path) -> str | None:
    """The persisted active role. ``None`` (release flavor only) means no role at all: setup (N13 K70b)."""
    from app import build_flavor
    fallback = None if build_flavor.is_release() else "shiroha"
    database = data_dir / "stella.sqlite3"
    if not database.exists():
        return fallback
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='role_registry'").fetchone():
            return fallback
        if fallback is None and not connection.execute("SELECT 1 FROM role_registry LIMIT 1").fetchone():
            return None
        rows = connection.execute("SELECT role_id,payload_json FROM role_registry WHERE status='active'").fetchall()
        if len(rows) != 1:
            raise RuntimeStartupError("ACTIVE_ROLE_INVALID")
        role_id, payload = rows[0]
        try:
            record = json.loads(payload)
        except (TypeError, ValueError):
            raise RuntimeStartupError("ACTIVE_ROLE_INVALID") from None
        if not isinstance(record, dict) or record.get("role_id") != role_id or record.get("status") != "active":
            raise RuntimeStartupError("ACTIVE_ROLE_INVALID")
        return role_id


def local_service(runtime, package, provider=None) -> DesktopLocalService:
    """The no-channel management graph for an already-open runtime."""
    provider, channel = provider or UnconfiguredProvider(), DisabledChannel()
    config = StellaServiceConfig(model="unconfigured", role_package=package, scope_prefix="wechatauto",
        memory_extraction_enabled=False, belief_extraction_enabled=False,
        consolidation_enabled=False, consolidation_narrative_enabled=False,
        promotion_enabled=False, embedding_index_enabled=False, retention_enabled=False,
        mood_expression_enabled=False,
        # K44: old episodes still get micro-stories while the WeChat channel is off or waiting.
        narrative_backfill_enabled=True)
    poller = runtime.create_proactive_poller(provider, channel, model=config.model,
        config=PollConfig(enabled=False, timezone_name="Asia/Shanghai"), role_package=package)
    return DesktopLocalService(runtime, provider, channel, config=config, poller=poller)


def _setup_service(data_dir: Path) -> DesktopLocalService:
    """N13 K70b: no role yet. An internal blank placeholder keeps the management graph up."""
    from app import setup_state
    root = setup_state.materialize(data_dir)
    package = load_role_package(setup_state.SETUP_ROLE_ID, override_path=root)
    runtime = StellaRuntime(StellaConfig(data_dir=data_dir, role_id=setup_state.SETUP_ROLE_ID,
        world_role_id=setup_state.SETUP_ROLE_ID, role_package=package, role_package_root=package.root,
        timezone_name="Asia/Shanghai"))
    try:
        return local_service(runtime, package)
    except BaseException:
        runtime.close()
        raise


def build_service(data_dir: Path) -> DesktopLocalService:
    """Load the persisted active role before constructing its real runtime."""
    # The standalone sidecar owns this environment; production CLI variables are
    # never accepted as configuration, including sticker/provider/channel paths.
    for name in list(os.environ):
        if name.startswith("STELLA_"):
            os.environ.pop(name, None)
    from app.role_registry import RoleRegistryStore
    from app.api.v1.routes.roles import _validate_registry_directory

    store = runtime = None
    try:
        role_id = _saved_role(data_dir)
        if role_id is None:
            return _setup_service(data_dir)
        from app import setup_state
        setup_state.discard(data_dir)
        store = MemoryStore(data_dir / "stella.sqlite3", default_role_id=role_id).open()
        bootstrap = SimpleNamespace(data_dir=data_dir, store=store, config=SimpleNamespace(role_id=role_id))
        registry = RoleRegistryStore(bootstrap)
        registry.ensure_migrated()
        if registry.active_role_id() != role_id:
            raise RuntimeStartupError("ACTIVE_ROLE_INVALID")
        try:
            path = registry.package_path(role_id)
            manifest, issues = _validate_registry_directory(path)
            if issues or manifest.get("role_id") != role_id:
                raise ValueError("invalid")
            package = load_role_package(role_id, override_path=(
                None if path == registry.bundled_root / role_id else path))
        except Exception:
            raise RuntimeStartupError("ACTIVE_ROLE_INVALID") from None
        store.close()
        store = None
        from app.stickers import ensure_manifest
        runtime = StellaRuntime(StellaConfig(data_dir=data_dir, role_id=role_id,
            world_role_id=role_id, role_package=package, role_package_root=package.root,
            timezone_name="Asia/Shanghai",
            # N11: this companion's own sticker library; never the environment variable.
            sticker_manifest=ensure_manifest(data_dir, role_id)))
        runtime.store.register_role_scope(role_id=role_id, scope_id="wechatauto")  # D24: one person scope
        return local_service(runtime, package)
    except Exception as exc:
        if runtime is not None:
            runtime.close()
        if store is not None:
            store.close()
        if isinstance(exc, RuntimeStartupError):
            raise
        raise RuntimeStartupError("RUNTIME_INIT_FAILED") from None
