"""Role runtime graph replacement; all application policy remains in the API."""
from __future__ import annotations

import asyncio
import inspect
from dataclasses import replace

from .history import ConversationHistoryStore
from .roles import load_role_package
from .runtime import StellaRuntime

STAGING_ROLE = "__lifecycle_inbox__"


class RoleSwitchError(RuntimeError):
    def __init__(self, code: str, *, rolled_back=False):
        super().__init__(code)
        self.code, self.rolled_back = code, rolled_back


def switch_capability(service) -> dict:
    listener = service.listener
    if listener is None:
        return {"supported": True, "blocked_channels": []}
    capability = getattr(listener, "role_switch_capability", None)
    supported = callable(capability) and capability() is True
    if supported:
        return {"supported": True, "blocked_channels": []}
    kind = str(getattr(listener, "channel_kind", service.config.scope_prefix))
    return {"supported": False, "blocked_channels": [{
        "channel_id": str(getattr(listener, "channel_id", service.config.scope_prefix)),
        "channel_kind": kind,
        "reason_code": "INBOUND_REPLAY_UNAVAILABLE",
        "message": "该渠道不能在切换期间暂存或补拉入站消息",
    }]}


def recover_journal(service, job_id):
    with service.runtime.store.transaction() as tx:
        exists = tx.execute("SELECT 1 FROM sqlite_master WHERE name='core_role_switch_journal'").fetchone()
        row = tx.execute("SELECT old_role_id,target_role_id,stage FROM core_role_switch_journal WHERE job_id=?", (job_id,)).fetchone() if exists else None
    if row is None:
        return {"status": "failed", "stage": "failed", "stage_label": "角色切换尚未开始，已取消",
                "error": {"code": "ROLE_SWITCH_FAILED", "message": "角色切换任务中断"}, "rolled_back": False}
    old_role, target, stage = row
    loaded = service.runtime.config.role_id
    if loaded == target and service.running:
        if stage != "committed":
            journal(service, job_id=job_id, old_role_id=old_role, target_role_id=target, stage="committed")
        return {"status": "succeeded", "stage": "completed", "stage_label": "角色切换恢复完成", "error": None, "rolled_back": False}
    if loaded == old_role and service.running:
        return {"status": "failed", "stage": "failed", "stage_label": "角色切换中断，已恢复原角色",
                "error": {"code": "ROLE_SWITCH_FAILED", "message": "角色切换中断，原角色已恢复"},
                "rolled_back": stage not in {"draining", "drain_timeout"}}
    service._role_unavailable = True
    return None


def journal(service, *, job_id, old_role_id, target_role_id, stage):
    with service.runtime.store.transaction() as tx:
        tx.execute("""CREATE TABLE IF NOT EXISTS core_role_switch_journal (
            job_id TEXT PRIMARY KEY, old_role_id TEXT NOT NULL,
            target_role_id TEXT NOT NULL, stage TEXT NOT NULL)""")
        tx.execute("""INSERT INTO core_role_switch_journal VALUES(?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET stage=excluded.stage""",
            (job_id, old_role_id, target_role_id, stage))


async def replay_staged(service):
    staging = getattr(service, "_role_staging_history", None)
    if staging is None:
        if not hasattr(service.runtime.history, "path"):
            return set()
        staging = ConversationHistoryStore(service.runtime.history.path, default_role_id=STAGING_ROLE).open()
        service._role_staging_history = staging
    try:
        scheduled = set()

        async def schedule(inbound):
            from .turns import conversation_key
            key = (*conversation_key(inbound), inbound.message_id)
            if key in scheduled:
                return
            state = service.runtime.history.inbound_state(inbound, role_id=service.runtime.config.role_id)
            if state == "done":
                scheduled.add(key)
                return
            hydrate = getattr(service.channel, "hydrate_for_llm", None)
            if state != "prepared" and callable(hydrate) and inbound.attachments:
                try:
                    inbound = await asyncio.wait_for(asyncio.to_thread(hydrate, inbound),
                        timeout=service.config.media_prepare_timeout_seconds)
                except Exception as exc:
                    inbound = replace(inbound, attachments=tuple(replace(item, url="",
                        metadata={**item.metadata, "media_preparation_error": type(exc).__name__})
                        for item in inbound.attachments))
                    service.runtime.record_diagnostic("inbound_media_hydrate_failed", inbound.message_id,
                                                       {"error_type": type(exc).__name__})
            inbound = replace(inbound, metadata={**inbound.metadata, "role_id": service.runtime.config.role_id})
            service.runtime.history.persist_prepared_inbound(inbound, role_id=service.runtime.config.role_id)
            scheduled.add(key)
            service._turn_buffer.observe(inbound, asyncio.get_running_loop().time())
            service._observed_inbounds[key] = inbound
            conversation = conversation_key(inbound)
            from .proactive import ProactiveTarget
            service.poller.record_inbound(ProactiveTarget(
                inbound.scope_id, inbound.entity_id, conversation[1], inbound.conversation_kind
            ), received_at=__import__("datetime").datetime.fromisoformat(
                inbound.received_at.replace("Z", "+00:00")))
            await service._queue.put(inbound)

        while True:
            staged = staging.recover_inbound(role_id=STAGING_ROLE)
            if not staged:
                break
            for inbound in staged:
                # Transfer ownership before acknowledging the durable staging inbox.
                await schedule(inbound)
                staging.finish_inbound((inbound,), role_id=STAGING_ROLE)
        # Recover transfers left between target persistence and source acknowledgement.
        for inbound in service.runtime.history.recover_inbound(role_id=service.runtime.config.role_id):
            await schedule(inbound)
    finally:
        staging.close()
        service._role_staging_history = None
    return scheduled


async def switch_role(service, role_id, package_path, *, job_id, commit, rollback=None, progress=None):
    if not switch_capability(service)["supported"]:
        raise RoleSwitchError("ROLE_SWITCH_UNSUPPORTED")
    if service._lifecycle_lock.locked():
        raise RoleSwitchError("RESTART_IN_PROGRESS")
    if getattr(service, "_role_drain_resume", None) is not None:
        raise RoleSwitchError("RESTART_IN_PROGRESS")
    async with service._lifecycle_lock:
        async def report(stage):
            if progress is not None:
                result = progress(stage)
                if inspect.isawaitable(result):
                    await result

        await report("validating")
        package = load_role_package(role_id, override_path=package_path)
        old_runtime = service.runtime
        old_role_id = old_runtime.config.role_id
        # Load a fresh graph from files without changing the current service.
        candidate_runtime = StellaRuntime(replace(old_runtime.config, role_id=role_id,
            world_role_id=role_id, role_package=package, role_package_root=package.root))
        binding = service.text_provider_snapshot()
        candidate_config = replace(service.config, role_package=package, role_prompt="", model=binding.model)
        try:
            candidate_poller = candidate_runtime.create_proactive_poller(binding.provider, service.channel,
                model=binding.model, config=service.poller.config, role_package=package,
                primary_user_ids=candidate_config.primary_user_ids)
            candidate = type(service)(candidate_runtime, binding.provider, service.channel,
                config=candidate_config, poller=candidate_poller, listener=service.listener,
                proactive_targets=service._proactive_targets, share_event_source=service.share_event_source)
        except BaseException:
            candidate_runtime.close()
            raise
        lifecycle_lock = service._lifecycle_lock
        staging = ConversationHistoryStore(old_runtime.history.path, default_role_id=STAGING_ROLE).open()
        service._role_staging_history = staging
        was_running = service.running
        journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id, stage="draining")
        await report("draining")
        service._accepting = False
        service._flushing = True
        for state in service._turn_buffer.conversations.values():
            state.deadline = 0
            state.changed.set()

        async def drain():
            await service.poller.stop()
            if service._prepare_tasks:
                await asyncio.gather(*tuple(service._prepare_tasks))
            if service._queue is not None:
                await service._queue.join()
            if service._conversation_tasks:
                await asyncio.gather(*tuple(service._conversation_tasks.values()))

        draining = asyncio.create_task(drain())
        try:
            done, _ = await asyncio.wait({draining}, timeout=service.config.role_switch_drain_seconds)
        except asyncio.CancelledError:
            service._accepting = True
            service._flushing = False

            async def resume_after_cancelled_drain():
                try:
                    await draining
                    if was_running:
                        await service.poller.start(service._snapshot_provider)
                    await replay_staged(service)
                except Exception as exc:
                    service._role_unavailable = True
                    service._accepting = False
                    service.logger.error("role_switch_cancel_resume_failed error_type=%s", type(exc).__name__)
                finally:
                    service._role_drain_resume = None

            service._role_drain_resume = asyncio.create_task(resume_after_cancelled_drain())
            candidate_runtime.close()
            journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id,
                    stage="drain_cancelled")
            raise
        if not done:
            # Do not cancel in-flight generation/sends: the old role keeps ownership.
            service._accepting = True
            service._flushing = False
            async def resume_after_drain():
                try:
                    await draining
                except Exception as exc:
                    service.logger.warning("role_switch_drain_resume_failed error_type=%s", type(exc).__name__)
                try:
                    try:
                        if was_running:
                            await service.poller.start(service._snapshot_provider)
                        await replay_staged(service)
                    except Exception as exc:
                        service._role_unavailable = True
                        service._accepting = False
                        service.logger.error("role_switch_resume_failed error_type=%s", type(exc).__name__)
                finally:
                    service._role_drain_resume = None
            service._role_drain_resume = asyncio.create_task(resume_after_drain())
            candidate_runtime.close()
            journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id, stage="drain_timeout")
            raise RoleSwitchError("ROLE_SWITCH_DRAIN_TIMEOUT")
        try:
            await draining
        except BaseException:
            service._accepting = True
            service._flushing = False
            if was_running:
                await service.poller.start(service._snapshot_provider)
                await replay_staged(service)
            candidate_runtime.close()
            raise
        old_state = None
        commit_started = False
        try:
            await service.stop()
            old_state = dict(service.__dict__)
            await report("loading_role")
            service.__dict__.update(candidate.__dict__)
            service._lifecycle_lock = lifecycle_lock
            service._role_staging_history = staging
            service._role_activation_paused = True
            # Preserve the provider router, including its reset binding.
            service._provider_router = old_state["_provider_router"]
            service.provider = service._provider_router
            service.runtime.conversation_context.provider = service.provider
            service.poller.generator.provider = service.provider
            service._refresh_mood_expression_binding()
            journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id, stage="starting")
            await report("starting")
            await service.start()
            # Core is ready; registry/pending/app references form the commit boundary.
            commit_started = True
            result = commit(service)
            if inspect.isawaitable(result):
                await result
            journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id, stage="committed")
            service._role_activation_paused = False
            service._accepting = True
            await service.poller.start(service._snapshot_provider)
            await replay_staged(service)
            old_runtime.close()
            return {"role_id": role_id}
        except BaseException as failure:
            await report("rolling_back")
            try:
                await service.stop()
                if old_state is not None:
                    service.__dict__.clear()
                    service.__dict__.update(old_state)
                service._lifecycle_lock = lifecycle_lock
                service._role_staging_history = staging
                service._role_activation_paused = False
                if commit_started and rollback is not None:
                    result = rollback(service, failure)
                    if inspect.isawaitable(result):
                        await result
                if was_running:
                    await service.start()
                    await replay_staged(service)
                journal(service, job_id=job_id, old_role_id=old_role_id, target_role_id=role_id, stage="rolled_back")
                candidate_runtime.close()
            except BaseException as recovery_failure:
                service._role_staging_history = None
                try:
                    staging.close()
                except BaseException as close_error:
                    service.logger.error("role_switch_staging_close_failed error_type=%s",
                                         type(close_error).__name__)
                for runtime in (candidate_runtime, old_runtime):
                    if runtime is service.runtime:
                        continue
                    try:
                        runtime.close()
                    except BaseException as close_error:
                        service.logger.error("role_switch_runtime_close_failed role_id=%s error_type=%s",
                                             runtime.config.role_id, type(close_error).__name__)
                service._started = False
                service._accepting = False
                service._role_unavailable = True
                raise RoleSwitchError("ROLE_SWITCH_ROLLBACK_FAILED") from recovery_failure
            raise RoleSwitchError("ROLE_SWITCH_FAILED", rolled_back=True) from failure
