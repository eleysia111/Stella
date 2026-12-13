from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Mapping


def parse_time(value: str, field_name: str = "timestamp") -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def stamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class CandidateKind(str, Enum):
    SCHEDULE = "schedule"
    SILENCE = "silence"
    MEMORY = "memory"
    EMOTION = "emotion"
    SHARE_EVENT = "share_event"
    FOLLOWUP = "followup"
    MANUAL = "manual"
    SOCIAL = "social"


@dataclass(frozen=True)
class ProactiveTarget:
    scope_id: str
    entity_id: str
    conversation_id: str = ""
    conversation_kind: str = "private"

    def __post_init__(self) -> None:
        for name in ("scope_id", "entity_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        if self.conversation_kind not in {"private", "group"}:
            raise ValueError("conversation_kind must be private or group")


@dataclass(frozen=True)
class ProactiveEvent:
    event_id: str
    target: ProactiveTarget
    kind: CandidateKind
    occurred_at: str
    reason_code: str
    hint: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    dedupe_key: str = ""
    expires_at: str | None = None

    def __post_init__(self) -> None:
        if not self.event_id.strip() or not self.reason_code.strip():
            raise ValueError("event_id and reason_code must be non-empty")
        if not isinstance(self.kind, CandidateKind):
            object.__setattr__(self, "kind", CandidateKind(self.kind))
        parse_time(self.occurred_at, "occurred_at")
        if self.expires_at is not None:
            parse_time(self.expires_at, "expires_at")
        object.__setattr__(self, "payload", dict(self.payload))


@dataclass(frozen=True)
class PollConfig:
    enabled: bool = True
    interval_seconds: int = 30
    cooldown_seconds: int = 900
    # Deprecated compatibility field. Stella consumes a delivered event until
    # a new inbound turn resets the conversation state, so a time window does
    # not control duplicate delivery.
    duplicate_window_seconds: int = 300
    silence_after_seconds: int = 3_600
    # A memory revisit is a bounded opportunity after the contact has been
    # quiet long enough.  Its expiry is anchored to that qualification time,
    # rather than to each poll snapshot.
    memory_revisit_window_seconds: int = 14_400
    unanswered_threshold: int = 2
    unanswered_backoff_seconds: int = 1_800
    unanswered_backoff_max_seconds: int = 86_400
    retry_base_seconds: int = 30
    retry_max_seconds: int = 900
    max_failures: int = 3
    role_daily_hard_cap: int = 6
    quiet_start_minute: int = 23 * 60
    quiet_end_minute: int = 7 * 60
    timezone_name: str = "Asia/Shanghai"
    scheduled_local_times: tuple[str, ...] = ()
    schedule_misfire_grace_seconds: int = 300

    def __post_init__(self) -> None:
        for name in ("interval_seconds", "cooldown_seconds", "duplicate_window_seconds", "silence_after_seconds", "memory_revisit_window_seconds", "unanswered_backoff_seconds", "unanswered_backoff_max_seconds", "retry_base_seconds", "retry_max_seconds", "schedule_misfire_grace_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("unanswered_threshold", "max_failures", "role_daily_hard_cap"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        for name in ("quiet_start_minute", "quiet_end_minute"):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value < 1_440:
                raise ValueError(f"{name} must be in [0, 1440)")
        if self.retry_max_seconds < self.retry_base_seconds:
            raise ValueError("retry_max_seconds must be >= retry_base_seconds")
        if not self.timezone_name.strip():
            raise ValueError("timezone_name must be non-empty")
        for value in self.scheduled_local_times:
            hour, minute = _clock_minute(value)
            if not 0 <= hour < 24 or not 0 <= minute < 60:
                raise ValueError("scheduled_local_times must use HH:MM")


def _clock_minute(value: str) -> tuple[int, int]:
    pieces = value.split(":")
    if len(pieces) != 2:
        raise ValueError("scheduled_local_times must use HH:MM")
    return int(pieces[0]), int(pieces[1])


@dataclass(frozen=True)
class PollState:
    last_poll_at: str | None = None
    last_inbound_at: str | None = None
    last_delivery_at: str | None = None
    last_event_key: str = ""
    unanswered_count: int = 0
    consecutive_failures: int = 0
    retry_at: str | None = None
    pending_schedule_keys: tuple[str, ...] = ()
    day_key: str = ""
    sent_today: int = 0
    over_quota_today: int = 0
    delivered_event_keys: tuple[str, ...] = ()
    deferred_event_key: str = ""
    deferred_until: str | None = None
    resolved_event_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("last_poll_at", "last_inbound_at", "last_delivery_at", "retry_at", "deferred_until"):
            value = getattr(self, name)
            if value is not None:
                parse_time(value, name)
        if self.unanswered_count < 0 or self.consecutive_failures < 0 or self.sent_today < 0 or self.over_quota_today < 0:
            raise ValueError("poll counters cannot be negative")
        pending = tuple(dict.fromkeys(str(key).strip() for key in self.pending_schedule_keys if str(key).strip()))
        if any(not key.startswith("schedule:") for key in pending):
            raise ValueError("pending_schedule_keys must contain schedule keys")
        object.__setattr__(self, "pending_schedule_keys", pending)
        delivered = tuple(dict.fromkeys(str(key).strip() for key in self.delivered_event_keys if str(key).strip()))
        object.__setattr__(self, "delivered_event_keys", delivered[-128:])
        resolved = tuple(dict.fromkeys(str(key).strip() for key in self.resolved_event_keys if str(key).strip()))
        object.__setattr__(self, "resolved_event_keys", resolved[-128:])

    def with_inbound(self, when: datetime) -> "PollState":
        return replace(
            self,
            last_inbound_at=stamp(when),
            last_event_key="",
            unanswered_count=0,
            consecutive_failures=0,
            retry_at=None,
            resolved_event_keys=(),
        )

    def with_pending_schedule(self, key: str) -> "PollState":
        if not key.startswith("schedule:"):
            raise ValueError("pending schedule key must start with schedule:")
        if key in self.pending_schedule_keys:
            return self
        return replace(self, pending_schedule_keys=(*self.pending_schedule_keys, key))

    def without_pending_schedule(self, key: str) -> "PollState":
        return replace(self, pending_schedule_keys=tuple(item for item in self.pending_schedule_keys if item != key))

    def with_delivery(self, event: ProactiveEvent, when: datetime) -> "PollState":
        return PollState(
            last_poll_at=self.last_poll_at,
            last_inbound_at=self.last_inbound_at,
            last_delivery_at=stamp(when),
            last_event_key=event.dedupe_key or event.event_id,
            unanswered_count=self.unanswered_count + 1,
            consecutive_failures=0,
            retry_at=None,
            pending_schedule_keys=tuple(key for key in self.pending_schedule_keys if key != (event.dedupe_key or event.event_id)),
            day_key=self.day_key,
            sent_today=self.sent_today + 1,
            over_quota_today=self.over_quota_today + (1 if bool(event.payload.get("over_quota")) else 0),
            delivered_event_keys=(*self.delivered_event_keys, event.dedupe_key or event.event_id)[-128:],
            deferred_event_key="",
            deferred_until=None,
            resolved_event_keys=self.resolved_event_keys,
        )

    def with_defer(self, event: ProactiveEvent, next_at: str | None) -> "PollState":
        return replace(self, deferred_event_key=event.dedupe_key or event.event_id, deferred_until=next_at)

    def without_defer(self) -> "PollState":
        """Clear the remembered candidate when it is no longer deferred."""
        if not self.deferred_event_key and self.deferred_until is None:
            return self
        return replace(self, deferred_event_key="", deferred_until=None)

    def with_resolution(self, event: ProactiveEvent) -> "PollState":
        key = event.dedupe_key or event.event_id
        return replace(self, resolved_event_keys=(*self.resolved_event_keys, key)[-128:], deferred_event_key="", deferred_until=None)

    def with_failure(self, event: ProactiveEvent, when: datetime, retryable: bool, config: PollConfig) -> "PollState":
        failures = self.consecutive_failures + 1
        retry_at = None
        if retryable:
            exponent = min(failures - 1, 30)
            delay = min(config.retry_max_seconds, config.retry_base_seconds * (2 ** exponent))
            retry_at = stamp(when + timedelta(seconds=delay))
        return PollState(
            last_poll_at=self.last_poll_at,
            last_inbound_at=self.last_inbound_at,
            last_delivery_at=self.last_delivery_at,
            last_event_key=self.last_event_key,
            unanswered_count=self.unanswered_count,
            consecutive_failures=failures,
            retry_at=retry_at,
            pending_schedule_keys=self.pending_schedule_keys,
            day_key=self.day_key,
            sent_today=self.sent_today,
            over_quota_today=self.over_quota_today,
            delivered_event_keys=self.delivered_event_keys,
            deferred_event_key=self.deferred_event_key,
            deferred_until=self.deferred_until,
            resolved_event_keys=self.resolved_event_keys,
        )
