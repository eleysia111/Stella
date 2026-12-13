"""Schema-gated extraction and projection of Stella's subjective beliefs."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..providers import TextGenerationRequest, TextProvider
from .extraction import _decode_json
from .models import ScopeKind
from .pipeline import MemoryPipeline


BELIEF_SCHEMA = "stella.belief/1"


class BeliefExtractionError(ValueError):
    """Raised when an untrusted model response violates the belief schema."""


@dataclass(frozen=True)
class BeliefExtractionRequest:
    source_event_id: str
    text: str
    scope_id: str
    observer_role_id: str
    subject_entity_id: str
    evidence_ids: tuple[str, ...] = ()
    scope_kind: ScopeKind = ScopeKind.USER_GLOBAL

    def __post_init__(self) -> None:
        for name in ("source_event_id", "text", "scope_id", "observer_role_id", "subject_entity_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
            object.__setattr__(self, name, value.strip())
        evidence = tuple(dict.fromkeys(item.strip() for item in (*self.evidence_ids, self.source_event_id) if isinstance(item, str) and item.strip()))
        object.__setattr__(self, "evidence_ids", evidence)
        if not isinstance(self.scope_kind, ScopeKind):
            object.__setattr__(self, "scope_kind", ScopeKind(self.scope_kind))


@dataclass(frozen=True)
class BeliefCandidate:
    stance: str
    confidence: float
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.stance, str) or not 1 <= len(self.stance.strip()) <= 1_000:
            raise BeliefExtractionError("belief stance must contain 1-1000 characters")
        object.__setattr__(self, "stance", self.stance.strip())
        try:
            confidence = float(self.confidence)
        except (TypeError, ValueError) as exc:
            raise BeliefExtractionError("belief confidence must be numeric") from exc
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise BeliefExtractionError("belief confidence must be between 0 and 1")
        object.__setattr__(self, "confidence", confidence)
        evidence = tuple(dict.fromkeys(item.strip() for item in self.evidence_ids if isinstance(item, str) and item.strip()))
        if not evidence or len(evidence) > 16:
            raise BeliefExtractionError("belief must cite 1-16 evidence ids")
        object.__setattr__(self, "evidence_ids", evidence)

    @property
    def fingerprint(self) -> str:
        payload = {"stance": self.stance, "confidence": self.confidence, "evidence_ids": self.evidence_ids}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class BeliefExtractionResult:
    status: str
    candidates: tuple[BeliefCandidate, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.status not in {"accepted", "partial", "empty", "rejected"}:
            raise ValueError("invalid belief extraction result status")

    @property
    def accepted(self) -> bool:
        return bool(self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": BELIEF_SCHEMA,
            "status": self.status,
            "candidate_count": len(self.candidates),
            "candidates": [
                {"stance": item.stance, "confidence": item.confidence, "evidence_ids": list(item.evidence_ids), "fingerprint": item.fingerprint}
                for item in self.candidates
            ],
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class BeliefExtractionIngestResult:
    extraction: BeliefExtractionResult
    stored_count: int = 0
    diagnostics: tuple[str, ...] = ()


class BeliefExtractor:
    """Extract bounded belief candidates; only Stella-owned request fields set scope and identity."""

    def __init__(self, provider: TextProvider, *, model: str, max_candidates: int = 4) -> None:
        if not model.strip():
            raise ValueError("model must be non-empty")
        if type(max_candidates) is not int or not 1 <= max_candidates <= 16:
            raise ValueError("max_candidates must be between 1 and 16")
        self.provider = provider
        self.model = model.strip()
        self.max_candidates = max_candidates

    def extract(self, request: BeliefExtractionRequest) -> BeliefExtractionResult:
        response = self.provider.complete(
            TextGenerationRequest(
                messages=(
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": _request_prompt(request)},
                ),
                model=self.model,
                temperature=0.0,
                max_tokens=4096,
                purpose="belief_extraction",
            )
        )
        return self.validate_response(response, request=request)

    def validate_response(self, response: str | Mapping[str, Any] | Sequence[Any], *, request: BeliefExtractionRequest) -> BeliefExtractionResult:
        try:
            payload = _decode_json(response)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise BeliefExtractionError("provider did not return a JSON object") from exc
        if isinstance(payload, list):
            raw_candidates = payload
        elif isinstance(payload, Mapping):
            raw_candidates = payload.get("beliefs", payload.get("candidates"))
            for field, expected in (("scope_id", request.scope_id), ("observer_role_id", request.observer_role_id), ("subject_entity_id", request.subject_entity_id)):
                if field in payload and payload[field] != expected:
                    raise BeliefExtractionError(f"provider attempted to change {field}")
        else:
            raise BeliefExtractionError("provider JSON must be an object or array")
        if not isinstance(raw_candidates, list):
            raise BeliefExtractionError("provider JSON must contain a beliefs array")
        if len(raw_candidates) > self.max_candidates:
            raise BeliefExtractionError("provider returned too many belief candidates")
        candidates: list[BeliefCandidate] = []
        diagnostics: list[str] = []
        seen: set[str] = set()
        allowed = set(request.evidence_ids)
        for index, raw in enumerate(raw_candidates):
            try:
                candidate = self._normalize_candidate(raw, allowed=allowed)
                if candidate.fingerprint in seen:
                    diagnostics.append(f"candidate[{index}]:duplicate")
                    continue
                seen.add(candidate.fingerprint)
                candidates.append(candidate)
            except (TypeError, ValueError, BeliefExtractionError) as exc:
                diagnostics.append(f"candidate[{index}]:{exc}")
        if not candidates:
            return BeliefExtractionResult("rejected" if raw_candidates else "empty", diagnostics=tuple(diagnostics))
        return BeliefExtractionResult("accepted" if not diagnostics else "partial", tuple(candidates), tuple(diagnostics))

    def store_candidates(self, request: BeliefExtractionRequest, pipeline: MemoryPipeline, result: BeliefExtractionResult) -> BeliefExtractionIngestResult:
        stored = 0
        diagnostics = list(result.diagnostics)
        for candidate in result.candidates:
            missing = [
                evidence_id
                for evidence_id in candidate.evidence_ids
                if not pipeline.store.evidence_matches(
                    evidence_id,
                    scope_id=request.scope_id,
                    entity_id=request.subject_entity_id,
                    role_id=request.observer_role_id,
                )
            ]
            if missing:
                diagnostics.append(f"candidate:{candidate.fingerprint}:evidence_not_found:{','.join(missing)}")
                continue
            pipeline.update_belief(
                scope_id=request.scope_id,
                observer_role_id=request.observer_role_id,
                subject_entity_id=request.subject_entity_id,
                stance=candidate.stance,
                confidence=candidate.confidence,
                evidence_ids=candidate.evidence_ids,
                provenance={"schema": BELIEF_SCHEMA, "source_event_id": request.source_event_id, "candidate_fingerprint": candidate.fingerprint},
                projection_id=hashlib.sha256(
                    json.dumps(
                        [request.scope_id, request.observer_role_id, request.subject_entity_id, candidate.fingerprint],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest(),
            )
            stored += 1
        status = "accepted" if stored and not diagnostics else "partial" if stored else "rejected" if result.candidates else result.status
        return BeliefExtractionIngestResult(BeliefExtractionResult(status, result.candidates, tuple(diagnostics)), stored, tuple(diagnostics))

    def _normalize_candidate(self, raw: Any, *, allowed: set[str]) -> BeliefCandidate:
        if not isinstance(raw, Mapping):
            raise BeliefExtractionError("candidate must be an object")
        raw_evidence = raw.get("evidence_ids", raw.get("source_event_ids"))
        if not isinstance(raw_evidence, list) or not raw_evidence:
            raise BeliefExtractionError("candidate must cite evidence_ids")
        evidence = tuple(str(item).strip() for item in raw_evidence if isinstance(item, str) and item.strip())
        if not evidence or set(evidence) - allowed:
            raise BeliefExtractionError("candidate evidence escapes the request boundary")
        return BeliefCandidate(raw.get("stance", ""), raw.get("confidence", 0.5), evidence)


def _request_prompt(request: BeliefExtractionRequest) -> str:
    return json.dumps({"source_event_id": request.source_event_id, "evidence_ids": list(request.evidence_ids), "text": request.text}, ensure_ascii=False)


_SYSTEM_PROMPT = """You are Stella's subjective belief extraction component.
Return JSON only: {\"beliefs\":[...]}. Extract at most four bounded, tentative
beliefs Stella may hold about the identified subject, based only on the source
text. Each item must contain stance, confidence in [0,1], and evidence_ids.
Every evidence id must be copied from the request. Do not return or invent
scope, role, subject identity, relationship scores, emotion scores, or history.
Use an empty beliefs array when the text does not support a useful belief."""


__all__ = [
    "BELIEF_SCHEMA",
    "BeliefCandidate",
    "BeliefExtractionError",
    "BeliefExtractionIngestResult",
    "BeliefExtractionRequest",
    "BeliefExtractionResult",
    "BeliefExtractor",
]
