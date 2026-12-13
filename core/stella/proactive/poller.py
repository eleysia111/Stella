from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Protocol, Sequence

from ..media.stickers import StickerAsset, StickerCatalog, StickerResolver
from ..outbound import OutboundDeliveryGuardRejected, OutboundResponseDispatcher
from .events import ConversationSnapshot, ProactiveEventBuilder
from ..rate_limit import SHARED_COOLDOWN, is_rate_limited
from .failures import is_transient_infrastructure_failure, safe_error_code
from .generator import GeneratedReply, ProactiveMessageGenerator
from .models import CandidateKind, PollConfig, ProactiveEvent, ProactiveTarget, parse_time, stamp
from .scheduler import PollAction, PollStateBook, ProactiveScheduler
from .temporal import day_window

# Desktop D19: one proactive_decision audit per target, action and reason per hour.
# Desktop K31: proactive_decision reasons are lower-case codes.
_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


class ProactiveTextNotDelivered(RuntimeError):
    """Every text part of a proactive message failed; only a sticker may have gone out."""


DECISION_AUDIT_INTERVAL = timedelta(hours=1)


class ProactiveChannel(Protocol):
    def send_text(self, scope_id: str, entity_id: str, text: str) -> str: ...

    def send_sticker(self, scope_id: str, entity_id: str, sticker: StickerAsset) -> str: ...


@dataclass(frozen=True)
class PollOutcome:
    event_id: str
    action: str
    reason: str
    message_id: str = ""
    sticker_id: str = ""
    error: str = ""


class ProactivePoller:
    """Run-once and long-running polling entry points owned by Stella."""

    def __init__(self, config: PollConfig, *, generator: ProactiveMessageGenerator, channel: ProactiveChannel, state_book: PollStateBook | None = None, sticker_resolver: StickerResolver | None = None, diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None, delivery_sink: Callable[[ProactiveEvent], None] | None = None, part_sink=None, clock=None, draw_sticker=None) -> None:
        self.config = config
        self.generator = generator
        self.channel = channel
        self.states = state_book or PollStateBook()
        self.builder = ProactiveEventBuilder(config)
        self.scheduler = ProactiveScheduler(config)
        self.sticker_resolver = sticker_resolver or StickerResolver(StickerCatalog())
        self.dispatcher = OutboundResponseDispatcher(channel, sticker_resolver=self.sticker_resolver, diagnostic_sink=diagnostic_sink,
                                                     draw_sticker=draw_sticker)
        self.logger = logging.getLogger("stella.proactive")
        self.diagnostic_sink = diagnostic_sink
        self.delivery_sink = delivery_sink
        self.part_sink = part_sink
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_outcomes: tuple[PollOutcome, ...] = ()
        self._global_circuit_target = ProactiveTarget("__stella_proactive__", "__global_delivery_circuit__")
        self._snapshot_circuit_target = ProactiveTarget("__stella_proactive__", "__snapshot_provider_circuit__")
        # Desktop D19: (target, action, reason) -> when its proactive_decision audit was last written.
        self._decision_marks: dict[tuple[str, str, str], datetime] = {}

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def last_outcomes(self) -> tuple[PollOutcome, ...]:
        return self._last_outcomes

    async def start(self, snapshots_provider: Callable[[], Sequence[ConversationSnapshot] | Awaitable[Sequence[ConversationSnapshot]]]) -> None:
        """Start the durable polling task and return immediately.

        The caller owns the process lifetime; :meth:`stop` cancels the task
        cleanly.  Calling start twice is idempotent so a service supervisor
        cannot accidentally create two proactive loops.
        """
        if not callable(snapshots_provider):
            raise TypeError("snapshots_provider must be callable")
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(
            self.run_forever(snapshots_provider, stop_event=self._stop_event),
            name="stella-proactive-poller",
        )
        await asyncio.sleep(0)

    async def stop(self) -> None:
        """Stop the polling task without cancelling an in-flight send."""
        task = self._task
        if task is None:
            return
        if self._stop_event is not None:
            self._stop_event.set()
        if task is not asyncio.current_task():
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._stop_event = None

    def record_inbound(self, target: ProactiveTarget, *, received_at: datetime) -> None:
        self.states.update(target, lambda state: state.with_inbound(received_at.astimezone(timezone.utc)))

    def target_backoff_active(self, target: ProactiveTarget, *, now: datetime | None = None) -> bool:
        current = (now or self.clock()).astimezone(timezone.utc)
        retry_at = self.states.get(target).retry_at
        return bool(retry_at and parse_time(retry_at, "retry_at") > current)

    def _audit_decision(self, target_label: str, snapshot, action: str, reason: str, *, now: datetime,
                        next_at: str | None = None, drawn: str = "") -> None:
        """Desktop D19: persist why a proactive message was or was not sent.

        A send is always recorded; a skip or deferral at most once per hour for the same
        target, action and reason, so a 30-second poll does not flood the audit log.
        Codes and counters only: never the candidate, the message or the contact ID."""
        if self.diagnostic_sink is None:
            return
        key = (target_label, action, reason)
        last = self._decision_marks.get(key)
        if action != "sent" and last is not None and timedelta(0) <= now - last < DECISION_AUDIT_INTERVAL:
            return
        if len(self._decision_marks) > 4096:
            cutoff = now - DECISION_AUDIT_INTERVAL
            self._decision_marks = {item: at for item, at in self._decision_marks.items() if at >= cutoff}
        self._decision_marks[key] = now
        try:
            self.diagnostic_sink("proactive_decision", target_label, {
                "target": target_label, "action": action, "reason": reason, "next_at": next_at or "",
                "tier": str(getattr(snapshot, "relationship_tier", "") or ""),
                "quota": int(getattr(snapshot, "quota", 0) or 0),
                "sent_today": int(getattr(snapshot, "sent_today", 0) or 0),
                # N12 §5 (K19d): whether this proactive message carried a companion drawing.
                **({"drawn": drawn} if drawn else {})})
        except Exception as exc:
            self.logger.warning("proactive_decision_audit_failed", extra={"error_type": type(exc).__name__})

    def run_once(self, snapshots: Sequence[ConversationSnapshot], *, now: datetime | None = None) -> tuple[PollOutcome, ...]:
        current = (now or self.clock()).astimezone(timezone.utc)
        outcomes: list[PollOutcome] = []
        global_state = self.states.get(self._global_circuit_target)
        if global_state.retry_at and parse_time(global_state.retry_at, "retry_at") > current:
            outcome = PollOutcome("global", "defer", "global_failure_circuit_open", error=global_state.retry_at)
            self._last_outcomes = (outcome,)
            self.logger.warning("proactive_global_circuit_open retry_at=%s", global_state.retry_at)
            return (outcome,)
        if global_state.consecutive_failures >= self.config.max_failures and not global_state.retry_at:
            retry_at = stamp(current + timedelta(seconds=self.config.retry_max_seconds))
            global_state = replace(global_state, retry_at=retry_at)
            self.states.put(self._global_circuit_target, global_state)
            outcome = PollOutcome("global", "defer", "global_failure_circuit_open", error=retry_at)
            self._last_outcomes = (outcome,)
            self.logger.warning("proactive_global_circuit_open retry_at=%s", retry_at)
            return (outcome,)
        ordered_snapshots = sorted(
            enumerate(snapshots),
            key=lambda pair: (self.states.get(pair[1].target).last_delivery_at or "", pair[0]),
        )
        sent_global = False
        stop_after_failure = False
        for _, snapshot in ordered_snapshots:
            target_label = hashlib.sha256(f"{snapshot.target.scope_id}\0{snapshot.target.entity_id}".encode("utf-8")).hexdigest()[:12]
            try:
                state = self.states.get(snapshot.target)
                events = self.builder.build(
                    snapshot,
                    now=current,
                    last_poll_at=state.last_poll_at,
                    pending_schedule_keys=state.pending_schedule_keys,
                )
                hold = getattr(snapshot, "natural_end_hold_until", None)
                if hold:
                    # Desktop D26 §5: every candidate carries the closure hold to the scheduler.
                    events = [replace(event, payload={**event.payload, "natural_end_hold_until": hold})
                              for event in events]
                if not events and state.consecutive_failures and state.retry_at and parse_time(state.retry_at, "retry_at") <= current:
                    state = self.states.update(
                        snapshot.target,
                        lambda latest: replace(latest, consecutive_failures=0, retry_at=None),
                    )
                active_event_keys = {event.dedupe_key or event.event_id for event in events}
                if state.deferred_event_key and state.deferred_event_key not in active_event_keys:
                    deferred_key = state.deferred_event_key
                    state = self.states.update(snapshot.target, lambda latest: latest.without_defer())
                    self.logger.info(
                        "proactive_deferred_candidate_cleared",
                        extra={"target": target_label, "event_key": deferred_key, "reason": "candidate_gone"},
                    )
                    if self.diagnostic_sink is not None:
                        self.diagnostic_sink(
                            "proactive_deferred_candidate_cleared",
                            deferred_key,
                            {"target": target_label, "reason": "candidate_gone"},
                        )
                due_schedule_keys = tuple(
                    event.dedupe_key for event in events if event.kind is CandidateKind.SCHEDULE
                )

                def record_poll(latest):
                    day, _ = day_window(current, self.config.timezone_name)
                    updated = replace(latest, last_poll_at=stamp(current), pending_schedule_keys=tuple(
                        key for key in latest.pending_schedule_keys if key.startswith(f"schedule:{day.date().isoformat()}:")))
                    for key in due_schedule_keys:
                        updated = updated.with_pending_schedule(key)
                    return updated

                state = self.states.update(snapshot.target, record_poll)
                self.logger.info("proactive_poll_candidate target=%s candidate_count=%s tier=%s quota=%s sent_today=%s hard_cap=%s role_sent_today=%s role_hard_cap=%s", target_label, len(events), snapshot.relationship_tier, snapshot.quota, snapshot.sent_today, snapshot.hard_cap, snapshot.role_sent_today, snapshot.role_daily_hard_cap, extra={"target": target_label, "candidate_count": len(events)})
                self.logger.info("proactive_mood_snapshot target=%s role_mood=%.3f contact_mood=%.3f social_drive=%.3f appetite=%.3f affect=%s ignored_days=%s", target_label, snapshot.role_mood, snapshot.mood, snapshot.social_drive, snapshot.appetite, snapshot.affect, snapshot.ignored_days)
                for event in events:
                    is_schedule = event.kind is CandidateKind.SCHEDULE
                    decision = self.scheduler.evaluate(event, state, now=current)
                    if decision.action is not PollAction.ALLOW:
                        reason = decision.reasons[0] if decision.reasons else "policy"
                        if is_schedule:
                            update_pending = (
                                lambda latest, key=event.dedupe_key: latest.without_pending_schedule(key)
                                if reason in {"duplicate_event", "expired_event"}
                                else latest.with_pending_schedule(key)
                            )
                            state = self.states.update(snapshot.target, update_pending)
                        elif decision.action is PollAction.DEFER:
                            def record_defer(latest):
                                deferred = latest.with_defer(event, decision.next_at)
                                if reason == "failure_circuit_open" and decision.next_at:
                                    deferred = replace(deferred, retry_at=decision.next_at)
                                return deferred
                            state = self.states.update(snapshot.target, record_defer)
                        elif state.deferred_event_key == (event.dedupe_key or event.event_id):
                            state = self.states.update(snapshot.target, lambda latest: latest.without_defer())
                        if is_schedule and reason == "failure_circuit_open" and decision.next_at:
                            state = self.states.update(snapshot.target, lambda latest: replace(latest, retry_at=decision.next_at))
                        self.logger.info("proactive_poll_decision target=%s event_id=%s action=%s reason=%s next_at=%s", target_label, event.event_id, decision.action.value, reason, decision.next_at or "none", extra={"target": target_label, "event_id": event.event_id, "action": decision.action.value, "reason": reason})
                        self._audit_decision(target_label, snapshot, decision.action.value, reason, now=current, next_at=decision.next_at)
                        outcomes.append(PollOutcome(event.event_id, decision.action.value, reason))
                        continue
                    if is_schedule:
                        state = self.states.update(snapshot.target, lambda latest, key=event.dedupe_key: latest.with_pending_schedule(key))
                    try:
                        self.logger.info("proactive_generation_start target=%s event_id=%s reason=%s", target_label, event.event_id, event.reason_code, extra={"target": target_label, "event_id": event.event_id, "reason": event.reason_code})
                        if self.diagnostic_sink:
                            self.diagnostic_sink("proactive_generation_start", event.event_id,
                                {"target": target_label, "reason": event.reason_code, "payload": dict(event.payload), "expires_at": event.expires_at})
                        reply = self.generator.generate(event, now=current, context=snapshot.conversation_context or snapshot.last_inbound_text)
                        latest = self.states.get(snapshot.target)
                        if latest.last_inbound_at != state.last_inbound_at:
                            self.logger.info("proactive_poll_decision target=%s event_id=%s action=suppress reason=inbound_during_generation", target_label, event.event_id, extra={"target": target_label, "event_id": event.event_id, "action": "suppress", "reason": "inbound_during_generation"})
                            self._audit_decision(target_label, snapshot, "suppress", "inbound_during_generation", now=current)
                            outcomes.append(PollOutcome(event.event_id, "suppress", "inbound_during_generation"))
                            break
                        if getattr(reply, "should_send", True) is False:
                            suppression_reason = getattr(reply, "suppression_reason", "") or "model_no_send"
                            resolved = False
                            def resolve_if_current(latest_state):
                                nonlocal resolved
                                if latest_state.last_inbound_at != state.last_inbound_at:
                                    return latest_state
                                resolved = True
                                return latest_state.with_resolution(event)
                            self.states.update(snapshot.target, resolve_if_current)
                            if not resolved:
                                self.logger.info("proactive_poll_decision target=%s event_id=%s action=suppress reason=inbound_during_generation", target_label, event.event_id, extra={"target": target_label, "event_id": event.event_id, "action": "suppress", "reason": "inbound_during_generation"})
                                self._audit_decision(target_label, snapshot, "suppress", "inbound_during_generation", now=current)
                                outcomes.append(PollOutcome(event.event_id, "suppress", "inbound_during_generation"))
                                break
                            self.logger.info("proactive_generation_skipped target=%s event_id=%s reason=%s", target_label, event.event_id, suppression_reason, extra={"target": target_label, "event_id": event.event_id, "reason": suppression_reason})
                            self._audit_decision(target_label, snapshot, "suppress", suppression_reason, now=current)
                            if self.diagnostic_sink is not None:
                                self.diagnostic_sink("proactive_generation_skipped", event.event_id, {"target": target_label, "reason": suppression_reason})
                            outcomes.append(PollOutcome(event.event_id, "suppress", suppression_reason))
                            continue
                        latest = self.states.get(snapshot.target)
                        if latest.last_inbound_at != state.last_inbound_at:
                            self.logger.info("proactive_poll_decision target=%s event_id=%s action=suppress reason=inbound_during_generation", target_label, event.event_id, extra={"target": target_label, "event_id": event.event_id, "action": "suppress", "reason": "inbound_during_generation"})
                            self._audit_decision(target_label, snapshot, "suppress", "inbound_during_generation", now=current)
                            outcomes.append(PollOutcome(event.event_id, "suppress", "inbound_during_generation"))
                            break
                        send_time = current if now is not None else self.clock()
                        recheck = self.scheduler.evaluate(event, latest, now=send_time)
                        if recheck.action is not PollAction.ALLOW:
                            reason = recheck.reasons[0]
                            self.logger.info("proactive_pre_send_blocked event_id=%s reason=%s", event.event_id, reason)
                            self._audit_decision(target_label, snapshot, recheck.action.value, reason, now=current,
                                                 next_at=recheck.next_at)
                            if self.diagnostic_sink:
                                self.diagnostic_sink("proactive_pre_send_blocked", event.event_id, {"reason": reason})
                            outcomes.append(PollOutcome(event.event_id, recheck.action.value, reason))
                            break
                        def delivery_guard():
                            latest_state = self.states.get(snapshot.target)
                            check = self.scheduler.evaluate(event, latest_state, now=current if now is not None else self.clock())
                            if latest_state.last_inbound_at != state.last_inbound_at or check.action is not PollAction.ALLOW:
                                reason = "inbound_during_generation" if latest_state.last_inbound_at != state.last_inbound_at else check.reasons[0]
                                self.logger.info("proactive_part_blocked event_id=%s reason=%s", event.event_id, reason)
                                raise OutboundDeliveryGuardRejected(reason)

                        dispatched = self.dispatcher.dispatch(
                            snapshot.target.scope_id,
                            snapshot.target.entity_id,
                            reply.text,
                            sticker_slug=reply.sticker_slug,
                            sticker_query=reply.sticker_query,
                            draw_request=getattr(reply, "draw", None),
                            part_sink=(lambda part: self.part_sink(event, part)) if self.part_sink else None,
                            delivery_guard=delivery_guard,
                        )
                        if not dispatched.delivered:
                            raise ValueError(dispatched.error or "outbound_delivery_failed")
                        if str(reply.text or "").strip() and not dispatched.text_id:
                            # Desktop K31: the words never arrived (a sticker alone may have).
                            # Not counted, mood untouched, the candidate stays for a later poll.
                            raise ProactiveTextNotDelivered("text_send_failed")
                        sent_id = dispatched.text_id
                        sticker_id = dispatched.sticker_id
                        try:
                            state = self.states.update(snapshot.target, lambda latest_state: self.scheduler.record_delivery(latest_state, event, now=send_time))
                        except Exception:
                            # Delivery already happened; an accounting failure must not retry it.
                            self.logger.exception("proactive_state_persistence_failed event_id=%s", event.event_id)
                        if self.delivery_sink is not None:
                            try:
                                self.delivery_sink(event)
                            except Exception as sink_exc:
                                self.logger.error("proactive_delivery_accounting_failed", extra={"event_id": event.event_id, "error_type": type(sink_exc).__name__}, exc_info=True)
                                if self.diagnostic_sink is not None:
                                    self.diagnostic_sink("proactive_delivery_accounting_failed", event.event_id, {"error_type": type(sink_exc).__name__})
                        # Desktop K41: a model 429 is upstream throttling, not a failed delivery.
                        transient_partial_failure = any(
                            is_transient_infrastructure_failure(cause) and not is_rate_limited(cause)
                            for cause in dispatched.failure_causes
                        )
                        if transient_partial_failure:
                            self.states.update(
                                self._global_circuit_target,
                                lambda latest: latest.with_failure(event, send_time, True, self.config),
                            )
                        else:
                            self.states.update(
                                self._global_circuit_target,
                                lambda latest: replace(latest, consecutive_failures=0, retry_at=None),
                            )
                        sticker_error = dispatched.error
                        self.logger.info("proactive_delivery target=%s event_id=%s action=sent text_id_present=%s sticker_id_present=%s partial_error=%s transient_partial_failure=%s", target_label, event.event_id, bool(sent_id), bool(sticker_id), sticker_error or "none", transient_partial_failure, extra={"target": target_label, "event_id": event.event_id, "action": "sent", "text_id_present": bool(sent_id), "sticker_id_present": bool(sticker_id), "partial_error": sticker_error or "", "transient_partial_failure": transient_partial_failure})
                        if self.diagnostic_sink is not None:
                            self.diagnostic_sink("proactive_delivery", event.event_id, {"target": target_label, "action": "sent", "kind": event.kind.value, "partial_error": sticker_error or ""})
                        self._audit_decision(target_label, snapshot, "sent", event.reason_code or "sent", now=current,
                                             drawn=dispatched.drawn)
                        outcomes.append(PollOutcome(event.event_id, "sent", event.reason_code, sent_id, sticker_id, sticker_error))
                        sent_global = True
                        # One poll produces at most one outbound proactive turn per
                        # conversation.  Remaining candidates stay eligible for a
                        # later poll instead of flooding the target.
                        break
                    except OutboundDeliveryGuardRejected as exc:
                        self.logger.info(
                            "proactive_delivery_suppressed target=%s event_id=%s reason=%s",
                            target_label,
                            event.event_id,
                            str(exc),
                            extra={"target": target_label, "event_id": event.event_id, "reason": str(exc)},
                        )
                        outcomes.append(PollOutcome(event.event_id, "suppress", str(exc) or "no_longer_eligible"))
                        break
                    except Exception as exc:
                        if is_rate_limited(exc):
                            # Desktop K41: the model was throttled. Wait out the shared cooldown and
                            # try again; this never counts towards the consecutive-failure circuit.
                            limited_at = current if now is not None else self.clock().astimezone(timezone.utc)
                            wait = max(float(self.config.retry_base_seconds), SHARED_COOLDOWN.remaining())
                            retry_at = stamp(limited_at + timedelta(seconds=wait))
                            self.states.update(snapshot.target, lambda latest: replace(latest, retry_at=retry_at))
                            self._audit_decision(target_label, snapshot, "defer", "model_rate_limited", now=current,
                                                 next_at=retry_at)
                            self.logger.warning("proactive_delivery_rate_limited target=%s event_id=%s retry_in_seconds=%d",
                                                target_label, event.event_id, int(wait),
                                                extra={"target": target_label, "event_id": event.event_id,
                                                       "retry_in_seconds": int(wait)})
                            outcomes.append(PollOutcome(event.event_id, "defer", "model_rate_limited", error=retry_at))
                            stop_after_failure = True
                            break
                        transient = is_transient_infrastructure_failure(exc)
                        error_code = safe_error_code(exc)
                        # Desktop K31: a failed delivery is a decision too (D19), with its reason.
                        reason = ("text_send_failed" if isinstance(exc, ProactiveTextNotDelivered)
                                  else error_code if _REASON.fullmatch(error_code or "") else "delivery_failed")
                        self._audit_decision(target_label, snapshot, "failed", reason, now=current)
                        failure_time = current if now is not None else self.clock().astimezone(timezone.utc)
                        def record_failure(latest_state):
                            return self.scheduler.record_failure(latest_state, event, now=failure_time, retryable=True)

                        self.states.update(snapshot.target, record_failure)
                        if transient:
                            self.states.update(
                                self._global_circuit_target,
                                lambda latest: latest.with_failure(event, failure_time, True, self.config),
                            )
                        stop_after_failure = True
                        self.logger.error("proactive_delivery_failed target=%s event_id=%s error_type=%s error_code=%s transient=%s", target_label, event.event_id, type(exc).__name__, error_code, transient, extra={"target": target_label, "event_id": event.event_id, "error_type": type(exc).__name__, "error_code": error_code, "transient": transient})
                        if self.diagnostic_sink is not None:
                            self.diagnostic_sink("proactive_delivery_failed", event.event_id, {"target": target_label, "error_type": type(exc).__name__, "error_code": error_code, "kind": event.kind.value, "transient": transient})
                        outcomes.append(PollOutcome(event.event_id, "failed", event.reason_code, error=type(exc).__name__))
                        break
            except Exception as exc:
                # A malformed snapshot or policy bug must not kill the global
                # loop or prevent other conversations from being evaluated.
                self.logger.error("proactive_snapshot_failed target=%s error_type=%s", target_label, type(exc).__name__, extra={"target": target_label, "error_type": type(exc).__name__})
                if self.diagnostic_sink is not None:
                    self.diagnostic_sink("proactive_snapshot_failed", target_label, {"error_type": type(exc).__name__})
                outcomes.append(PollOutcome(f"snapshot:{target_label}", "failed", "snapshot_error", error=type(exc).__name__))
            if sent_global or stop_after_failure:
                break
        self._last_outcomes = tuple(outcomes)
        return tuple(outcomes)

    async def run_forever(self, snapshots_provider, *, stop_event: asyncio.Event | None = None) -> None:
        """Poll at a fixed cadence; provider failures are isolated and logged."""
        if not callable(snapshots_provider):
            raise TypeError("snapshots_provider must be callable")
        stop_event = stop_event or asyncio.Event()
        self.logger.info("proactive_poller_started interval_seconds=%s", self.config.interval_seconds, extra={"interval_seconds": self.config.interval_seconds})
        while not stop_event.is_set():
            try:
                if not self.config.enabled:
                    self.logger.info("proactive_snapshot_skipped reason=disabled")
                    await stop_event.wait()
                    continue
                current = self.clock().astimezone(timezone.utc)
                quiet_until = self.scheduler.quiet_until(current)
                if quiet_until is not None:
                    retry_at = stamp(quiet_until)
                    self.logger.info("proactive_snapshot_skipped reason=quiet_hours retry_at=%s", retry_at, extra={"reason": "quiet_hours", "retry_at": retry_at})
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=max(1.0, (quiet_until - current).total_seconds()))
                    except asyncio.TimeoutError:
                        continue
                    continue
                open_circuits = tuple(
                    (name, state.retry_at)
                    for name, target in (
                        ("global_delivery_failure_circuit", self._global_circuit_target),
                        ("snapshot_provider_failure_circuit", self._snapshot_circuit_target),
                    )
                    if (state := self.states.get(target)).retry_at
                    and parse_time(state.retry_at, "retry_at") > current
                )
                if open_circuits:
                    name, retry_at = min(open_circuits, key=lambda item: parse_time(item[1], "retry_at"))
                    self.logger.warning("proactive_snapshot_skipped reason=%s retry_at=%s", name, retry_at, extra={"reason": name, "retry_at": retry_at})
                    delay = max(1.0, (parse_time(retry_at, "retry_at") - current).total_seconds())
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        continue
                    continue
                try:
                    snapshots = await asyncio.to_thread(snapshots_provider)
                    if inspect.isawaitable(snapshots):
                        snapshots = await snapshots
                    snapshot_tuple = tuple(snapshots or ())
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    error_code = safe_error_code(exc)
                    failure_time = self.clock().astimezone(timezone.utc)
                    snapshot_error = ProactiveEvent(
                        "snapshot-provider",
                        self._snapshot_circuit_target,
                        CandidateKind.MANUAL,
                        stamp(failure_time),
                        "snapshot_provider_failure",
                    )
                    snapshot_state = self.states.update(
                        self._snapshot_circuit_target,
                        lambda latest: latest.with_failure(snapshot_error, failure_time, True, self.config),
                    )
                    self.logger.error("proactive_snapshot_provider_failed error_type=%s error_code=%s retry_at=%s", type(exc).__name__, error_code, snapshot_state.retry_at, extra={"error_type": type(exc).__name__, "error_code": error_code, "retry_at": snapshot_state.retry_at})
                    if self.diagnostic_sink is not None:
                        self.diagnostic_sink("proactive_snapshot_provider_failed", "poller", {"error_type": type(exc).__name__, "error_code": error_code, "retry_at": snapshot_state.retry_at})
                else:
                    self.states.update(
                        self._snapshot_circuit_target,
                        lambda latest: replace(latest, consecutive_failures=0, retry_at=None),
                    )
                    outcomes = await asyncio.to_thread(self.run_once, snapshot_tuple)
                    self.logger.info("proactive_poll_finished snapshot_count=%s outcome_count=%s", len(snapshot_tuple), len(outcomes), extra={"snapshot_count": len(snapshot_tuple), "outcome_count": len(outcomes)})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error_code = safe_error_code(exc)
                self.logger.error("proactive_poll_failed error_type=%s error_code=%s", type(exc).__name__, error_code, extra={"error_type": type(exc).__name__, "error_code": error_code})
                if self.diagnostic_sink is not None:
                    self.diagnostic_sink("proactive_poll_failed", "poller", {"error_type": type(exc).__name__, "error_code": error_code})
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max(1, self.config.interval_seconds))
            except asyncio.TimeoutError:
                continue
        self.logger.info("proactive_poller_stopped")
