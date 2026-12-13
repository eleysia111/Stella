"""Explainable, entity-isolated contact profile projections."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from ..proactive.tiers import RelationshipTier, closeness, resolve_tier


@dataclass(frozen=True)
class ContactProfile:
    entity_id: str
    display_name: str
    relationship_tier: str
    relationship_state: dict[str, Any] | None
    affect_state: dict[str, Any]
    confirmed_facts: tuple[dict[str, Any], ...] = ()
    preferences: tuple[dict[str, Any], ...] = ()
    inferred_beliefs: tuple[dict[str, Any], ...] = ()
    interaction_summary: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    updated_at: str | None = None
    provenance: tuple[dict[str, Any], ...] = ()
    derived_relationship_tier: str = ""
    relationship_min_tier: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "display_name": self.display_name,
            "relationship_tier": self.relationship_tier,
            "derived_relationship_tier": self.derived_relationship_tier,
            "relationship_min_tier": self.relationship_min_tier,
            "relationship_state": self.relationship_state,
            "affect_state": self.affect_state,
            "confirmed_facts": list(self.confirmed_facts),
            "preferences": list(self.preferences),
            "inferred_beliefs": list(self.inferred_beliefs),
            "interaction_summary": dict(self.interaction_summary),
            "confidence": self.confidence,
            "updated_at": self.updated_at,
            "provenance": list(self.provenance),
        }

    def to_frontend_json(self) -> dict[str, Any]:
        return self.to_dict()


class ContactProfileService:
    def __init__(self, store, *, role_id: str = "stella", minimum_tiers: dict[tuple[str, str], RelationshipTier] | None = None) -> None:
        self.store = store
        self.role_id = role_id
        self.minimum_tiers = dict(minimum_tiers or {})

    def get_contact_profile(self, *, scope_id: str, entity_id: str, display_name: str | None = None,
                            role_id: str | None = None) -> ContactProfile:
        effective_role_id = role_id or self.role_id
        records = self.store.list(scope_id=scope_id, entity_ids=(entity_id,), role_id=effective_role_id, include_expired=False)
        relationship = self.store.get_relationship(scope_id=scope_id, observer_role_id=effective_role_id, subject_entity_id=entity_id)
        belief = self.store.get_belief(scope_id=scope_id, observer_role_id=effective_role_id, subject_entity_id=entity_id)
        affect_raw = self.store.get_emotion(scope_id=scope_id, role_id=effective_role_id, subject_entity_id=entity_id) or {}
        derived_tier = resolve_tier(relationship).value
        minimum = self.minimum_tiers.get((scope_id, entity_id))
        tier = resolve_tier(relationship, override_min_tier=minimum).value
        facts: list[dict[str, Any]] = []
        preferences: list[dict[str, Any]] = []
        provenance: list[dict[str, Any]] = []
        if minimum is not None:
            provenance.append({"kind": "operator_minimum_tier", "tier": minimum.value, "source": "deployment_configuration"})
        for record in records:
            for fact in self.store.list_facts(memory_id=record.memory_id):
                facts.append({"fact_id": fact.fact_id, "subject": fact.subject, "predicate": fact.predicate, "object": fact.object_value, "confidence": fact.confidence, "memory_id": fact.memory_id})
                provenance.append({"kind": "fact", "memory_id": fact.memory_id, "fact_id": fact.fact_id})
            if record.layer.value in {"semantic", "procedural", "core_profile"}:
                preferences.append({"memory_id": record.memory_id, "content": record.content, "confidence": record.confidence, "source": record.source})
                provenance.append({"kind": "memory", "memory_id": record.memory_id, "layer": record.layer.value})
        beliefs = ()
        if belief is not None:
            current = dict(belief.current)
            beliefs = ({"stance": current.get("stance", ""), "confidence": current.get("confidence", 0.0), "evidence_ids": list(current.get("evidence_ids", ())), "updated_at": belief.updated_at},)
        updated = max((record.updated_at for record in records), default=None)
        if relationship is not None:
            updated = max(updated or relationship.updated_at, relationship.updated_at)
        confidence_values = [record.confidence for record in records] + ([closeness(relationship)] if relationship else [])
        return ContactProfile(entity_id, display_name or entity_id, tier, relationship.to_dict() if relationship else None, affect_raw, tuple(facts), tuple(preferences), beliefs, {"memory_count": len(records), "relationship_evidence_count": relationship.evidence_count if relationship else 0}, sum(confidence_values) / len(confidence_values) if confidence_values else 0.0, updated, tuple(provenance), derived_tier, minimum.value if minimum else None)

    def list_contact_profiles(self, *, scope_id: str, entity_ids: Iterable[str] = (), display_names: dict[str, str] | None = None,
                              role_id: str | None = None) -> tuple[ContactProfile, ...]:
        effective_role_id = role_id or self.role_id
        wanted = {item for item in entity_ids if item}
        if not wanted:
            wanted = {entity for record in self.store.list(scope_id=scope_id, role_id=effective_role_id) for entity in record.entity_ids}
            wanted.update(row["subject_entity_id"] for row in self.store.list_relationship_rows(scope_id=scope_id, observer_role_id=effective_role_id))
        return tuple(self.get_contact_profile(scope_id=scope_id, entity_id=entity,
                                              display_name=(display_names or {}).get(entity),
                                              role_id=effective_role_id) for entity in sorted(wanted))


__all__ = ["ContactProfile", "ContactProfileService"]
