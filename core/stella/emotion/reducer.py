from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timezone

from .models import Appraisal, EmotionState, EmotionTransition
from ..memory.models import utc_now
from ..memory.store import MemoryStore


class EmotionReducer:
    """Deterministic appraisal -> state reducer with time decay and persistence."""

    def __init__(self, store: MemoryStore, *, decay_hours: float = 18.0) -> None:
        self.store = store
        self.decay_hours = decay_hours

    def load(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> EmotionState:
        raw = self.store.get_emotion(scope_id=scope_id, role_id=role_id, subject_entity_id=subject_entity_id)
        return EmotionState(**raw) if raw else EmotionState()

    def decay(self, *, scope_id: str, role_id: str, subject_entity_id: str, now: str | None = None) -> EmotionState:
        """Apply time decay even when no new appraisal event arrives."""
        previous = self.load(scope_id=scope_id, role_id=role_id, subject_entity_id=subject_entity_id)
        timestamp = now or utc_now()
        # Decay is evaluated from the last material state change. Polling is
        # read-only, so an idle contact does not create a write/audit every tick.
        return _decay(previous, timestamp, self.decay_hours)

    def reduce(self, appraisal: Appraisal, *, scope_id: str, role_id: str, subject_entity_id: str, now: str | None = None) -> EmotionTransition:
        previous = self.load(scope_id=scope_id, role_id=role_id, subject_entity_id=subject_entity_id)
        timestamp = now or utc_now()
        decayed = _decay(previous, timestamp, self.decay_hours)
        strength = appraisal.confidence * (0.35 + 0.65 * appraisal.relevance)
        valence = appraisal.valence * strength
        arousal = appraisal.arousal * strength
        current = EmotionState(
            joy=_clamp(decayed.joy + max(0.0, valence) * 0.30 + max(0.0, appraisal.goal_impact) * 0.10),
            trust=_clamp(decayed.trust + max(0.0, appraisal.social_cue) * 0.20),
            sadness=_clamp(decayed.sadness + max(0.0, -valence) * 0.18),
            anger=_clamp(decayed.anger + max(0.0, -valence) * max(0.0, appraisal.goal_impact) * 0.20),
            fear=_clamp(decayed.fear + max(0.0, -appraisal.social_cue) * 0.20 + max(0.0, -appraisal.goal_impact) * 0.12),
            anticipation=_clamp(decayed.anticipation + appraisal.novelty * 0.18),
            arousal=_clamp(decayed.arousal + arousal * 0.40),
            updated_at=timestamp,
        )
        _, persisted_previous, persisted_current, committed = self.store.commit_emotion_transition(
            scope_id=scope_id,
            role_id=role_id,
            subject_entity_id=subject_entity_id,
            event_id=appraisal.event_id,
            appraisal=appraisal.to_dict(),
            previous=previous.to_dict(),
            current=current.to_dict(),
            occurred_at=timestamp,
        )
        if not committed:
            return EmotionTransition(EmotionState(**persisted_previous), EmotionState(**persisted_current), appraisal.event_id, ("duplicate",))
        reasons = tuple(name for name, value in current.to_dict().items() if name not in {"updated_at", "version"} and abs(float(value)) >= 0.05)
        return EmotionTransition(previous, current, appraisal.event_id, reasons)

    def replay(self, *, scope_id: str, role_id: str, subject_entity_id: str) -> tuple[EmotionTransition, ...]:
        """Replay the persisted event ledger in insertion order for audit checks."""
        rows = self.store.list_emotion_events(scope_id=scope_id, role_id=role_id, subject_entity_id=subject_entity_id)
        return tuple(
            EmotionTransition(
                EmotionState(**row["previous"]),
                EmotionState(**row["current"]),
                row["event_id"],
                (),
            )
            for row in rows
        )


def _decay(state: EmotionState, timestamp: str, decay_hours: float) -> EmotionState:
    old = datetime.fromisoformat(state.updated_at.replace("Z", "+00:00"))
    new = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    elapsed = max(0.0, (new - old).total_seconds() / 3600.0)
    factor = math.exp(-elapsed / max(0.1, decay_hours))
    return replace(state, **{name: getattr(state, name) * factor for name in ("joy", "trust", "sadness", "anger", "fear", "anticipation", "arousal")}, updated_at=timestamp)


def _clamp(value: float) -> float:
    return max(-1.0, min(1.0, value))

