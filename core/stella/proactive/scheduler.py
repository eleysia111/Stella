from __future__ import annotations

import json
import tempfile
import threading
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

from .models import CandidateKind, PollConfig, PollState, ProactiveEvent, ProactiveTarget, parse_time, stamp
from .tiers import RelationshipTier, tier_policy
from ..timezone import get_timezone


class PollAction(str, Enum):
    ALLOW = "allow"
    DEFER = "defer"
    SUPPRESS = "suppress"


@dataclass(frozen=True)
class PollDecision:
    action: PollAction
    event_id: str
    reasons: tuple[str, ...]
    next_at: str | None = None


class PollStateBook:
    """Small durable JSON state book; atomic writes keep restarts idempotent."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path).expanduser() if path else None
        self._lock = threading.RLock()
        self._states: dict[str, PollState] = {}
        if self.path and self.path.is_file():
            with self._lock:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._states = {key: PollState(**value) for key, value in raw.items() if isinstance(value, dict)}

    @staticmethod
    def key(target: ProactiveTarget) -> str:
        return "|".join((target.scope_id, target.entity_id, target.conversation_id, target.conversation_kind))

    def get(self, target: ProactiveTarget) -> PollState:
        with self._lock:
            return self._states.get(self.key(target), PollState())

    def put(self, target: ProactiveTarget, state: PollState) -> None:
        with self._lock:
            self._states[self.key(target)] = state
            self._flush_locked()

    def update(self, target: ProactiveTarget, updater: Callable[[PollState], PollState]) -> PollState:
        with self._lock:
            key = self.key(target)
            updated = updater(self._states.get(key, PollState()))
            if not isinstance(updated, PollState):
                raise TypeError("state updater must return PollState")
            self._states[key] = updated
            self._flush_locked()
            return updated

    def _flush_locked(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False)
        temporary_path = Path(handle.name)
        try:
            json.dump({key: value.__dict__ for key, value in self._states.items()}, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
        finally:
            handle.close()
        temporary_path.replace(self.path)


class ProactiveScheduler:
    """Pure poll policy: every send must pass quiet, cooldown and backoff checks."""

    def __init__(self, config: PollConfig) -> None:
        self.config = config

    def evaluate(self, event: ProactiveEvent, state: PollState, *, now: datetime) -> PollDecision:
        current = now.astimezone(timezone.utc)
        if event.expires_at is not None and parse_time(event.expires_at, "expires_at") <= current:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("expired_event",))
        if not self.config.enabled:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("disabled",))
        try:
            tier = RelationshipTier(str(event.payload.get("relationship_tier", "stranger")))
        except ValueError:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("invalid_relationship_tier",))
        carrier = {
            CandidateKind.SCHEDULE: "scheduled_time",
            CandidateKind.SILENCE: "silence",
            CandidateKind.MEMORY: "memory",
            CandidateKind.EMOTION: "emotion",
            CandidateKind.SHARE_EVENT: "share_event",
            CandidateKind.FOLLOWUP: "followup",
            CandidateKind.MANUAL: "manual",
            CandidateKind.SOCIAL: "companionship",
        }[event.kind]
        policy = tier_policy(tier)
        if carrier not in policy.allowed_carriers:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("carrier_not_allowed_for_tier",))
        quiet_until = self.quiet_until(now)
        if quiet_until:
            return PollDecision(PollAction.DEFER, event.event_id, ("quiet_hours",), stamp(quiet_until))
        last_inbound = event.payload.get("last_inbound_at")
        if event.kind is not CandidateKind.SCHEDULE and isinstance(last_inbound, str) and last_inbound.strip():
            silence_delay = max(self.config.silence_after_seconds, policy.min_silence_seconds)
            silence_until = parse_time(last_inbound, "last_inbound_at") + timedelta(seconds=silence_delay)
            if silence_until > current:
                return PollDecision(PollAction.DEFER, event.event_id, ("awaiting_silence",), stamp(silence_until))
        hold = event.payload.get("natural_end_hold_until")
        if isinstance(hold, str) and hold.strip():
            # Desktop D26 §5: the chat wound down naturally; wait until its hold ends.
            hold_until = parse_time(hold, "natural_end_hold_until")
            if hold_until > current:
                return PollDecision(PollAction.DEFER, event.event_id, ("natural_end_hold",), stamp(hold_until))
        if state.retry_at and parse_time(state.retry_at, "retry_at") > current:
            reason = ("failure_circuit_open" if state.consecutive_failures >= self.config.max_failures
                      # Desktop K41: a retry time without a failure is the model's 429 cooldown.
                      else "retry_backoff" if state.consecutive_failures else "model_rate_limited")
            return PollDecision(PollAction.DEFER, event.event_id, (reason,), state.retry_at)
        if state.consecutive_failures >= self.config.max_failures and not state.retry_at:
            recovery_at = current + timedelta(seconds=self.config.retry_max_seconds)
            return PollDecision(PollAction.DEFER, event.event_id, ("failure_circuit_open",), stamp(recovery_at))
        key = event.dedupe_key or event.event_id
        if (state.last_event_key == key and state.last_delivery_at and not state.consecutive_failures) or key in state.delivered_event_keys:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("duplicate_event",))
        if key in state.resolved_event_keys:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("candidate_resolved",))
        day_key = str(event.payload.get("day_key") or "")
        if day_key and state.day_key != day_key:
            state = replace(state, day_key=day_key, sent_today=0, over_quota_today=0)
        hard_cap = max(0, int(event.payload.get("hard_cap", 1)))
        sent_today = max(state.sent_today, int(event.payload.get("sent_today", 0)))
        over_quota_today = max(state.over_quota_today, int(event.payload.get("over_quota_today", 0)))
        quota = max(0, int(event.payload.get("quota", hard_cap)))
        role_sent_today = max(0, int(event.payload.get("role_sent_today", 0)))
        role_hard_cap = max(0, int(event.payload.get("role_daily_hard_cap", self.config.role_daily_hard_cap)))
        if role_sent_today >= role_hard_cap:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("role_daily_hard_cap",))
        if sent_today >= hard_cap:
            return PollDecision(PollAction.SUPPRESS, event.event_id, ("daily_hard_cap",))
        if sent_today >= quota:
            share_value = float(event.payload.get("share_value", 0.0) or 0.0)
            must_share = event.kind is CandidateKind.SHARE_EVENT and share_value >= 0.85 and over_quota_today < 1
            if not must_share:
                return PollDecision(PollAction.SUPPRESS, event.event_id, ("daily_quota_exhausted",))
        # A delivered candidate stays consumed until a new inbound event clears
        # the session state.  This prevents one silent conversation from
        # generating the same follow-up indefinitely.  The window field remains
        # accepted for configuration compatibility with earlier manifests.
        if state.last_delivery_at:
            cooldown = parse_time(state.last_delivery_at, "last_delivery_at") + timedelta(seconds=self.config.cooldown_seconds)
            if cooldown > current:
                return PollDecision(PollAction.DEFER, event.event_id, ("cooldown",), stamp(cooldown))
            if state.unanswered_count >= self.config.unanswered_threshold:
                exponent = state.unanswered_count - self.config.unanswered_threshold
                delay = min(self.config.unanswered_backoff_max_seconds, self.config.unanswered_backoff_seconds * (2 ** exponent))
                backoff = parse_time(state.last_delivery_at, "last_delivery_at") + timedelta(seconds=delay)
                if backoff > current:
                    return PollDecision(PollAction.DEFER, event.event_id, ("unanswered_backoff",), stamp(backoff))
        return PollDecision(PollAction.ALLOW, event.event_id, ("eligible",))

    def quiet_until(self, now: datetime) -> datetime | None:
        local = now.astimezone(_zone(self.config.timezone_name))
        minute = local.hour * 60 + local.minute
        start, end = self.config.quiet_start_minute, self.config.quiet_end_minute
        if start == end:
            return None
        in_quiet = minute >= start or minute < end if start > end else start <= minute < end
        if not in_quiet:
            return None
        date = local.date() + timedelta(days=1 if start > end and minute >= start else 0)
        target = datetime.combine(date, time(end // 60, end % 60), tzinfo=local.tzinfo)
        return target.astimezone(timezone.utc)

    def record_delivery(self, state: PollState, event: ProactiveEvent, *, now: datetime) -> PollState:
        current = now.astimezone(timezone.utc)
        day_key = str(event.payload.get("day_key") or state.day_key)
        if day_key and day_key != state.day_key:
            state = replace(state, day_key=day_key, sent_today=0, over_quota_today=0)
        return state.with_delivery(event, current)

    def record_failure(self, state: PollState, event: ProactiveEvent, *, now: datetime, retryable: bool) -> PollState:
        return state.with_failure(event, now.astimezone(timezone.utc), retryable, self.config)


def _zone(name: str):
    return get_timezone(name)
