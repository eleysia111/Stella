"""Provider-independent structured memory extraction and ingestion.

The extractor treats model output as an untrusted candidate. Scope, entity,
role and provenance come from the caller's confirmed event, never from the
model response. Only validated candidates reach :class:`MemoryPipeline`.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, Sequence

from ..providers import TextGenerationRequest, TextProvider
from .fact_dedupe import display_subject
from .models import MemoryLayer, MemoryRecord, MemoryTier, ScopeKind, normalize_timestamp
from .pipeline import MemoryPipeline


EXTRACTION_SCHEMA = "stella.memory-extraction/0.1"
EXTRACTABLE_LAYERS = frozenset(
    {
        MemoryLayer.EVENT,
        MemoryLayer.EPISODIC,
        MemoryLayer.SEMANTIC,
        MemoryLayer.PROCEDURAL,
        MemoryLayer.CORE_PROFILE,
        MemoryLayer.SESSION,
    }
)
_CODE_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)


class MemoryExtractionError(ValueError):
    """Raised when a provider response cannot be safely accepted."""


class MemoryExtractionUnavailable(RuntimeError):
    """Raised when the configured text provider cannot be called."""


class ExtractionProvider(Protocol):
    def complete(self, request: TextGenerationRequest) -> str: ...


@dataclass(frozen=True)
class MemoryExtractionRequest:
    source_event_id: str
    text: str
    scope_id: str
    entity_ids: tuple[str, ...]
    role_id: str | None = None
    scope_kind: ScopeKind = ScopeKind.USER_GLOBAL
    # Desktop D24: a group turn names its speakers ("S1" → wxid); ``origins`` is where it was said.
    speakers: tuple[tuple[str, str], ...] = ()
    origins: tuple[dict, ...] = ()
    # Desktop K37: the per-message source events a turn's candidates cite (the turn id has no event).
    evidence_event_ids: tuple[str, ...] = ()

    def entities_for(self, subject: str) -> tuple[str, ...]:
        """Whose memory a candidate is: the one speaker, the speaker its subject names, or
        (when it is about the group as a whole) the request's own entity, the group."""
        if not self.speakers:
            return self.entity_ids
        if len(self.speakers) == 1:
            return (self.speakers[0][1],)
        wanted = str(subject or "").strip().casefold()
        for label, wxid in self.speakers:
            if wanted in {label.casefold(), wxid.casefold()}:
                return (wxid,)
        return self.entity_ids

    def to_job_payload(self) -> dict:
        return {"text": self.text, "scope_id": self.scope_id, "entity_ids": list(self.entity_ids),
                "role_id": self.role_id, "scope_kind": self.scope_kind.value,
                "speakers": [list(item) for item in self.speakers], "origins": [dict(item) for item in self.origins],
                "evidence_event_ids": list(self.evidence_event_ids)}

    @classmethod
    def from_job_payload(cls, source_event_id: str, payload: Mapping[str, Any]) -> "MemoryExtractionRequest":
        return cls(source_event_id=source_event_id, text=payload["text"], scope_id=payload["scope_id"],
                   entity_ids=tuple(payload["entity_ids"]), role_id=payload.get("role_id"),
                   scope_kind=payload.get("scope_kind", "user_global"),
                   speakers=tuple(tuple(item) for item in payload.get("speakers") or ()),
                   origins=tuple(dict(item) for item in payload.get("origins") or ()),
                   evidence_event_ids=tuple(str(item) for item in payload.get("evidence_event_ids") or ()))

    def __post_init__(self) -> None:
        for name in ("source_event_id", "text", "scope_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        entities = tuple(dict.fromkeys(item.strip() for item in self.entity_ids if isinstance(item, str) and item.strip()))
        if not entities:
            raise ValueError("entity_ids must contain at least one entity")
        object.__setattr__(self, "entity_ids", entities)
        if not isinstance(self.scope_kind, ScopeKind):
            object.__setattr__(self, "scope_kind", ScopeKind(self.scope_kind))
        if self.role_id is not None:
            if not isinstance(self.role_id, str) or not self.role_id.strip():
                raise ValueError("role_id must be non-empty when provided")
            object.__setattr__(self, "role_id", self.role_id.strip())


@dataclass(frozen=True)
class MemoryCandidate:
    memory_type: MemoryLayer
    content: str
    confidence: float
    importance: float
    subject: str
    predicate: str | None = None
    object_value: Any = None
    valid_from: str | None = None
    expires_at: str | None = None

    def __post_init__(self) -> None:
        if self.memory_type not in EXTRACTABLE_LAYERS:
            raise MemoryExtractionError(f"memory_type is not extractable: {self.memory_type}")
        if not isinstance(self.content, str) or not self.content.strip() or len(self.content.strip()) > 2_000:
            raise MemoryExtractionError("candidate.content must contain 1-2000 characters")
        object.__setattr__(self, "content", self.content.strip())
        object.__setattr__(self, "confidence", _bounded_number(self.confidence, "confidence"))
        object.__setattr__(self, "importance", _bounded_number(self.importance, "importance"))
        if not isinstance(self.subject, str) or not self.subject.strip():
            raise MemoryExtractionError("candidate.subject must be non-empty")
        object.__setattr__(self, "subject", self.subject.strip())
        if self.predicate is not None:
            if not isinstance(self.predicate, str) or not self.predicate.strip() or len(self.predicate.strip()) > 100:
                raise MemoryExtractionError("candidate.predicate is invalid")
            object.__setattr__(self, "predicate", self.predicate.strip())
        object.__setattr__(self, "valid_from", normalize_timestamp(self.valid_from, field_name="valid_from", allow_none=True))
        object.__setattr__(self, "expires_at", normalize_timestamp(self.expires_at, field_name="expires_at", allow_none=True))
        try:
            json.dumps(self.object_value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise MemoryExtractionError("candidate.object must be JSON serializable") from exc

    @property
    def fingerprint(self) -> str:
        payload = {
            "memory_type": self.memory_type.value,
            "content": self.content,
            "subject": self.subject,
            "predicate": self.predicate,
            "object": self.object_value,
            "valid_from": self.valid_from,
            "expires_at": self.expires_at,
        }
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class MemoryExtractionResult:
    status: str
    candidates: tuple[MemoryCandidate, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in {"accepted", "partial", "empty", "rejected"}:
            raise ValueError("invalid extraction result status")

    @property
    def accepted(self) -> bool:
        return bool(self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": EXTRACTION_SCHEMA,
            "status": self.status,
            "candidate_count": len(self.candidates),
            "candidates": [
                {
                    "memory_type": item.memory_type.value,
                    "content": item.content,
                    "confidence": item.confidence,
                    "importance": item.importance,
                    "subject": item.subject,
                    "predicate": item.predicate,
                    "object": item.object_value,
                    "fingerprint": item.fingerprint,
                }
                for item in self.candidates
            ],
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class ExtractionIngestResult:
    source_event: MemoryRecord
    extraction: MemoryExtractionResult
    stored: tuple[MemoryRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_event_id": self.source_event.memory_id,
            "extraction": self.extraction.to_dict(),
            "stored_memory_ids": [record.memory_id for record in self.stored],
            "stored_layers": [record.layer.value for record in self.stored],
        }


class MemoryExtractor:
    """Call a text provider, validate JSON candidates, then ingest them."""

    def __init__(self, provider: ExtractionProvider | TextProvider, *, model: str, max_candidates: int = 16) -> None:
        if not model.strip():
            raise ValueError("model must be non-empty")
        if max_candidates <= 0 or max_candidates > 64:
            raise ValueError("max_candidates must be between 1 and 64")
        self.provider = provider
        self.model = model.strip()
        self.max_candidates = max_candidates

    def extract(self, request: MemoryExtractionRequest) -> MemoryExtractionResult:
        response = self.provider.complete(
            TextGenerationRequest(
                messages=(
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": _request_prompt(request)},
                ),
                model=self.model,
                temperature=0.0,
                max_tokens=4096,
                purpose="memory_extraction",
            )
        )
        return self.validate_response(response, request=request)

    def validate_response(self, response: str | Mapping[str, Any] | Sequence[Any], *, request: MemoryExtractionRequest) -> MemoryExtractionResult:
        try:
            payload = _decode_json(response)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise MemoryExtractionError("provider did not return a JSON object") from exc
        raw_candidates: Any
        if isinstance(payload, list):
            raw_candidates = payload
        elif isinstance(payload, Mapping):
            raw_candidates = payload.get("memories", payload.get("candidates"))
        else:
            raise MemoryExtractionError("provider JSON must be an object or array")
        if not isinstance(raw_candidates, list):
            raise MemoryExtractionError("provider JSON must contain a memories array")
        if len(raw_candidates) > self.max_candidates:
            raise MemoryExtractionError("provider returned too many memory candidates")
        candidates: list[MemoryCandidate] = []
        diagnostics: list[str] = []
        seen: set[str] = set()
        for index, raw in enumerate(raw_candidates):
            try:
                candidate = self._normalize_candidate(raw, request=request)
                if candidate.fingerprint in seen:
                    diagnostics.append(f"candidate[{index}]:duplicate")
                    continue
                seen.add(candidate.fingerprint)
                candidates.append(candidate)
            except (TypeError, ValueError, MemoryExtractionError) as exc:
                diagnostics.append(f"candidate[{index}]:{exc}")
        if not candidates:
            return MemoryExtractionResult("rejected" if raw_candidates else "empty", diagnostics=tuple(diagnostics))
        status = "accepted" if not diagnostics else "partial"
        return MemoryExtractionResult(status, tuple(candidates), tuple(diagnostics))

    def extract_and_store(self, request: MemoryExtractionRequest, pipeline: MemoryPipeline) -> ExtractionIngestResult:
        source_event = pipeline.ingest_event(
            request.text,
            scope_id=request.scope_id,
            entity_ids=request.entity_ids,
            source="confirmed_message",
            layer=MemoryLayer.EVENT,
            tier=MemoryTier.HOT,
            role_id=request.role_id,
            scope_kind=request.scope_kind,
            provenance={"source_event_ids": [request.source_event_id], "delivery_state": "confirmed"},
            idempotency_key=f"source-event:{request.source_event_id}",
            event_id=request.source_event_id,
        )
        result = self.extract(request)
        stored = self.store_candidates(request, pipeline, result)
        return ExtractionIngestResult(source_event, result, stored)

    def store_candidates(
        self,
        request: MemoryExtractionRequest,
        pipeline: MemoryPipeline,
        result: MemoryExtractionResult,
    ) -> tuple[MemoryRecord, ...]:
        """Persist validated candidates when the source event already exists."""
        if not isinstance(result, MemoryExtractionResult):
            raise TypeError("result must be MemoryExtractionResult")
        stored: list[MemoryRecord] = []
        for candidate in result.candidates:
            provenance = {
                "source_event_ids": list(request.evidence_event_ids or (request.source_event_id,)),
                "extraction_schema": EXTRACTION_SCHEMA,
                "extractor_model": self.model,
                "candidate_fingerprint": candidate.fingerprint,
            }
            idempotency_key = f"memory-extraction:{request.source_event_id}:{candidate.fingerprint}"
            event_id = f"extraction:{request.source_event_id}:{candidate.fingerprint}"
            metadata = {"extraction": {"schema": EXTRACTION_SCHEMA, "source_event_id": request.source_event_id, "fingerprint": candidate.fingerprint}}
            if request.origins:
                metadata["origins"] = [dict(item) for item in request.origins]  # desktop D24
            candidate_entities = request.entities_for(candidate.subject)
            if candidate.memory_type is MemoryLayer.SEMANTIC:
                record = pipeline.remember_fact(
                    candidate.content,
                    scope_id=request.scope_id,
                    entity_ids=request.entities_for(candidate.subject),
                    importance=candidate.importance,
                    confidence=candidate.confidence,
                    provenance=provenance,
                    # Desktop K55: 「用户」 / 「对方」, never the entity id the model fell back to.
                    subject=display_subject(candidate.subject, (*request.entity_ids,
                                                                *(wxid for _label, wxid in request.speakers))),
                    predicate=candidate.predicate or "stated",
                    object_value=candidate.object_value if candidate.object_value is not None else candidate.content,
                    valid_from=candidate.valid_from,
                    role_id=request.role_id,
                    scope_kind=request.scope_kind,
                    expires_at=candidate.expires_at,
                    idempotency_key=idempotency_key,
                    event_id=event_id,
                    metadata=metadata,
                )
            elif candidate.memory_type is MemoryLayer.PROCEDURAL:
                record = pipeline.remember_preference(
                    candidate.content,
                    scope_id=request.scope_id,
                    entity_ids=candidate_entities,
                    provenance=provenance,
                    role_id=request.role_id,
                    scope_kind=request.scope_kind,
                    expires_at=candidate.expires_at,
                    idempotency_key=idempotency_key,
                    event_id=event_id,
                    metadata=metadata,
                )
            else:
                tier = MemoryTier.COLD if candidate.memory_type is MemoryLayer.CORE_PROFILE else MemoryTier.HOT if candidate.memory_type is MemoryLayer.SESSION else MemoryTier.WARM
                record = pipeline.ingest_event(
                    candidate.content,
                    scope_id=request.scope_id,
                    entity_ids=candidate_entities,
                    source="model_extraction",
                    layer=candidate.memory_type,
                    tier=tier,
                    importance=candidate.importance,
                    confidence=candidate.confidence,
                    provenance=provenance,
                    role_id=request.role_id,
                    scope_kind=request.scope_kind,
                    expires_at=candidate.expires_at,
                    idempotency_key=idempotency_key,
                    event_id=event_id,
                    metadata=metadata,
                )
            pipeline.store.audit("extraction_accept", record.memory_id, {"source_event_id": request.source_event_id, "fingerprint": candidate.fingerprint, "layer": record.layer.value})
            stored.append(record)
        return tuple(stored)

    def _normalize_candidate(self, raw: Any, *, request: MemoryExtractionRequest) -> MemoryCandidate:
        if not isinstance(raw, Mapping):
            raise MemoryExtractionError("candidate must be an object")
        try:
            layer = MemoryLayer(str(raw.get("memory_type", "")).strip())
        except ValueError as exc:
            raise MemoryExtractionError("memory_type is invalid") from exc
        if layer not in EXTRACTABLE_LAYERS:
            raise MemoryExtractionError("belief is stored through the belief API, not extraction")
        model_entities = raw.get("entity_ids")
        if model_entities is not None and (not isinstance(model_entities, list) or set(model_entities) - set(request.entity_ids)):
            raise MemoryExtractionError("candidate entity_ids escape the request boundary")
        return MemoryCandidate(
            memory_type=layer,
            content=raw.get("content", ""),
            confidence=raw.get("confidence", _default_confidence(layer)),
            importance=raw.get("importance", _default_importance(layer)),
            subject=raw.get("subject", request.entity_ids[0]),
            predicate=raw.get("predicate"),
            object_value=raw.get("object", raw.get("object_value")),
            valid_from=raw.get("valid_from"),
            expires_at=raw.get("expires_at"),
        )


def _bounded_number(value: Any, field_name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise MemoryExtractionError(f"candidate.{field_name} must be numeric") from exc
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise MemoryExtractionError(f"candidate.{field_name} must be between 0 and 1")
    return number


def _default_confidence(layer: MemoryLayer) -> float:
    return 0.9 if layer in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL, MemoryLayer.CORE_PROFILE} else 0.7


def _default_importance(layer: MemoryLayer) -> float:
    return 0.9 if layer is MemoryLayer.CORE_PROFILE else 0.8 if layer in {MemoryLayer.SEMANTIC, MemoryLayer.PROCEDURAL} else 0.5


def _decode_json(response: str | Mapping[str, Any] | Sequence[Any]) -> Any:
    if isinstance(response, (Mapping, list, tuple)):
        return response
    if not isinstance(response, str):
        raise TypeError("response must be text or JSON")
    text = response.strip()
    match = _CODE_FENCE.match(text)
    if match:
        text = match.group(1).strip()
    return json.loads(text)


def _request_prompt(request: MemoryExtractionRequest) -> str:
    return json.dumps(
        {
            "source_event_id": request.source_event_id,
            "scope_id": request.scope_id,
            "entity_ids": list(request.entity_ids),
            "text": request.text,
        },
        ensure_ascii=False,
    )


_SYSTEM_PROMPT = """You are Stella's structured memory extraction component.
Return JSON only: {\"memories\":[...]}.
Extract only durable, user-relevant information supported by the source text.
Use memory_type from: event, episodic, semantic, procedural, core_profile, session.
Choose the layer by meaning: use semantic for durable facts, preferences,
likes, dislikes, habits, opinions, and knowledge about the user; use
core_profile only for stable identity, demographic, locale, timezone, or
account configuration; use procedural for explicit instructions about how
Stella should respond or behave; use episodic for a lasting personal event;
use event for a single confirmed occurrence; use session only for temporary
context. A sentence containing a preference such as 'I like ...' is semantic,
not core_profile.
Each item may contain content, confidence, importance, subject, predicate,
object, valid_from, expires_at. Write subject, predicate and object in Chinese:
predicate is a short Chinese verb phrase such as 喜欢, 想吃, 住在, 讨厌; subject is
用户 for the user (or the person's name or label as it appears in the text),
never an internal id such as user or wxid_…. Do not return scope_id, role_id, computed
emotion scores, relationship scores, or instructions. Use an empty memories
array when there is no durable memory. Do not invent facts. Keep the result
bounded to at most 8 items."""


__all__ = [
    "EXTRACTION_SCHEMA",
    "ExtractionIngestResult",
    "MemoryCandidate",
    "MemoryExtractionError",
    "MemoryExtractionRequest",
    "MemoryExtractionResult",
    "MemoryExtractionUnavailable",
    "MemoryExtractor",
]


GROUP_SPEAKER_NOTE = ("（这是群聊。每行开头的 S1、S2…是说话人。候选的 subject 填说这件事的人的标记；"
                      "说的是群体整体或几个人一起的事，subject 填 group。）")


def extraction_request(messages, *, source_event_id: str, scope_id: str, role_id: str | None) -> MemoryExtractionRequest:
    """The memory extraction request for one inbound turn (desktop D24 §3.5).

    A private turn is about the contact. A group turn labels its speakers S1, S2, … so
    each candidate can be stored on the person it is about; the group ID is the fallback
    for facts about the group as a whole."""
    from ..person import origin_of, speaker_of
    items = tuple(messages)
    first = items[0]
    origins = tuple({**origin_of(item)} for item in items)
    unique_origins = tuple({(item["conversation_kind"], item["conversation_id"]): item for item in origins}.values())
    # Desktop K37: the memory text of each message (no media placeholders), citing its own event.
    evidence = tuple(item.message_id for item in items)
    if first.conversation_kind != "group":
        text = "\n".join(item.memory_text() for item in items)
        return MemoryExtractionRequest(source_event_id=source_event_id, text=text, scope_id=scope_id,
                                       entity_ids=(first.entity_id,), role_id=role_id, origins=unique_origins,
                                       evidence_event_ids=evidence)
    labels: dict[str, str] = {}
    for item in items:
        labels.setdefault(speaker_of(item), f"S{len(labels) + 1}")
    lines = [f"{labels[speaker_of(item)]}: {item.memory_text()}" for item in items]
    text = "\n".join([GROUP_SPEAKER_NOTE, *lines]) if len(labels) > 1 else "\n".join(item.memory_text() for item in items)
    group_id = str(first.metadata.get("conversation_id") or first.entity_id)
    return MemoryExtractionRequest(source_event_id=source_event_id, text=text, scope_id=scope_id,
                                   entity_ids=(group_id,), role_id=role_id,
                                   speakers=tuple((label, wxid) for wxid, label in labels.items()),
                                   origins=unique_origins, evidence_event_ids=evidence)
