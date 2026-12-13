from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence
from uuid import uuid4

from .models import BeliefState, FactRecord, Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, RelationshipEvidence, RelationshipState, ScopeKind, utc_now
from .narrative import ConsolidationNarrativeGenerator
from .store import MemoryStore
from ..person import merge_origins


@dataclass(frozen=True)
class RelationshipSignal:
    observer_role_id: str
    subject_entity_id: str
    valence: float
    importance: float = 0.5
    source_event_id: str = ""
    source_memory_ids: tuple[str, ...] = ()
    dimension_hints: Mapping[str, float] = field(default_factory=dict)
    signal_id: str = ""

    def __post_init__(self) -> None:
        if not self.observer_role_id or not self.subject_entity_id:
            raise ValueError("relationship signal must identify observer and subject")
        if not -1 <= float(self.valence) <= 1 or not 0 <= float(self.importance) <= 1:
            raise ValueError("relationship signal values are out of range")
        object.__setattr__(self, "source_memory_ids", tuple(dict.fromkeys(self.source_memory_ids)))
        hints = dict(self.dimension_hints or {})
        if any(name not in {"trust", "affection", "attachment", "romantic_attraction", "tension"} for name in hints):
            raise ValueError("relationship signal contains an unknown dimension")
        if any(not -1 <= float(value) <= 1 for value in hints.values()):
            raise ValueError("relationship dimension hint is out of range")
        object.__setattr__(self, "dimension_hints", hints)
        object.__setattr__(self, "signal_id", self.signal_id or f"signal_{uuid4().hex}")


class MemoryPipeline:
    """Owns formal memory writes and deterministic lifecycle transitions."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    def ingest_event(
        self,
        content: str,
        *,
        scope_id: str,
        entity_ids: Sequence[str] = (),
        source: str = "conversation",
        layer: MemoryLayer = MemoryLayer.EVENT,
        tier: MemoryTier = MemoryTier.HOT,
        importance: float = 0.5,
        confidence: float = 1.0,
        provenance: Mapping[str, Any] | None = None,
        memory_id: str | None = None,
        deduplicate: bool = False,
        event_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: str | None = None,
        scope_kind: ScopeKind = ScopeKind.USER_GLOBAL,
        role_id: str | None = None,
        audience: Sequence[str] = (),
        origin_memory_id: str | None = None,
        expires_at: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        replay_changed_content: bool = False,
    ) -> MemoryRecord:
        """Write one event memory; an ``idempotency_key`` makes a repeat return the first record.

        A repeat with different content raises, unless ``replay_changed_content``: a channel
        message replayed after a failure or restart is still the same message even when its
        media label changed (desktop K32), so its first source event stands and is audited.
        """
        role_id = (role_id or self.store.default_role_id).strip()
        if not role_id:
            raise ValueError("role_id must be non-empty")
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if idempotency_key:
            existing = self.store.existing_event(idempotency_key, role_id=role_id, scope_id=scope_id)
            if existing:
                if existing[2] != content_hash:
                    if not replay_changed_content:
                        raise ValueError("idempotency key was reused with different content")
                    self.store.audit("source_event_replayed", existing[1], {"scope_id": scope_id, "source": source})
                replay = self.store.get(existing[1])
                if replay is None:
                    raise RuntimeError("event points to missing memory")
                return replay
        if deduplicate:
            existing = self.store.find_duplicate(
                scope_id=scope_id,
                layer=layer,
                content=content.strip(),
                entity_ids=entity_ids,
                role_id=role_id,
            )
            if existing is not None:
                self.store.audit("memory_duplicate", existing.memory_id, {"scope_id": scope_id, "layer": layer.value})
                return existing
        now = utc_now()
        record = MemoryRecord(
            memory_id=memory_id or f"mem_{uuid4().hex}",
            scope_id=scope_id,
            content=content,
            layer=layer,
            tier=tier,
            source=source,
            entity_ids=tuple(entity_ids),
            created_at=now,
            updated_at=now,
            valid_at=now,
            importance=importance,
            confidence=confidence,
            provenance=dict(provenance or {}),
            metadata=dict(metadata or {}),
            scope_kind=scope_kind,
            role_id=role_id,
            audience=tuple(audience),
            origin_memory_id=origin_memory_id,
            expires_at=expires_at,
        )
        if idempotency_key:
            committed_id = self.store.put_event(
                record,
                event_id=event_id or f"event_{uuid4().hex}",
                idempotency_key=idempotency_key,
                scope_id=scope_id,
                content_hash=content_hash,
                occurred_at=occurred_at or now,
                payload={"content": content, "source": source, "entity_ids": list(entity_ids)},
            )
            committed = self.store.get(committed_id)
            if committed is None:
                raise RuntimeError("event points to missing memory")
            return committed
        self.store.put(record)
        return record

    def remember_fact(
        self,
        content: str,
        *,
        scope_id: str,
        entity_ids: Sequence[str],
        importance: float = 0.75,
        confidence: float = 0.9,
        provenance: Mapping[str, Any] | None = None,
        subject: str | None = None,
        predicate: str | None = None,
        object_value: Any = None,
        valid_from: str | None = None,
        role_id: str | None = None,
        scope_kind: ScopeKind = ScopeKind.USER_GLOBAL,
        expires_at: str | None = None,
        idempotency_key: str | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> MemoryRecord:
        role_id = (role_id or self.store.default_role_id).strip()
        if not role_id:
            raise ValueError("role_id must be non-empty")
        if not subject or not predicate:
            return self.ingest_event(
                content,
                scope_id=scope_id,
                entity_ids=entity_ids,
                source="fact_extraction",
                layer=MemoryLayer.SEMANTIC,
                tier=MemoryTier.WARM,
                importance=importance,
                confidence=confidence,
                provenance=provenance,
                deduplicate=True,
                role_id=role_id,
                scope_kind=scope_kind,
                expires_at=expires_at,
                idempotency_key=idempotency_key,
                event_id=event_id,
                metadata=metadata,
            )

        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if idempotency_key:
            existing = self.store.existing_event(idempotency_key, role_id=role_id, scope_id=scope_id)
            if existing:
                if existing[2] != content_hash:
                    raise ValueError("idempotency key was reused with different content")
                replay = self.store.get(existing[1])
                if replay is None:
                    raise RuntimeError("event points to missing memory")
                fact = FactRecord(
                    fact_id=f"fact_{replay.memory_id}",
                    memory_id=replay.memory_id,
                    subject=subject,
                    predicate=predicate,
                    object_value=object_value if object_value is not None else content,
                    valid_from=valid_from or replay.valid_at or replay.created_at,
                    confidence=confidence,
                    provenance={"memory_id": replay.memory_id, **dict(provenance or {})},
                )
                existing_facts = self.store.list_facts(memory_id=replay.memory_id, include_invalidated=True)
                if existing_facts and not any(
                    existing.subject == fact.subject
                    and existing.predicate == fact.predicate
                    and existing.object_value == fact.object_value
                    and existing.valid_from == fact.valid_from
                    for existing in existing_facts
                ):
                    raise ValueError("idempotency key was reused with different fact identity")
                self.store.save_fact(fact)
                return replay
        # Desktop K55: the same thing already known about this person (another wording, the
        # other write path) → add this source to that fact instead of a second row.
        merged = self.store.merge_same_object_fact(
            scope_id=scope_id, role_id=role_id, entity_ids=entity_ids,
            object_value=object_value if object_value is not None else content, predicate=predicate,
            provenance=provenance, confidence=confidence,
        )
        if merged is not None:
            existing_record = self.store.get(merged)
            if existing_record is not None:
                return existing_record
        duplicate = self.store.find_duplicate(
            scope_id=scope_id,
            layer=MemoryLayer.SEMANTIC,
            content=content.strip(),
            entity_ids=entity_ids,
            role_id=role_id,
        )
        if duplicate is not None:
            self.store.save_fact(FactRecord(
                fact_id=f"fact_{duplicate.memory_id}",
                memory_id=duplicate.memory_id,
                subject=subject,
                predicate=predicate,
                object_value=object_value if object_value is not None else content,
                valid_from=valid_from or duplicate.valid_at or duplicate.created_at,
                confidence=confidence,
                provenance={"memory_id": duplicate.memory_id, **dict(provenance or {})},
            ))
            return duplicate

        now = utc_now()
        record = MemoryRecord(
            memory_id=f"mem_{uuid4().hex}",
            scope_id=scope_id,
            content=content,
            layer=MemoryLayer.SEMANTIC,
            tier=MemoryTier.WARM,
            source="fact_extraction",
            entity_ids=tuple(entity_ids),
            created_at=now,
            updated_at=now,
            valid_at=now,
            importance=importance,
            confidence=confidence,
            provenance=dict(provenance or {}),
            metadata=dict(metadata or {}),
            scope_kind=scope_kind,
            role_id=role_id,
            expires_at=expires_at,
        )
        fact = FactRecord(
            fact_id=f"fact_{record.memory_id}",
            memory_id=record.memory_id,
            subject=subject,
            predicate=predicate,
            object_value=object_value if object_value is not None else content,
            valid_from=valid_from or record.valid_at or record.created_at,
            confidence=confidence,
            provenance={"memory_id": record.memory_id, **dict(provenance or {})},
        )
        if idempotency_key:
            memory_id = self.store.save_event_with_fact(
                record,
                fact,
                event_id=event_id or f"event_{uuid4().hex}",
                idempotency_key=idempotency_key,
                content_hash=content_hash,
                occurred_at=now,
                payload={"content": content, "source": "fact_extraction", "entity_ids": list(entity_ids)},
            )
        else:
            memory_id = self.store.save_memory_with_fact(record, fact)
        committed = self.store.get(memory_id)
        if committed is None:
            raise RuntimeError("fact_commit_missing_memory")
        return committed

    def remember_preference(
        self,
        content: str,
        *,
        scope_id: str,
        entity_ids: Sequence[str],
        provenance: Mapping[str, Any] | None = None,
        role_id: str | None = None,
        scope_kind: ScopeKind = ScopeKind.USER_GLOBAL,
        expires_at: str | None = None,
        idempotency_key: str | None = None,
        event_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> MemoryRecord:
        return self.ingest_event(
            content,
            scope_id=scope_id,
            entity_ids=entity_ids,
            source="preference_extraction",
            layer=MemoryLayer.PROCEDURAL,
            tier=MemoryTier.WARM,
            importance=0.8,
            confidence=0.9,
            provenance=provenance,
            deduplicate=True,
            role_id=role_id,
            scope_kind=scope_kind,
            expires_at=expires_at,
            idempotency_key=idempotency_key,
            event_id=event_id,
            metadata=metadata,
        )

    def supersede(self, memory_id: str, *, replacement_content: str, scope_id: str, entity_ids: Sequence[str], provenance: Mapping[str, Any] | None = None) -> MemoryRecord:
        old = self.store.get(memory_id)
        if old is None:
            raise KeyError(memory_id)
        self.store.invalidate(memory_id, reason="superseded")
        replacement = self.remember_fact(replacement_content, scope_id=scope_id, entity_ids=entity_ids, provenance={**dict(provenance or {}), "supersedes": memory_id})
        self.store.audit("memory_supersede", replacement.memory_id, {"supersedes": memory_id})
        return replacement

    def consolidate(self, memory_id: str, *, layer: MemoryLayer | None = None, tier: MemoryTier = MemoryTier.COLD) -> MemoryRecord:
        record = self.store.get(memory_id)
        if record is None:
            raise KeyError(memory_id)
        updated = replace(record, layer=layer or record.layer, tier=tier, lifecycle=Lifecycle.CONSOLIDATED, updated_at=utc_now())
        self.store.put(updated)
        self.store.audit("memory_consolidate", memory_id, {"layer": updated.layer.value, "tier": updated.tier.value})
        return updated

    def consolidate_event(
        self,
        memory_id: str,
        *,
        job_id: str,
        summary_max_chars: int = 600,
        eligible_before: str | None = None,
        max_sources: int = 20,
        window_seconds: int = 86_400,
        narrative_generator: ConsolidationNarrativeGenerator | None = None,
    ) -> MemoryRecord:
        """Create a deterministic, provenance-linked episode from related events."""
        if type(summary_max_chars) is not int or not 80 <= summary_max_chars <= 4_000:
            raise ValueError("summary_max_chars must be between 80 and 4000")
        if type(max_sources) is not int or not 1 <= max_sources <= 1_000:
            raise ValueError("max_sources must be between 1 and 1000")
        if type(window_seconds) is not int or not 60 <= window_seconds <= 2_592_000:
            raise ValueError("window_seconds must be between 60 seconds and 30 days")
        existing = self.store.find_consolidation_for_source(memory_id)
        if existing is not None:
            return existing
        source = self.store.get(memory_id)
        if source is None:
            raise KeyError(memory_id)
        if source.layer is not MemoryLayer.EVENT:
            raise ValueError("only event memories can be automatically consolidated")
        if (source.lifecycle is not Lifecycle.ACTIVE or source.tier is not MemoryTier.HOT
                or source.metadata.get("consolidation_excluded")):
            raise ValueError("source event is not eligible for consolidation")
        source_time = _parse_utc(source.created_at)
        lower = _format_utc(source_time.timestamp() - window_seconds)
        upper = _normalize_timestamp(eligible_before or utc_now())
        if _parse_utc(upper) < source_time:
            upper = source.created_at
        candidates = self.store.list_consolidation_candidates(
            scope_id=source.scope_id,
            role_id=source.role_id or self.store.default_role_id,
            entity_ids=source.entity_ids,
            created_after=lower,
            created_before=upper,
            limit=max_sources,
        )
        candidates = [record for record in candidates if record.entity_ids == source.entity_ids]
        by_id = {record.memory_id: record for record in candidates}
        by_id[source.memory_id] = source
        sources = sorted(by_id.values(), key=lambda item: (item.created_at, item.memory_id))[:max_sources]
        if source.memory_id not in {item.memory_id for item in sources}:
            sources[-1] = source
            sources.sort(key=lambda item: (item.created_at, item.memory_id))
        summary_content, unique_count, duplicate_count = _aggregate_event_text(sources, summary_max_chars)
        source_ids = tuple(item.memory_id for item in sources)
        source_fingerprint = hashlib.sha256("\0".join(source_ids).encode("utf-8")).hexdigest()
        mean_importance = sum(item.importance for item in sources) / len(sources)
        importance = min(1.0, mean_importance + 0.035 * max(0, unique_count - 1) + 0.025 * duplicate_count)
        confidence = sum(item.confidence for item in sources) / len(sources)
        narrative_result = narrative_generator.generate(summary_content) if narrative_generator is not None else None
        now = utc_now()
        consolidation_metadata: dict[str, Any] = {
            "job_id": job_id,
            "summary_kind": "deterministic_multi_event",
            "source_memory_ids": list(source_ids),
            "source_count": len(source_ids),
            "unique_statement_count": unique_count,
            "duplicate_statement_count": duplicate_count,
            "importance_method": "mean_importance_plus_recurrence",
        }
        if narrative_result is not None:
            consolidation_metadata.update({
                "narrative": narrative_result.narrative,
                "narrative_kind": narrative_result.kind,
                "narrative_status": narrative_result.status,
                "narrative_timeout_seconds": narrative_result.timeout_seconds,
            })
            if narrative_result.reason:
                consolidation_metadata["narrative_reason"] = narrative_result.reason
        summary = replace(
            source,
            memory_id=f"episodic_{source_fingerprint[:32]}",
            content=summary_content,
            layer=MemoryLayer.EPISODIC,
            tier=MemoryTier.WARM,
            source="stella.consolidation",
            importance=importance,
            confidence=confidence,
            updated_at=now,
            lifecycle=Lifecycle.CONSOLIDATED,
            metadata={
                **source.metadata,
                "consolidation": consolidation_metadata,
                # Desktop D24: a summary was said wherever any of its sources was.
                **({"origins": merged} if (merged := merge_origins(*(item.metadata.get("origins") for item in sources))) else {}),
            },
            provenance={**source.provenance, "source_memory_ids": list(source_ids), "consolidation_job_id": job_id, "aggregation_fingerprint": source_fingerprint},
            access_count=0,
            origin_memory_id=source_ids[0],
        )
        updated_sources = tuple(
            replace(
                item,
                lifecycle=Lifecycle.CONSOLIDATED,
                updated_at=now,
                metadata={**item.metadata, "consolidated": True, "consolidation_job_id": job_id, "episodic_memory_id": summary.memory_id},
            )
            for item in sources
        )
        committed_summary_id = self.store.save_consolidation_cluster(
            updated_sources,
            summary,
            job_id=job_id,
            expected_sources=sources,
        )
        committed = self.store.get(committed_summary_id)
        if committed is None:
            raise RuntimeError("consolidation_commit_missing_summary")
        return committed

    def consolidate_due(self, *, scope_id: str | None = None, max_items: int = 100) -> tuple[MemoryRecord, ...]:
        candidates = [record for record in self.store.list(scope_id=scope_id) if record.layer is MemoryLayer.EVENT and record.lifecycle is Lifecycle.ACTIVE and record.tier is MemoryTier.HOT
                      and not record.metadata.get("consolidation_excluded")][:max_items]
        summaries: dict[str, MemoryRecord] = {}
        for record in candidates:
            summary = self.consolidate_event(record.memory_id, job_id=f"manual:{record.memory_id}", max_sources=max_items)
            summaries[summary.memory_id] = summary
        return tuple(summaries.values())

    def update_belief(self, *, scope_id: str, observer_role_id: str, subject_entity_id: str, stance: str, confidence: float, evidence_ids: Sequence[str], provenance: Mapping[str, Any] | None = None, projection_id: str | None = None) -> BeliefState:
        if not isinstance(stance, str) or not 1 <= len(stance.strip()) <= 1_000:
            raise ValueError("stance must contain 1-1000 characters")
        evidence = tuple(dict.fromkeys(item.strip() for item in evidence_ids if isinstance(item, str) and item.strip()))
        if not evidence or len(evidence) > 16:
            raise ValueError("evidence_ids must contain 1-16 ids")
        numeric_confidence = float(confidence)
        if not math.isfinite(numeric_confidence):
            raise ValueError("confidence must be finite")
        current = {
            "stance": stance.strip(),
            "confidence": max(0.0, min(1.0, numeric_confidence)),
            "evidence_ids": list(evidence),
            "formed_at": utc_now(),
            "provenance": dict(provenance or {}),
        }
        previous = self.store.get_belief(scope_id=scope_id, observer_role_id=observer_role_id, subject_entity_id=subject_entity_id)
        summary = ""
        if previous:
            # K45: the earlier stance itself, as the person wrote it; no English label in user-facing text.
            summary = str(previous.current.get("stance", "") or "").strip()[:2_000]
        state = BeliefState(observer_role_id, subject_entity_id, current, previous.current if previous else None, summary)
        saved = self.store.save_belief(state, scope_id=scope_id, projection_id=projection_id)
        if not saved:
            existing = self.store.get_belief(scope_id=scope_id, observer_role_id=observer_role_id, subject_entity_id=subject_entity_id)
            if existing is not None:
                return existing
        return state

    def apply_relationship(self, signal: RelationshipSignal, *, scope_id: str) -> RelationshipState:
        evidence = RelationshipEvidence(evidence_id=f"evidence_{signal.signal_id}", signal_id=signal.signal_id, scope_id=scope_id, observer_role_id=signal.observer_role_id, subject_entity_id=signal.subject_entity_id, valence=signal.valence, importance=signal.importance, occurred_at=utc_now(), source_event_ids=(signal.source_event_id,) if signal.source_event_id else (), source_memory_ids=signal.source_memory_ids, appraisal={"dimension_hints": dict(signal.dimension_hints)})
        if not self.store.save_relationship_evidence(evidence):
            previous = self.store.get_relationship(scope_id=scope_id, observer_role_id=signal.observer_role_id, subject_entity_id=signal.subject_entity_id)
            return previous or RelationshipState(signal.observer_role_id, signal.subject_entity_id)
        previous = self.store.get_relationship(scope_id=scope_id, observer_role_id=signal.observer_role_id, subject_entity_id=signal.subject_entity_id)
        previous = previous or RelationshipState(signal.observer_role_id, signal.subject_entity_id)
        step = float(signal.valence) * float(signal.importance) * 0.12
        hints = signal.dimension_hints
        updated = RelationshipState(
            signal.observer_role_id,
            signal.subject_entity_id,
            trust=_clamp(previous.trust + hints.get("trust", step)),
            affection=_clamp(previous.affection + hints.get("affection", step)),
            attachment=_clamp(previous.attachment + hints.get("attachment", step * 0.6)),
            romantic_attraction=_clamp(previous.romantic_attraction + hints.get("romantic_attraction", step * 0.25)),
            tension=_clamp(previous.tension + hints.get("tension", -step * 0.5)),
            evidence_count=previous.evidence_count + 1,
            updated_at=utc_now(),
        )
        self.store.save_relationship(updated, scope_id=scope_id)
        return updated

    def decay_relationship(self, *, scope_id: str, observer_role_id: str, subject_entity_id: str, now: str | None = None, tau_days: float = 30.0) -> RelationshipState | None:
        previous = self.store.get_relationship(scope_id=scope_id, observer_role_id=observer_role_id, subject_entity_id=subject_entity_id)
        if previous is None:
            return None
        from datetime import datetime
        timestamp = now or utc_now()
        previous_time = datetime.fromisoformat(previous.updated_at.replace("Z", "+00:00"))
        requested_time = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if requested_time < previous_time:
            timestamp = previous.updated_at
        elapsed = max(0.0, (datetime.fromisoformat(timestamp.replace("Z", "+00:00")) - datetime.fromisoformat(previous.updated_at.replace("Z", "+00:00"))).total_seconds() / 86_400)
        if elapsed < 1 / 24:
            return previous
        import math
        factor = math.exp(-elapsed / max(.1, tau_days))
        updated = replace(previous, trust=previous.trust * factor, affection=previous.affection * factor, attachment=previous.attachment * factor, romantic_attraction=previous.romantic_attraction * factor, tension=previous.tension * factor, updated_at=timestamp)
        if all(abs(getattr(updated, name) - getattr(previous, name)) < 0.005 for name in ("trust", "affection", "attachment", "romantic_attraction", "tension")):
            return previous
        self.store.save_relationship(updated, scope_id=scope_id)
        return updated

    def forget(self, memory_id: str, *, reason: str, actor: str = "user") -> bool:
        return self.store.tombstone(memory_id, reason=reason, actor=actor)


def _clamp(value: float) -> float:
    return max(-1.0, min(1.0, value))


def _bounded_summary(content: str, max_chars: int) -> str:
    normalized = " ".join(content.split())
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 3].rstrip() + "..."


def _parse_utc(value: str):
    from datetime import datetime, timezone
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _format_utc(timestamp: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_timestamp(value: str) -> str:
    return _parse_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _aggregate_event_text(sources: Sequence[MemoryRecord], max_chars: int) -> tuple[str, int, int]:
    """Deduplicate repeated statements and preserve chronological evidence text."""
    statements: list[str] = []
    seen: set[str] = set()
    duplicate_count = 0
    for source in sources:
        statement = " ".join(source.content.split()).strip()
        key = re.sub(r"[\s。！？!?，,、；;：:]+", "", statement).casefold()
        if not key or key in seen:
            duplicate_count += 1
            continue
        seen.add(key)
        statements.append(statement)
    if not statements:
        raise ValueError("consolidation cluster has no usable event text")
    result = "；".join(statements)
    if len(result) <= max_chars:
        return result, len(statements), duplicate_count
    selected: list[str] = []
    used = 0
    for statement in statements:
        extra = len(statement) + (1 if selected else 0)
        if used + extra > max_chars:
            remaining = max_chars - used - (1 if selected else 0)
            if remaining > 8:
                selected.append(statement[:remaining - 1].rstrip() + "…")
            break
        selected.append(statement)
        used += extra
    return "；".join(selected), len(statements), duplicate_count

