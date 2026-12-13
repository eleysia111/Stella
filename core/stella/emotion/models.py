from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..memory.models import normalize_timestamp, utc_now


@dataclass(frozen=True)
class Appraisal:
    event_id: str
    valence: float = 0.0
    arousal: float = 0.0
    novelty: float = 0.0
    relevance: float = 0.5
    goal_impact: float = 0.0
    social_cue: float = 0.0
    confidence: float = 1.0
    occurred_at: str = field(default_factory=utc_now)
    source_event_ids: tuple[str, ...] = ()
    source_memory_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.event_id.strip():
            raise ValueError("event_id must be non-empty")
        for name, low, high in (("valence", -1, 1), ("goal_impact", -1, 1), ("social_cue", -1, 1), ("arousal", 0, 1), ("novelty", 0, 1), ("relevance", 0, 1), ("confidence", 0, 1)):
            value = float(getattr(self, name))
            if not low <= value <= high:
                raise ValueError(f"{name} is out of range")
            object.__setattr__(self, name, value)
        object.__setattr__(self, "occurred_at", normalize_timestamp(self.occurred_at, field_name="occurred_at"))
        object.__setattr__(self, "source_event_ids", tuple(dict.fromkeys(self.source_event_ids)))
        object.__setattr__(self, "source_memory_ids", tuple(dict.fromkeys(self.source_memory_ids)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "valence": self.valence,
            "arousal": self.arousal,
            "novelty": self.novelty,
            "relevance": self.relevance,
            "goal_impact": self.goal_impact,
            "social_cue": self.social_cue,
            "confidence": self.confidence,
            "occurred_at": self.occurred_at,
            "source_event_ids": list(self.source_event_ids),
            "source_memory_ids": list(self.source_memory_ids),
        }


@dataclass(frozen=True)
class EmotionState:
    joy: float = 0.0
    trust: float = 0.0
    sadness: float = 0.0
    anger: float = 0.0
    fear: float = 0.0
    anticipation: float = 0.0
    arousal: float = 0.0
    updated_at: str = field(default_factory=utc_now)
    version: str = "stella.affect/0.1"

    def __post_init__(self) -> None:
        for name in ("joy", "trust", "sadness", "anger", "fear", "anticipation", "arousal"):
            value = float(getattr(self, name))
            if not -1 <= value <= 1:
                raise ValueError(f"{name} is out of range")
            object.__setattr__(self, name, value)
        object.__setattr__(self, "updated_at", normalize_timestamp(self.updated_at, field_name="updated_at"))

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in ("joy", "trust", "sadness", "anger", "fear", "anticipation", "arousal")} | {"updated_at": self.updated_at, "version": self.version}


@dataclass(frozen=True)
class EmotionTransition:
    previous: EmotionState
    current: EmotionState
    event_id: str
    reasons: tuple[str, ...]

