"""Atomic mood projection and idempotent event accounting."""

from __future__ import annotations

import hashlib
import json
import math
import random
from dataclasses import dataclass
from datetime import date
from uuid import uuid4

from ..emotion.models import EmotionState
from ..memory.models import RelationshipState, utc_now
from .tiers import RelationshipTier, closeness, tier_policy


_TIER_BASELINES = {
    RelationshipTier.STRANGER: 0.0, RelationshipTier.ACQUAINTANCE: 0.05,
    RelationshipTier.CLOSE: 0.10, RelationshipTier.ROMANTIC_INTEREST: 0.15,
    RelationshipTier.CONFIRMED_ROMANCE: 0.20,
}


def _clamp(value):
    return max(-1.0, min(1.0, _finite(value)))


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non_finite_role_mood_input")
    return number


ROLE_MATERIAL_WEIGHT = 0.05
ROLE_RESPONSE_REWARD_STEP = 0.20
ROLE_RESPONSE_REWARD_CAP = 0.40


@dataclass(frozen=True)
class RoleMoodDriver:
    event_id: str
    entry_id: str
    material: str
    delta: float


@dataclass(frozen=True)
class RoleMoodProjection:
    day_key: str
    mood: float
    components: dict[str, float]
    drivers: tuple[RoleMoodDriver, ...] = ()
    source: str = "projected"


def role_mood_band(value: float) -> str:
    if value >= 0.55:
        return "positive"
    if value <= -0.45:
        return "low"
    return "neutral"


def _world_event_parts(event) -> tuple[str, float, str, str]:
    if isinstance(event, RoleMoodDriver):
        event_id, delta, entry_id, material = event.event_id, float(event.delta), event.entry_id, event.material
    elif isinstance(event, dict):
        if "delta" not in event:
            raise ValueError("missing_role_mood_world_event_delta")
        event_id, delta, entry_id, material = (
            str(event.get("event_id", "")), float(event["delta"]),
            str(event.get("entry_id", "")), str(event.get("material", "")),
        )
    else:
        values = tuple(event)
        if len(values) == 2:
            event_id, delta, entry_id, material = str(values[0]), float(values[1]), "", ""
        elif len(values) >= 4:
            event_id, delta, entry_id, material = (
                str(values[0]), float(values[1]), str(values[2]), str(values[3]),
            )
        else:
            raise ValueError("invalid_role_mood_world_event")
    if not math.isfinite(delta):
        raise ValueError("invalid_role_mood_world_event_delta")
    return event_id, delta, entry_id, material


def project_role_mood(*, role_id: str, day_key: str,
                      previous: dict | None = None, current: dict | None = None,
                      material: float | None = None, world_events=()) -> RoleMoodProjection:
    """Pure daily role-mood projection shared by persistence and read-only APIs."""
    if current is not None:
        components = dict(current["components"])
        mood = _finite(current["mood"])
    else:
        components = {
            "rho_carryover": 0.30 * _finite(previous["mood"]) if previous else 0.0,
            "epsilon_seed_disturbance": random.Random(
                int.from_bytes(hashlib.sha256(f"{role_id}:{day_key}".encode()).digest()[:8], "big")
            ).uniform(-0.25, 0.25) if previous else 0.0,
            "weekday_rhythm": (date.fromisoformat(day_key).weekday() - 3) / 3 * 0.08 if previous else 0.0,
            "material": 0.0,
        }
        mood = _clamp(sum(components.values()))

    if material is not None:
        value = min(2.0, max(0.0, _finite(material))) * ROLE_MATERIAL_WEIGHT
        mood = _clamp(mood + value - float(components.get("material", 0.0)))
        components["material"] = value

    drivers = []
    seen_event_ids: set[str] = set()
    for event in world_events:
        event_id, raw_delta, entry_id, details = _world_event_parts(event)
        if event_id in seen_event_ids:
            continue
        seen_event_ids.add(event_id)
        delta = _clamp(raw_delta)
        mood = _clamp(mood + delta)
        components["world_event_delta"] = _finite(components.get("world_event_delta", 0.0)) + delta
        if delta != 0.0:
            drivers.append(RoleMoodDriver(event_id, entry_id, details, delta))
    return RoleMoodProjection(day_key, mood, components, tuple(drivers))


@dataclass(frozen=True)
class MoodSnapshot:
    day_key: str
    mood: float
    appetite: float
    quota: int
    hard_cap: int
    sent_today: int
    over_quota_today: int
    affect: str
    components: dict[str, float]
    role_mood: float
    connection_drive: float = 0.0


class MoodEngine:
    def __init__(self, store, *, role_id: str = "stella") -> None:
        self.store = store
        self.role_id = role_id

    def role_daily_sent(self, *, day_key: str) -> int:
        """Return the role-wide daily count, seeding from legacy per-contact rows once."""
        with self.store.transaction() as tx:
            row = tx.execute("SELECT sent FROM proactive_daily_usage WHERE role_id=? AND day_key=?", (self.role_id, day_key)).fetchone()
            if row is None:
                legacy = tx.execute("SELECT COALESCE(SUM(sent), 0) FROM mood_daily WHERE role_id=? AND day_key=?", (self.role_id, day_key)).fetchone()
                sent = max(0, int(legacy[0] or 0))
                tx.execute("INSERT OR IGNORE INTO proactive_daily_usage VALUES(?,?,?,?)", (self.role_id, day_key, sent, utc_now()))
                return sent
            return max(0, int(row[0]))

    def snapshot(self, *, scope_id: str, subject_entity_id: str, day_key: str,
                 relationship: RelationshipState | None, relationship_tier: RelationshipTier | None = None,
                 emotion: EmotionState | None = None, material: float | None = None,
                 recent_warmth: float = 0.0, ignored_streak: int = 0, world_events=()) -> MoodSnapshot:
        """Project and persist together; stale polls cannot overwrite deliveries."""
        tier = relationship_tier or (RelationshipTier.CLOSE if relationship and closeness(relationship) >= 0.35 else RelationshipTier.ACQUAINTANCE if relationship and closeness(relationship) >= 0.15 else RelationshipTier.STRANGER)
        broken = sum(1 for row in self.store.list_commitments(scope_id=scope_id, role_id=self.role_id,
            subject_entity_id=subject_entity_id, statuses=("broken",))
            if (window := row.get("commitment", row).get("window")) and window[0] <= day_key <= window[-1])
        with self.store.transaction() as tx:
            tx.execute("BEGIN IMMEDIATE")
            previous = self.store.get_mood_daily(scope_id=scope_id, role_id=self.role_id, subject_entity_id=subject_entity_id, day_key=day_key)
            role = self.store.get_role_mood_daily(role_id=self.role_id, day_key=day_key)
            carry = self.store.get_previous_role_mood_daily(role_id=self.role_id, before_day_key=day_key)
            accepted_events = []
            for event in world_events:
                event_id, delta, entry_id, details = _world_event_parts(event)
                if self._claim(tx, "world", event_id, day_key):
                    delta = _clamp(delta)
                    accepted_events.append((event_id, delta, entry_id, details))
                    self.store._audit_tx(tx, "mood_world_event", event_id, {"day_key": day_key, "delta": delta})
            role_projection = project_role_mood(
                role_id=self.role_id, day_key=day_key, previous=carry, current=role,
                material=material, world_events=accepted_events,
            )
            role_mood = role_projection.mood
            rc = role_projection.components
            old = dict(previous["components"]) if previous else {}
            baseline = _TIER_BASELINES[tier]
            active = emotion or EmotionState()
            affect_term = 0.15 * _clamp(active.joy - active.sadness - active.anger - active.fear)
            broken_term = -0.20 * min(1, broken)
            if previous:
                mood = _clamp(float(previous["mood"]) + role_mood - float(old.get("role_mood_anchor", role_mood))
                    + baseline - float(old.get("mu_tier_baseline", baseline))
                    + broken_term - float(old.get("commitment_broken", broken_term))
                    + affect_term - float(old.get("emotion_term", 0.0)))
            else:
                mood = _clamp(role_mood + baseline + broken_term + affect_term)
            ignored = max(0, min(3, int(ignored_streak)))
            appetite = _clamp(0.55 * mood + 0.25 * tier.rank / 4 + 0.20 * _clamp(recent_warmth) - 0.20 * ignored)
            relation_safety = closeness(relationship)
            tension = max(0.0, relationship.tension) if relationship else 0.0
            connection_drive = _clamp(
                0.50 * relation_safety
                + 0.25 * max(0.0, _clamp(recent_warmth))
                + 0.25 * abs(role_mood)
                - 0.18 * ignored
                - 0.15 * tension
            )
            policy = tier_policy(tier)
            quota = max(0, min(policy.hard_cap, policy.nominal_quota + (1 if appetite >= 0.55 else -1 if appetite <= -0.45 else 0)))
            affect = "hurt" if mood < -0.45 and relationship and relationship.tension >= 0.35 else "quiet" if mood < -0.45 else "warm" if mood >= 0.55 and tier.rank >= 2 else "playful" if mood >= 0.55 else "neutral"
            components = {**old, **{k: v for k, v in rc.items() if k not in {"response_reward", "delivery_cost"}},
                "role_mood_anchor": role_mood, "mu_tier_baseline": baseline, "commitment_broken": broken_term,
                "emotion_term": affect_term, "emotion_joy": active.joy, "recent_warmth": recent_warmth, "ignored_streak": ignored}
            snapshot = MoodSnapshot(day_key, mood, appetite, quota, policy.hard_cap,
                int(previous["sent"]) if previous else 0, int(previous["over_quota"]) if previous else 0,
                affect, components, role_mood, connection_drive)
            self._save(tx, scope_id, subject_entity_id, snapshot, rc)
            return snapshot

    def persist(self, *, scope_id: str, subject_entity_id: str, snapshot: MoodSnapshot) -> None:
        """Compatibility: snapshot already commits atomically; never replay stale state."""
        if self.store.get_mood_daily(scope_id=scope_id, role_id=self.role_id, subject_entity_id=subject_entity_id, day_key=snapshot.day_key) is None:
            raise KeyError("mood_snapshot_not_projected")

    def _claim(self, tx, kind: str, event_id: str, day_key: str) -> bool:
        checkpoint_id = self.store.mood_event_checkpoint_id(
            role_id=self.role_id, kind=kind, event_id=event_id,
        )
        return tx.execute("INSERT OR IGNORE INTO service_checkpoints VALUES(?,?,?)",
            (checkpoint_id, day_key, utc_now())).rowcount == 1

    def role_daily_projection(self, *, day_key: str, material: float | None = None,
                              world_events=()) -> RoleMoodProjection:
        """Read today's persisted role mood or project it without claiming or writing."""
        with self.store.transaction() as tx:
            tx.execute("BEGIN")
            current = self.store.get_role_mood_daily(role_id=self.role_id, day_key=day_key)
            events_by_id = {}
            for event in world_events:
                event_parts = _world_event_parts(event)
                events_by_id.setdefault(event_parts[0], event_parts)
            events = tuple(events_by_id.values())
            if current is not None:
                drivers = tuple(
                    RoleMoodDriver(event_id, entry_id, details, _clamp(delta))
                    for event_id, delta, entry_id, details in events
                    if _clamp(delta) != 0.0 and self.store.has_mood_event_claim(
                        role_id=self.role_id, kind="world", event_id=event_id, day_key=day_key,
                    )
                )
                return RoleMoodProjection(
                    day_key, float(current["mood"]), dict(current["components"]), drivers, "persisted",
                )

            previous = self.store.get_previous_role_mood_daily(
                role_id=self.role_id, before_day_key=day_key,
            )
            unclaimed = tuple(
                event for event in events
                if not self.store.has_mood_event_claim(
                    role_id=self.role_id, kind="world", event_id=event[0], day_key=day_key,
                )
            )
            return project_role_mood(
                role_id=self.role_id, day_key=day_key, previous=previous,
                material=material, world_events=unclaimed,
            )

    def _save(self, tx, scope: str, subject: str, snapshot: MoodSnapshot, role_components: dict) -> None:
        timestamp = utc_now()
        self.store._register_role_scope_tx(tx, role_id=self.role_id, scope_id=scope)
        tx.execute("INSERT INTO mood_role_daily VALUES(?,?,?,?,?) ON CONFLICT(role_id,day_key) DO UPDATE SET mood=excluded.mood, components_json=excluded.components_json, updated_at=excluded.updated_at WHERE mood != excluded.mood OR components_json != excluded.components_json",
            (self.role_id, snapshot.day_key, snapshot.role_mood, json.dumps(role_components, sort_keys=True), timestamp))
        tx.execute("INSERT INTO mood_daily VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(scope_id,role_id,subject_entity_id,day_key) DO UPDATE SET mood=excluded.mood, appetite_json=excluded.appetite_json, quota=excluded.quota, sent=excluded.sent, components_json=excluded.components_json, updated_at=excluded.updated_at WHERE mood != excluded.mood OR appetite_json != excluded.appetite_json OR quota != excluded.quota OR sent != excluded.sent OR components_json != excluded.components_json",
            (scope, self.role_id, subject, snapshot.day_key, snapshot.mood,
             json.dumps({"value": snapshot.appetite, "affect": snapshot.affect}, sort_keys=True), snapshot.quota,
             snapshot.sent_today, json.dumps({**snapshot.components, "over_quota": snapshot.over_quota_today}, sort_keys=True), timestamp))

    def _adjust(self, *, scope_id: str, subject_entity_id: str, day_key: str, event_id: str | None, delivery: bool, over_quota: bool = False) -> None:
        if self.store.get_mood_daily(scope_id=scope_id, role_id=self.role_id, subject_entity_id=subject_entity_id, day_key=day_key) is None:
            self.snapshot(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key, relationship=None)
        event_id = event_id or uuid4().hex
        with self.store.transaction() as tx:
            tx.execute("BEGIN IMMEDIATE")
            if not self._claim(tx, "delivery" if delivery else "response", f"{scope_id}:{subject_entity_id}:{event_id}", day_key):
                return
            current = self.store.get_mood_daily(scope_id=scope_id, role_id=self.role_id, subject_entity_id=subject_entity_id, day_key=day_key)
            role = self.store.get_role_mood_daily(role_id=self.role_id, day_key=day_key)
            if delivery:
                usage = tx.execute("SELECT sent FROM proactive_daily_usage WHERE role_id=? AND day_key=?", (self.role_id, day_key)).fetchone()
                if usage is None:
                    legacy = tx.execute("SELECT COALESCE(SUM(sent), 0) FROM mood_daily WHERE role_id=? AND day_key=?", (self.role_id, day_key)).fetchone()
                    tx.execute("INSERT OR IGNORE INTO proactive_daily_usage VALUES(?,?,?,?)", (self.role_id, day_key, max(0, int(legacy[0] or 0)), utc_now()))
                tx.execute("UPDATE proactive_daily_usage SET sent=sent+1, updated_at=? WHERE role_id=? AND day_key=?", (utc_now(), self.role_id, day_key))
            components = dict(current["components"])
            rc = dict(role["components"])
            contact_delta = -0.15 if delivery else ROLE_RESPONSE_REWARD_STEP
            role_delta = contact_delta
            if not delivery:
                role_reward = max(0.0, float(rc.get("response_reward", 0.0)))
                remaining = max(0.0, ROLE_RESPONSE_REWARD_CAP - role_reward)
                role_delta = min(ROLE_RESPONSE_REWARD_STEP, remaining)
                if role_delta > 0.0 and not self._claim(tx, "response_reward", event_id, day_key):
                    role_delta = 0.0
            term = "delivery_cost" if delivery else "response_reward"
            role_mood = _clamp(role["mood"] + role_delta)
            contact_adjustment = role_delta if delivery else contact_delta
            mood = _clamp(
                current["mood"]
                + role["mood"]
                - float(components.get("role_mood_anchor", role["mood"]))
                + contact_adjustment
            )
            if delivery:
                rc[term] = float(rc.get(term, 0.0)) + abs(role_delta)
            else:
                rc[term] = min(ROLE_RESPONSE_REWARD_CAP, role_reward + abs(role_delta))
            components[term] = float(components.get(term, 0.0)) + abs(contact_delta)
            components["role_mood_anchor"] = role_mood
            if not delivery:
                components["ignored_streak"] = 0
            snap = MoodSnapshot(day_key, mood, current["appetite"].get("value", 0), current["quota"], 0,
                current["sent"] + int(delivery), current["over_quota"] + int(delivery and over_quota),
                current["appetite"].get("affect", "neutral"), components, role_mood)
            self._save(tx, scope_id, subject_entity_id, snap, rc)
            self.store._audit_tx(tx, "proactive_mood_delivery" if delivery else "mood_response", event_id or subject_entity_id,
                {"scope_id": scope_id, "subject_entity_id": subject_entity_id, "day_key": day_key,
                 "delta": contact_delta, "role_mood_delta": role_delta})

    def record_delivery(self, *, scope_id: str, subject_entity_id: str, day_key: str, over_quota: bool = False, event_id: str | None = None) -> None:
        self._adjust(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key, event_id=event_id, delivery=True, over_quota=over_quota)

    def record_response(self, *, scope_id: str, subject_entity_id: str, day_key: str, event_id: str | None = None) -> None:
        self._adjust(scope_id=scope_id, subject_entity_id=subject_entity_id, day_key=day_key, event_id=event_id, delivery=False)


__all__ = ["MoodEngine", "MoodSnapshot", "RoleMoodDriver", "RoleMoodProjection", "project_role_mood", "role_mood_band"]
