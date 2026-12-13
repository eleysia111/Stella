from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_timestamp(value: str | None, *, field_name: str, allow_none: bool = False) -> str | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be an ISO 8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO 8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field_name} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class MemoryLayer(str, Enum):
    EVENT = "event"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PROCEDURAL = "procedural"
    CORE_PROFILE = "core_profile"
    SESSION = "session"
    BELIEF = "belief"


class MemoryTier(str, Enum):
    HOT = "hot"
    WARM = "warm"
    COLD = "cold"


class Lifecycle(str, Enum):
    CANDIDATE = "candidate"
    ACTIVE = "active"
    CONSOLIDATED = "consolidated"
    TOMBSTONED = "tombstoned"


class ScopeKind(str, Enum):
    ROLE_PRIVATE = "role_private"
    USER_GLOBAL = "user_global"
    HOUSEHOLD_SHARED = "household_shared"
    SESSION = "session"


@dataclass(frozen=True)
class MemoryRecord:
    memory_id: str
    scope_id: str
    content: str
    layer: MemoryLayer
    tier: MemoryTier = MemoryTier.WARM
    source: str = "stella"
    entity_ids: tuple[str, ...] = ()
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    valid_at: str | None = None
    invalid_at: str | None = None
    importance: float = 0.5
    confidence: float = 1.0
    lifecycle: Lifecycle = Lifecycle.ACTIVE
    metadata: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, Any] = field(default_factory=dict)
    access_count: int = 0
    scope_kind: ScopeKind = ScopeKind.USER_GLOBAL
    role_id: str | None = None
    audience: tuple[str, ...] = ()
    origin_memory_id: str | None = None
    expires_at: str | None = None

    def __post_init__(self) -> None:
        for name in ("memory_id", "scope_id", "content", "source"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        if not isinstance(self.layer, MemoryLayer):
            object.__setattr__(self, "layer", MemoryLayer(self.layer))
        if not isinstance(self.tier, MemoryTier):
            object.__setattr__(self, "tier", MemoryTier(self.tier))
        if not isinstance(self.lifecycle, Lifecycle):
            object.__setattr__(self, "lifecycle", Lifecycle(self.lifecycle))
        if not isinstance(self.scope_kind, ScopeKind):
            object.__setattr__(self, "scope_kind", ScopeKind(self.scope_kind))
        if self.role_id is not None:
            if not isinstance(self.role_id, str) or not self.role_id.strip():
                raise ValueError("role_id must be non-empty when provided")
            object.__setattr__(self, "role_id", self.role_id.strip())
        entities = tuple(dict.fromkeys(item.strip() for item in self.entity_ids if isinstance(item, str) and item.strip()))
        object.__setattr__(self, "entity_ids", entities)
        object.__setattr__(self, "created_at", normalize_timestamp(self.created_at, field_name="created_at"))
        object.__setattr__(self, "updated_at", normalize_timestamp(self.updated_at, field_name="updated_at"))
        object.__setattr__(self, "valid_at", normalize_timestamp(self.valid_at, field_name="valid_at", allow_none=True))
        object.__setattr__(self, "invalid_at", normalize_timestamp(self.invalid_at, field_name="invalid_at", allow_none=True))
        object.__setattr__(self, "expires_at", normalize_timestamp(self.expires_at, field_name="expires_at", allow_none=True))
        for name in ("importance", "confidence"):
            value = float(getattr(self, name))
            if not 0 <= value <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
            object.__setattr__(self, name, value)
        if type(self.access_count) is not int or self.access_count < 0:
            raise ValueError("access_count must be a non-negative integer")
        object.__setattr__(self, "metadata", dict(self.metadata))
        object.__setattr__(self, "provenance", dict(self.provenance))
        object.__setattr__(self, "audience", tuple(dict.fromkeys(item.strip() for item in self.audience if isinstance(item, str) and item.strip())))

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "scope_id": self.scope_id,
            "content": self.content,
            "layer": self.layer.value,
            "tier": self.tier.value,
            "source": self.source,
            "entity_ids": list(self.entity_ids),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "valid_at": self.valid_at,
            "invalid_at": self.invalid_at,
            "importance": self.importance,
            "confidence": self.confidence,
            "lifecycle": self.lifecycle.value,
            "metadata": dict(self.metadata),
            "provenance": dict(self.provenance),
            "access_count": self.access_count,
            "scope_kind": self.scope_kind.value,
            "role_id": self.role_id,
            "audience": list(self.audience),
            "origin_memory_id": self.origin_memory_id,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class FactRecord:
    fact_id: str
    memory_id: str
    subject: str
    predicate: str
    object_value: Any
    valid_from: str
    valid_to: str | None = None
    confidence: float = 1.0
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("fact_id", "memory_id", "subject", "predicate"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        object.__setattr__(self, "valid_from", normalize_timestamp(self.valid_from, field_name="valid_from"))
        object.__setattr__(self, "valid_to", normalize_timestamp(self.valid_to, field_name="valid_to", allow_none=True))
        if not 0 <= float(self.confidence) <= 1:
            raise ValueError("confidence must be between 0 and 1")
        try:
            json.dumps(self.object_value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("object_value must be standard JSON without non-finite numbers") from None
        object.__setattr__(self, "confidence", float(self.confidence))
        object.__setattr__(self, "provenance", dict(self.provenance))


@dataclass(frozen=True)
class RelationshipEvidence:
    evidence_id: str
    signal_id: str
    scope_id: str
    observer_role_id: str
    subject_entity_id: str
    valence: float
    importance: float
    occurred_at: str
    source_event_ids: tuple[str, ...] = ()
    source_memory_ids: tuple[str, ...] = ()
    appraisal: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("evidence_id", "signal_id", "scope_id", "observer_role_id", "subject_entity_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        if not -1 <= float(self.valence) <= 1 or not 0 <= float(self.importance) <= 1:
            raise ValueError("relationship evidence values are out of range")
        object.__setattr__(self, "valence", float(self.valence))
        object.__setattr__(self, "importance", float(self.importance))
        object.__setattr__(self, "occurred_at", normalize_timestamp(self.occurred_at, field_name="occurred_at"))
        object.__setattr__(self, "source_event_ids", tuple(dict.fromkeys(self.source_event_ids)))
        object.__setattr__(self, "source_memory_ids", tuple(dict.fromkeys(self.source_memory_ids)))
        object.__setattr__(self, "appraisal", dict(self.appraisal))


@dataclass(frozen=True)
class BeliefState:
    observer_role_id: str
    subject_entity_id: str
    current: Mapping[str, Any]
    previous: Mapping[str, Any] | None = None
    history_summary: str = ""
    updated_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name in ("observer_role_id", "subject_entity_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        for name in ("current", "previous"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, Mapping):
                raise ValueError(f"{name} must be an object")
            if isinstance(value, Mapping):
                try:
                    json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"{name} must be standard JSON without non-finite numbers"
                    ) from None
                encoded = str(dict(value))
                if len(encoded) > 4_000 or any("history" in str(key).lower() for key in value):
                    raise ValueError("belief state must remain bounded")
                object.__setattr__(self, name, dict(value))
        if len(self.history_summary) > 2_000:
            raise ValueError("history_summary is too long")
        object.__setattr__(self, "updated_at", normalize_timestamp(self.updated_at, field_name="updated_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "observer_role_id": self.observer_role_id,
            "subject_entity_id": self.subject_entity_id,
            "current": dict(self.current),
            "previous": dict(self.previous) if self.previous is not None else None,
            "history_summary": self.history_summary,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class RelationshipState:
    observer_role_id: str
    subject_entity_id: str
    trust: float = 0.0
    affection: float = 0.0
    attachment: float = 0.0
    romantic_attraction: float = 0.0
    tension: float = 0.0
    evidence_count: int = 0
    updated_at: str = field(default_factory=utc_now)
    parameter_version: str = "stella.relationship/0.1"

    def __post_init__(self) -> None:
        for name in ("observer_role_id", "subject_entity_id"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        for name in ("trust", "affection", "attachment", "romantic_attraction", "tension"):
            value = float(getattr(self, name))
            if not -1 <= value <= 1:
                raise ValueError(f"{name} must be between -1 and 1")
            object.__setattr__(self, name, value)
        if type(self.evidence_count) is not int or self.evidence_count < 0:
            raise ValueError("evidence_count must be non-negative")
        object.__setattr__(self, "updated_at", normalize_timestamp(self.updated_at, field_name="updated_at"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "observer_role_id": self.observer_role_id,
            "subject_entity_id": self.subject_entity_id,
            "trust": self.trust,
            "affection": self.affection,
            "attachment": self.attachment,
            "romantic_attraction": self.romantic_attraction,
            "tension": self.tension,
            "evidence_count": self.evidence_count,
            "updated_at": self.updated_at,
            "parameter_version": self.parameter_version,
        }

