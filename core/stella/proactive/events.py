from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from typing import Protocol

from .models import CandidateKind, PollConfig, PollState, ProactiveEvent, ProactiveTarget, stamp, parse_time
from ..timezone import get_timezone
from .tiers import RelationshipTier, tier_policy
from .mood import role_mood_band


@dataclass(frozen=True)
class ShareEvent:
    title: str
    details: str
    source: str = "stella"
    url: str = ""
    event_id: str = ""
    occurred_at: str = ""
    expires_at: str | None = None
    share_value: float = 0.0
    tier_floor: str = "acquaintance"
    mood_delta: float = 0.0
    entry_id: str = ""

    def __post_init__(self) -> None:
        if not self.title.strip() or not self.details.strip():
            raise ValueError("share events require title and details")


class ShareEventSource(Protocol):
    """Provider-neutral source of structured, auditable share candidates."""

    def discover(self, target: ProactiveTarget, *, now: datetime) -> Sequence[ShareEvent]: ...


@dataclass(frozen=True)
class ConversationSnapshot:
    target: ProactiveTarget
    last_inbound_at: str | None = None
    last_inbound_text: str = ""
    memory_hint: str = ""
    emotion_hint: str = ""
    followup_hint: str = ""
    manual_hint: str = ""
    share_events: tuple[ShareEvent, ...] = ()
    relationship_tier: str = "stranger"
    # Composer band mirrors the calculated relationship tier. Primary-user
    # identity remains separate and is used by scheduling and memory policy.
    voice_relationship_band: str = ""
    modulation: str = "none"
    affect: str = "neutral"
    day_key: str = ""
    appetite: float = 0.0
    quota: int = 0
    hard_cap: int = 1
    sent_today: int = 0
    over_quota_today: int = 0
    conversation_context: str = ""
    followup_expires_at: str | None = None
    mood: float = 0.0
    ignored_days: int = 0
    role_mood: float = 0.0
    social_drive: float = 0.0
    role_sent_today: int = 0
    role_daily_hard_cap: int = 6
    last_inbound_answered: bool = False
    world_context: dict[str, str] = field(default_factory=dict)
    # Desktop D26 §5: no proactive message to this person before this time (ISO, UTC).
    natural_end_hold_until: str | None = None


class ProactiveEventBuilder:
    """Builds bounded candidates; it never sends and never calls a model."""

    def __init__(self, config: PollConfig) -> None:
        self.config = config

    def build(
        self,
        snapshot: ConversationSnapshot,
        *,
        now: datetime,
        last_poll_at: str | None = None,
        pending_schedule_keys: Sequence[str] = (),
    ) -> tuple[ProactiveEvent, ...]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        current = now.astimezone(timezone.utc)
        events: list[ProactiveEvent] = []
        local = current.astimezone(_zone(self.config.timezone_name))
        previous = parse_time(last_poll_at, "last_poll_at") if last_poll_at else None
        pending = {key for key in pending_schedule_keys if isinstance(key, str) and key.startswith("schedule:")}
        emitted_schedule_keys: set[str] = set()
        for clock in self.config.scheduled_local_times:
            hour, minute = (int(part) for part in clock.split(":"))
            scheduled_local = datetime.combine(local.date(), datetime.min.time().replace(hour=hour, minute=minute), tzinfo=local.tzinfo)
            scheduled = scheduled_local.astimezone(timezone.utc)
            crossed = previous is not None and previous < scheduled <= current
            recent_misfire = previous is None and timedelta(0) <= current - scheduled <= timedelta(seconds=self.config.schedule_misfire_grace_seconds)
            key = f"schedule:{local.date().isoformat()}:{clock}:{snapshot.target.entity_id}"
            if crossed or recent_misfire or key in pending:
                events.append(self._event(snapshot.target, CandidateKind.SCHEDULE, key, current, "scheduled_time", f"It is {clock} locally."))
                emitted_schedule_keys.add(key)
        for key in sorted(pending - emitted_schedule_keys):
            if key.startswith(f"schedule:{local.date().isoformat()}:") and key.endswith(f":{snapshot.target.entity_id}"):
                events.append(self._event(snapshot.target, CandidateKind.SCHEDULE, key, current, "scheduled_time", "A scheduled message is pending delivery."))
        if snapshot.last_inbound_at:
            last = parse_time(snapshot.last_inbound_at, "last_inbound_at")
            if (current - last).total_seconds() >= self.config.silence_after_seconds:
                key = f"silence:{snapshot.target.entity_id}:{stamp(last)}"
                events.append(self._event(snapshot.target, CandidateKind.SILENCE, key, current, "conversation_silence", snapshot.last_inbound_text, {"last_inbound_at": stamp(last)}))
        if snapshot.memory_hint.strip() and not snapshot.last_inbound_answered:
            key = f"memory:{snapshot.target.entity_id}:{snapshot.last_inbound_at or 'current'}"
            payload = {"last_inbound_at": snapshot.last_inbound_at} if snapshot.last_inbound_at else {}
            memory_event = self._event(snapshot.target, CandidateKind.MEMORY, key, current, "memory_revisit", snapshot.memory_hint, payload)
            if snapshot.last_inbound_at:
                try:
                    tier = RelationshipTier(snapshot.relationship_tier)
                except ValueError:
                    tier = RelationshipTier.STRANGER
                qualification_at = parse_time(snapshot.last_inbound_at, "last_inbound_at") + timedelta(
                    seconds=max(self.config.silence_after_seconds, tier_policy(tier).min_silence_seconds)
                )
            else:
                qualification_at = current
            memory_expiry = qualification_at + timedelta(seconds=self.config.memory_revisit_window_seconds)
            memory_event = replace(memory_event, expires_at=stamp(memory_expiry), payload={
                **memory_event.payload,
                "qualification_at": stamp(qualification_at),
                "memory_window_expires_at": stamp(memory_expiry),
            })
            if memory_expiry > current:
                events.append(memory_event)
        if snapshot.emotion_hint.strip():
            key = f"emotion:{snapshot.target.entity_id}:{snapshot.last_inbound_at or 'current'}"
            payload = {"last_inbound_at": snapshot.last_inbound_at} if snapshot.last_inbound_at else None
            events.append(self._event(snapshot.target, CandidateKind.EMOTION, key, current, "affect_followup", snapshot.emotion_hint, payload))
        social_motive = self._social_motive(snapshot) if snapshot.target.conversation_kind == "private" else None
        if social_motive is not None:
            motive, hint = social_motive
            key = f"social:{snapshot.day_key or local.date().isoformat()}:{snapshot.target.entity_id}"
            payload = {
                "last_inbound_at": snapshot.last_inbound_at,
                "social_motive": motive,
                "role_mood": snapshot.role_mood,
                "social_drive": snapshot.social_drive,
            }
            events.append(self._event(snapshot.target, CandidateKind.SOCIAL, key, current, motive, hint, payload))
        if snapshot.followup_hint.strip():
            key = f"followup:{local.date().isoformat()}:{snapshot.target.entity_id}:{_digest(snapshot.followup_hint)}"
            payload = {"last_inbound_at": snapshot.last_inbound_at} if snapshot.last_inbound_at else {}
            followup = self._event(snapshot.target, CandidateKind.FOLLOWUP, key, current, "unfinished_followup", snapshot.followup_hint, payload)
            if snapshot.followup_expires_at:
                followup = replace(followup, expires_at=stamp(min(parse_time(followup.expires_at), parse_time(snapshot.followup_expires_at))))
            events.append(followup)
        if snapshot.manual_hint.strip():
            key = f"manual:{snapshot.target.entity_id}:{_digest(snapshot.manual_hint)}"
            events.append(self._event(snapshot.target, CandidateKind.MANUAL, key, current, "manual_injection", snapshot.manual_hint))
        for share in snapshot.share_events:
            from .temporal import current_share
            share = current_share(share, now=current, timezone_name=self.config.timezone_name)
            if share is None:
                continue
            stable = share.event_id or _digest(f"{share.title}|{share.details}|{share.url}")
            try:
                recipient_tier = RelationshipTier(snapshot.relationship_tier)
                minimum_tier = RelationshipTier(share.tier_floor)
            except ValueError:
                recipient_tier = RelationshipTier.STRANGER
                minimum_tier = RelationshipTier.ACQUAINTANCE
            if recipient_tier.rank < minimum_tier.rank:
                continue
            key = f"share:{snapshot.target.entity_id}:{stable}"
            payload = {
                "title": share.title,
                "details": share.details,
                "source": share.source,
                "url": share.url,
                "share_value": float(share.share_value),
                "tier_floor": share.tier_floor,
                "mood_delta": float(share.mood_delta),
                "source_occurred_at": share.occurred_at,
                "source_expires_at": share.expires_at,
            }
            if snapshot.last_inbound_at:
                payload["last_inbound_at"] = snapshot.last_inbound_at
            event = self._event(snapshot.target, CandidateKind.SHARE_EVENT, key, current, "share_event", share.details, payload)
            events.append(replace(event, expires_at=stamp(min(parse_time(event.expires_at, "expires_at"), parse_time(share.expires_at, "share.expires_at")))))
        events = [replace(event, payload={
            **event.payload,
            "relationship_tier": snapshot.relationship_tier,
            "voice_relationship_band": snapshot.voice_relationship_band or snapshot.relationship_tier,
            "modulation": snapshot.modulation,
            "affect": snapshot.affect,
            "mood": snapshot.mood,
            "ignored_days": snapshot.ignored_days,
            "day_key": snapshot.day_key,
            "appetite": snapshot.appetite,
            "quota": snapshot.quota,
            "hard_cap": snapshot.hard_cap,
            "sent_today": snapshot.sent_today,
            "over_quota_today": snapshot.over_quota_today,
            "role_sent_today": snapshot.role_sent_today,
            "role_daily_hard_cap": snapshot.role_daily_hard_cap,
            "world_context": dict(snapshot.world_context),
            "over_quota": snapshot.sent_today >= snapshot.quota and event.kind is CandidateKind.SHARE_EVENT and float(event.payload.get("share_value", 0.0) or 0.0) >= 0.85,
        }) for event in events]
        def order(event):
            tier_weight = {"stranger": 0.0, "acquaintance": 0.25, "close": 0.5, "romantic_interest": 0.75, "confirmed_romance": 1.0}.get(str(event.payload.get("relationship_tier", "stranger")), 0.0)
            material = float(event.payload.get("share_value", 0.0) or 0.0)
            base = {CandidateKind.SCHEDULE: 2.0, CandidateKind.SHARE_EVENT: 1.0 + material, CandidateKind.MEMORY: 0.75, CandidateKind.EMOTION: 0.65, CandidateKind.SOCIAL: 0.72, CandidateKind.SILENCE: 0.45, CandidateKind.FOLLOWUP: 0.8, CandidateKind.MANUAL: 1.5}.get(event.kind, 0.0)
            score = base + tier_weight + (0.15 if str(event.payload.get("affect")) in {"warm", "playful"} else 0.0)
            schedule_minute = 0
            if event.kind is CandidateKind.SCHEDULE:
                try:
                    pieces = event.dedupe_key.split(":", 4)
                    hour, minute = int(pieces[2]), int(pieces[3])
                    schedule_minute = hour * 60 + minute
                except (IndexError, ValueError):
                    schedule_minute = 1_440
            return -score, schedule_minute, event.event_id

        # Every ephemeral candidate is bounded by the local calendar day.
        from .temporal import day_window
        _, midnight = day_window(current, self.config.timezone_name)
        bounded = []
        for event in sorted(events, key=order):
            expiry = parse_time(event.expires_at, "expires_at")
            # Memory candidates are anchored to the last inbound turn and may
            # legitimately cross midnight while waiting for a close-tier
            # silence threshold.  World/share and other ephemeral candidates
            # remain bounded by the local calendar day.
            if event.kind is CandidateKind.MEMORY:
                if expiry > current:
                    bounded.append(event)
                continue
            bounded.append(replace(event, expires_at=stamp(min(expiry, midnight))))
        return tuple(bounded)

    @staticmethod
    def _event(target: ProactiveTarget, kind: CandidateKind, key: str, now: datetime, reason: str, hint: str, payload: dict[str, Any] | None = None) -> ProactiveEvent:
        event_id = f"proactive-{_digest(key)}"
        return ProactiveEvent(event_id, target, kind, stamp(now), reason, hint, payload or {}, key, stamp(now + timedelta(minutes=10)))

    @staticmethod
    def _social_motive(snapshot: ConversationSnapshot) -> tuple[str, str] | None:
        if snapshot.relationship_tier not in {"close", "romantic_interest", "confirmed_romance"}:
            return None
        if snapshot.ignored_days >= 2 or snapshot.affect == "hurt" or snapshot.modulation == "tense":
            return None
        mood_band = role_mood_band(snapshot.role_mood)
        if mood_band == "positive":
            return ("share_good_mood", "The role is in a good mood and feels like sharing a small personal moment.")
        if mood_band == "low":
            if snapshot.affect in {"angry", "hurt"}:
                return None
            return ("seek_company", "The role feels a little low and would welcome a gentle moment of company; do not ask for reassurance or pressure a reply.")
        if snapshot.social_drive >= 0.32:
            return ("reconnect", "The role feels like reconnecting with this close contact; use a shared conversational hook if available and keep it low-pressure.")
        return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]


def _zone(name: str):
    return get_timezone(name)
