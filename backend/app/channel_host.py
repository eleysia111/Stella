"""The desktop-full host: the same Core runtime with the wechatauto channel attached.

N7 §4 forbids reusing ``DesktopLocalService`` for a real channel, so this host
uses Core's normal channel lifecycle (listener, inbox replay, extraction and
background workers) and only shares the API's database reopen/restore lifecycle.

Switching between the two hosts happens in place on the object held by
``app.state.stella_service``: routes, the restore coordinator and the sidecar
keep their reference, while the graph, class and channel are replaced under the
service's lifecycle lock. The active text provider binding is carried over.
"""
from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass, replace

from stella.proactive import PollConfig, ProactiveTarget
from stella.service import StellaService, StellaServiceConfig

from app.sidecar_runtime import DesktopHostLifecycle, UnconfiguredProvider

SCOPE_PREFIX = "wechatauto"
# D24: role data lives in one person scope; these two only label event frames by conversation kind.
PERSON_SCOPE = "wechatauto"
SCOPE_PRIVATE = "wechatauto-private"
SCOPE_GROUP = "wechatauto-group"


@dataclass(frozen=True)
class ChannelPlan:
    """Resolved, validated settings the channel host is built from (real IDs)."""

    sessions: tuple[str, ...]
    private_ids: tuple[str, ...]
    primary_user_ids: tuple[str, ...]
    proactive_enabled: bool
    proactive_target_ids: tuple[str, ...]
    role_names: tuple[str, ...]
    advanced: dict


class DesktopFullService(DesktopHostLifecycle, StellaService):
    """Core's real channel service for the sidecar, with a bounded shutdown."""

    host_mode = "desktop-full"

    async def start(self) -> None:
        task = getattr(self, "_desktop_stop_task", None)
        if task is not None:
            if not task.done() or task.cancelled() or task.exception() is not None:
                raise RuntimeError("channel_host_still_stopping")
            # A new run must own a new stop, including reload/restore cycles.
            self._desktop_stop_task = None
        await super().start()

    async def _recover_role_staging(self):
        # Core opens a second history connection that migrates on open; a
        # concurrent API write (events, settings) can make that upgrade fail
        # with an immediate "database is locked". Open it here with a short
        # retry, closing each failed connection, then let Core replay as usual.
        if getattr(self, "_role_staging_history", None) is None and hasattr(self.runtime.history, "path"):
            from stella.history import ConversationHistoryStore
            from stella.role_lifecycle import STAGING_ROLE
            for attempt in range(40):
                staging = ConversationHistoryStore(self.runtime.history.path, default_role_id=STAGING_ROLE)
                try:
                    self._role_staging_history = staging.open()
                    break
                except sqlite3.OperationalError as error:
                    connection, staging._conn = staging._conn, None
                    if connection is not None:
                        connection.close()
                    if "locked" not in str(error) or attempt == 39:
                        raise
                    await asyncio.sleep(0.05)
        return await super()._recover_role_staging()

    async def stop_within(self, seconds: float) -> bool:
        """Keep ownership of an unfinished stop; later attempts await the same task."""
        task = getattr(self, "_desktop_stop_task", None)
        if task is None:
            task = self._desktop_stop_task = asyncio.create_task(self.stop())
        done, _ = await asyncio.wait({task}, timeout=max(0.0, seconds))
        if not done:
            return False
        if task.cancelled() or task.exception() is not None:
            # A failed stop is not evidence that resources are unused.
            self._desktop_stop_task = None
            return False
        return True


def build_full_service(runtime, package, components, plan: ChannelPlan, event_sink,
                       draw_sticker=None, draw_guidance=None, read_link=None,
                       surfing_settings=None, bilibili_browser=None, video_host=None) -> DesktopFullService:
    """Construct (not start) the desktop-full graph on an open runtime; worker thread only."""
    role_id = runtime.config.role_id
    runtime.store.register_role_scope(role_id=role_id, scope_id=PERSON_SCOPE)
    advanced = plan.advanced
    provider = UnconfiguredProvider()
    poll = PollConfig(
        enabled=plan.proactive_enabled,
        interval_seconds=int(advanced.get("proactive_interval_seconds", 30)),
        cooldown_seconds=int(advanced.get("proactive_cooldown_seconds", 900)),
        silence_after_seconds=int(advanced.get("proactive_silence_seconds", 3_600)),
        role_daily_hard_cap=int(advanced.get("proactive_role_daily_hard_cap", 6)),
        quiet_start_minute=int(advanced.get("quiet_start_minute", 23 * 60)),
        quiet_end_minute=int(advanced.get("quiet_end_minute", 7 * 60)),
        timezone_name="Asia/Shanghai",
    )
    poller = runtime.create_proactive_poller(provider, components.adapter, model="unconfigured", config=poll,
                                             role_package=package, primary_user_ids=plan.primary_user_ids)
    nickname = str(getattr(components, "account_nickname", "") or "").strip()
    config = StellaServiceConfig(
        model="unconfigured", role_package=package, primary_user_ids=plan.primary_user_ids,
        scope_prefix=SCOPE_PREFIX,
        group_reply_policy="mention",
        group_mention_names=(nickname,) if nickname else (),
        # "Called by name" (N8 §12 decision 1): the role's name and the account's
        # own WeChat nickname. A bundled legacy role (Shiroha) registers its ID as
        # its name, so group members only ever call it by the nickname.
        group_trigger_names=tuple(dict.fromkeys(
            name for name in (*plan.role_names, nickname) if name.strip())),
        inbound_allowed_conversation_ids=plan.sessions,
        proactive_allowed_entity_ids=plan.private_ids,
        memory_extraction_enabled=bool(advanced.get("memory_extraction_enabled", True)),
        turn_quiet_seconds=float(advanced.get("turn_quiet_seconds", 2.0)),
        turn_active_seconds=float(advanced.get("turn_active_seconds", 5.0)),
        turn_continuation_seconds=float(advanced.get("turn_continuation_seconds", 2.0)),
        turn_max_seconds=float(advanced.get("turn_max_seconds", 8.0)),
        # D26 §7: continue / linger / close in private chats.
        natural_end_enabled=bool(advanced.get("natural_end_enabled", True)),
        natural_end_gap_hours=float(advanced.get("natural_end_gap_hours", 6)),
        natural_end_busy_cooldown_hours=float(advanced.get("natural_end_busy_cooldown_hours", 3)),
    )
    targets = tuple(ProactiveTarget(PERSON_SCOPE, item, item, "private") for item in plan.proactive_target_ids)
    service = DesktopFullService(runtime, provider, components.adapter, config=config, poller=poller,
                                 proactive_targets=targets, listener=components.listener, event_sink=event_sink)
    if draw_sticker is not None:
        # D22 (Q13): she may draw in replies and in proactive messages alike.
        service.set_sticker_drawer(draw_sticker, draw_guidance)
    if read_link is not None:
        # K48: open the link of a message she will answer before the reply is written.
        service.set_link_reader(read_link)
    if surfing_settings is not None:
        # K49 (D27): the thought pool stays off until the role's surfing settings say so.
        service.set_surfing_settings(surfing_settings)
    if bilibili_browser is not None and callable(getattr(service, "set_bilibili_browser", None)):
        # Desktop K50 (D27 §6.1): she watches a Bilibili video herself when she has time.
        service.set_bilibili_browser(bilibili_browser)
    if video_host is not None:
        service.set_wechat_video_watch(video_host.wechat_preview, video_host.watch_wechat)
    return service


def adopt(host: StellaService, candidate: StellaService):
    """Replace the host's graph in place; returns the previous (class, state).

    The host must be stopped. Its lifecycle lock, maintenance hooks and current
    provider binding survive; the candidate's own router takes over the binding,
    so later provider changes reach every worker of the new graph.
    """
    stopping = getattr(host, "_desktop_stop_task", None)
    if getattr(host, "_started", False) or (stopping is not None and not stopping.done()):
        raise RuntimeError("channel_host_still_in_use")
    lock = host._lifecycle_lock
    hooks = getattr(host, "_database_maintenance_hooks", None)
    router = host._provider_router
    with router._lock:
        initial, binding = router._initial, router._binding
    target = candidate._provider_router
    with target._lock:
        target._initial, target._binding = initial, binding
    candidate.config = replace(candidate.config, model=binding.model)
    previous = (type(host), dict(host.__dict__))
    host.__dict__.clear()
    host.__dict__.update(candidate.__dict__)
    host.__class__ = type(candidate)
    host._lifecycle_lock = lock
    if hooks is not None:
        host._database_maintenance_hooks = hooks
    host.runtime.conversation_context.provider = host.provider
    host.runtime.conversation_context.model = binding.model
    host._refresh_mood_expression_binding()
    return previous
