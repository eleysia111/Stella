from __future__ import annotations

import logging
import time
import base64
import binascii
import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.concurrency import run_in_threadpool

from app.channel_identity import IdentityResolver
from app.desktop import desktop_for, envelope, timestamp
from app.person_scope import normalize_scope, origins_view
from app.role_context import cross_role_denied, require_role_context, role_error
from app.schemas import MemoryCreate, MemoryPatch, RoleId, Scope
from stella.memory.narrative import narrative_state

logger = logging.getLogger("stella_desktop_api.memory")
router = APIRouter(prefix="/memory", tags=["memory"])

MemoryLayerName = Literal[
    "event", "episodic", "semantic", "procedural", "core_profile", "session", "belief"
]
LifecycleName = Literal["candidate", "active", "consolidated", "superseded", "tombstoned"]
_NARRATIVE_INLINE_MARKUP = re.compile(
    r"(?:</?[A-Za-z][^>\n]*>|`[^`\n]+`|(?:\*\*|__|~~).+?(?:\*\*|__|~~)|!?\[[^\]\n]+\]\([^)\n]+\)|(?<!\w)[*_][^*_\n]+[*_](?!\w))"
)


class MemorySearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_id: str = Field(default="wechatauto", min_length=1, max_length=256)  # D24: may be omitted
    keyword: str = Field(
        default="",
        max_length=2_000,
        validation_alias=AliasChoices("keyword", "query"),
    )
    layer: MemoryLayerName | None = None
    scope_ids: list[str] | None = Field(default=None, min_length=1, max_length=10)
    entity_ids: list[str] = Field(default_factory=list, max_length=100)
    created_after: datetime | None = None
    created_before: datetime | None = None
    importance_min: float | None = Field(default=None, ge=0, le=1)
    importance_max: float | None = Field(default=None, ge=0, le=1)
    confidence_min: float | None = Field(default=None, ge=0, le=1)
    confidence_max: float | None = Field(default=None, ge=0, le=1)
    lifecycle: list[LifecycleName] | None = Field(default=None, min_length=1, max_length=5)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=9_900)

    @field_validator("scope_id")
    @classmethod
    def normalize_scope(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("scope_id must not be blank")
        return normalize_scope(value)  # D24: v1.1.8 aliases read as wechatauto

    @field_validator("keyword")
    @classmethod
    def normalize_query(cls, value: str) -> str:
        return value.strip()

    @field_validator("scope_ids", "entity_ids")
    @classmethod
    def normalize_ids(cls, values: list[str] | None, info) -> list[str] | None:
        if values is None:
            return None
        normalized = list(dict.fromkeys(normalize_scope(item.strip()) if info.field_name == "scope_ids"
                                        else item.strip() for item in values))
        if any(not item for item in normalized):
            raise ValueError("ids must not contain blank values")
        return normalized

    @field_validator("created_after", "created_before")
    @classmethod
    def require_timezone(cls, value: datetime | None, info):
        if value is None:
            return value
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{info.field_name} must include a timezone")
        return value

    @model_validator(mode="after")
    def validate_bounds(self) -> "MemorySearchRequest":
        if self.scope_ids and self.scope_id not in self.scope_ids:
            raise ValueError("scope_ids must include scope_id")
        if self.created_after and self.created_before:
            if self.created_after > self.created_before:
                raise ValueError("created_after must not be after created_before")
        if self.importance_min is not None and self.importance_max is not None:
            if self.importance_min > self.importance_max:
                raise ValueError("importance_min must not exceed importance_max")
        if self.confidence_min is not None and self.confidence_max is not None:
            if self.confidence_min > self.confidence_max:
                raise ValueError("confidence_min must not exceed confidence_max")
        return self


class _ConstellationDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class ConstellationNode(_ConstellationDTO):
    id: str
    layer: MemoryLayerName
    visual_kind: Literal["star", "planet", "dust"]
    x: float = Field(ge=-1, le=1)
    y: float = Field(ge=-1, le=1)
    z: float = Field(ge=-1, le=1)
    glow_weight: float = Field(ge=0, le=1)
    importance: float = Field(ge=0, le=1)
    confidence: float = Field(ge=0, le=1)
    retention_score: float | None = Field(default=None, ge=0, le=1)
    retention: Literal["short", "mid", "long"]
    dormant: bool
    entity_ids: list[str]
    occurred_at: str
    label: str = Field(max_length=160)
    drilldown: Literal["none", "evidence", "trace"]

    @field_validator("occurred_at")
    @classmethod
    def validate_occurred_at(cls, value: str) -> str:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value


class ConstellationEdge(_ConstellationDTO):
    id: str
    kind: Literal["consolidation", "promotion", "extraction"]
    source: str
    target: str


class ConstellationLayout(_ConstellationDTO):
    version: Literal["stable_hash_v1"]
    semantic_proximity: Literal[False]

    @field_validator("semantic_proximity", mode="before")
    @classmethod
    def require_boolean_false(cls, value: Any) -> bool:
        if type(value) is not bool or value:
            raise ValueError("semantic_proximity must be false")
        return value


class ConstellationData(_ConstellationDTO):
    nodes: list[ConstellationNode] = Field(max_length=500)
    edges: list[ConstellationEdge] = Field(max_length=2_000)
    total_estimate: int = Field(ge=0)
    truncated: bool
    edge_total_estimate: int = Field(ge=0)
    edges_truncated: bool
    layout: ConstellationLayout


class ConstellationMeta(_ConstellationDTO):
    timestamp: str
    request_id: str


class ConstellationEnvelope(_ConstellationDTO):
    success: Literal[True]
    data: ConstellationData
    error: None
    meta: ConstellationMeta


def _timestamp(value: str | None) -> str | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _source_ids(record: Any) -> list[str]:
    provenance = dict(record.provenance) if isinstance(record.provenance, dict) else {}
    for key in ("source_event_ids", "evidence_ids"):
        values = provenance.get(key)
        if isinstance(values, (list, tuple)):
            normalized = list(dict.fromkeys(value for value in values if isinstance(value, str) and value))
            if normalized:
                return normalized
    single = provenance.get("source_event_id")
    return [single] if isinstance(single, str) and single else []


def memory_view(
    record: Any,
    event_times: dict[str, str] | None = None,
    now: datetime | None = None,
    *,
    retention: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event_times = event_times or {}
    now = now or datetime.now(timezone.utc)
    retention = retention or {}
    provenance = dict(record.provenance) if isinstance(record.provenance, dict) else {}
    source_ids = _source_ids(record)
    extracted_by = provenance.get("extractor_model") or provenance.get("extraction_schema") or record.source
    ttl_seconds = None
    if record.expires_at:
        expiry = datetime.fromisoformat(record.expires_at.replace("Z", "+00:00"))
        ttl_seconds = max(0, int((expiry - now).total_seconds()))
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    title = metadata.get("title")
    tags = metadata.get("tags")
    related_memories = metadata.get("relatedMemories")
    return {
        **record.to_dict(),
        "id": record.memory_id,
        "memory_id": record.memory_id,
        "layer": record.layer.value,
        "content": record.content,
        "title": title if isinstance(title, str) else record.content[:80],
        "tags": [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
        "relatedMemories": [item for item in related_memories if isinstance(item, str)] if isinstance(related_memories, list) else [],
        "createdAt": record.created_at,
        "updatedAt": record.updated_at,
        "scope_id": record.scope_id,
        "entity_ids": list(record.entity_ids),
        # Raw conversation IDs stay out of the copy of metadata (D24 §7.4).
        "metadata": {key: value for key, value in metadata.items() if key != "origins"},
        # D24 §7.4: where it was said, as labels (私聊 / 群名 / 一个群).
        "origins": origins_view(metadata),
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "event_occurred_at": event_times.get(record.memory_id),
        "importance": record.importance,
        "confidence": record.confidence,
        "lifecycle": "superseded" if record.invalid_at is not None else record.lifecycle.value,
        "provenance": {
            "source_event_id": source_ids[0] if source_ids else provenance.get("source_event_id"),
            "extracted_by": extracted_by,
            "evidence_ids": source_ids,
        },
        "ttl_seconds": ttl_seconds,
        "retention": retention.get("retention"),
        "retention_score": retention.get("retention_score"),
        "dormant": retention.get("dormant_at") is not None,
    }


def _memory_dict(record: Any, event_times: dict[str, str], now: datetime, retention: dict[str, Any] | None = None) -> dict[str, Any]:
    return memory_view(record, event_times, now, retention=retention)


@router.post("/search")
async def search_memories(payload: MemorySearchRequest, request: Request,
                          role_id: Annotated[RoleId, Query()]) -> dict[str, Any]:
    scope_ids = payload.scope_ids or [payload.scope_id]
    runtime = await require_role_context(request, role_id=role_id, scope_ids=scope_ids)
    fetch_limit = min(payload.offset + payload.limit, 10_000)
    layers = (payload.layer,) if payload.layer else ()
    search_started = time.monotonic()
    try:
        results = []
        for scope_id in scope_ids:
            result = await run_in_threadpool(
                runtime.retriever.search,
                payload.keyword,
                scope_id=scope_id,
                entity_ids=payload.entity_ids,
                layers=layers,
                role_id=role_id,
                limit=fetch_limit,
                offset=0,
                created_after=_timestamp(payload.created_after.isoformat()) if payload.created_after else None,
                created_before=_timestamp(payload.created_before.isoformat()) if payload.created_before else None,
                importance_min=payload.importance_min,
                importance_max=payload.importance_max,
                confidence_min=payload.confidence_min,
                confidence_max=payload.confidence_max,
                lifecycles=payload.lifecycle,
                touch_results=False,
                browse_without_query=True,
            )
            results.append(result)
        merged: dict[str, Any] = {}
        for result in results:
            for item in result.items:
                current = merged.get(item.record.memory_id)
                if current is None or item.score > current.score:
                    merged[item.record.memory_id] = item
        all_items = sorted(
            merged.values(),
            key=lambda item: (item.score, item.record.updated_at, item.record.memory_id),
            reverse=True,
        )
        total = sum(result.candidate_count for result in results)
        page = all_items[payload.offset:payload.offset + payload.limit]
        event_times: dict[str, str] = {}
        for result_scope in dict.fromkeys(item.record.scope_id for item in page):
            scoped_page = [item for item in page if item.record.scope_id == result_scope]
            event_times.update(await run_in_threadpool(
                runtime.store.event_occurrence_times,
                [item.record.memory_id for item in scoped_page],
                scope_id=result_scope,
                role_id=role_id,
                source_event_ids={
                    item.record.memory_id: item.record.provenance.get("source_event_ids", ())
                    for item in scoped_page
                    if isinstance(item.record.provenance, dict)
                },
                source_memory_ids={
                    item.record.memory_id: item.record.provenance.get("source_memory_ids", ())
                    for item in scoped_page
                    if isinstance(item.record.provenance, dict)
                },
            ))
        retention_values = await run_in_threadpool(runtime.store.retention_values, [item.record.memory_id for item in page])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("memory_search_failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Memory search is unavailable") from exc

    fallback = any(result.route_mode != "hybrid_vector" for result in results)
    search_status = "ready" if not fallback else "degraded"
    if total == 0:
        search_status = "ready"
    diagnostics = list(dict.fromkeys(result.diagnostic for result in results if result.diagnostic))
    route_mode = "hybrid_vector" if not fallback else "structured_fallback"

    now = datetime.now(timezone.utc)
    timestamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    diagnostic_sink = getattr(runtime, "record_diagnostic", None)
    if callable(diagnostic_sink):
        try:
            await run_in_threadpool(
                diagnostic_sink,
                "memory_search",
                payload.scope_id,
                {
                    "scope_count": len(scope_ids),
                    "candidate_count": total,
                    "returned_count": len(page),
                    "route_mode": route_mode,
                    "fallback_used": fallback,
                    "duration_ms": round((time.monotonic() - search_started) * 1000, 2),
                },
            )
        except Exception as exc:
            logger.warning("memory_search_diagnostic_failed error_type=%s", type(exc).__name__)
    return {
        "success": True,
        "data": {
            "total": total,
            "count": len(page),
            "offset": payload.offset,
            "memories": [_memory_dict(item.record, event_times, now, retention_values.get(item.record.memory_id)) for item in page],
            "search_status": search_status,
            "fallback_used": fallback,
            "route_mode": route_mode,
            "diagnostic": diagnostics or None,
        },
        "error": None,
        "meta": {
            "timestamp": timestamp,
            "request_id": getattr(request.state, "request_id", ""),
        },
    }


def frontend_memory(record: Any, runtime: Any | None = None) -> dict:
    retention = None
    if runtime is not None:
        retention = runtime.store.retention_values([record.memory_id]).get(record.memory_id)
    return memory_view(record, retention=retention)


def scoped_record(runtime, memory_id: str, scope: str, role_id: str):
    record = runtime.store.get(memory_id)
    if record is not None and record.scope_id == scope and record.role_id != role_id:
        raise cross_role_denied()
    if (record is None or record.scope_id != scope or record.lifecycle.value == "tombstoned"
            or record.invalid_at is not None
            or (record.expires_at is not None and record.expires_at <= timestamp())
            or record.role_id != role_id):
        raise HTTPException(404, "Memory not found in scope")
    return record


def list_frontend_memories(runtime, role_id, scope, search, tags, sort_by, order, page, page_size,
                           retention=None, include_dormant=False, layers=()):
    result = runtime.store.list_memory_page(
        scope_id=scope,
        role_id=role_id,
        page=page,
        page_size=page_size,
        search=search,
        tags=tags,
        sort_by=sort_by,
        sort_order=order,
        retention=retention,
        include_dormant=include_dormant,
        layers=tuple(layers),
    )
    records = result["records"]
    ids = [record.memory_id for record in records]
    event_times = runtime.store.event_occurrence_times(
        ids,
        scope_id=scope,
        role_id=role_id,
        source_event_ids={record.memory_id: record.provenance.get("source_event_ids", ()) for record in records if isinstance(record.provenance, dict)},
        source_memory_ids={record.memory_id: record.provenance.get("source_memory_ids", ()) for record in records if isinstance(record.provenance, dict)},
    )
    return {
        "items": [memory_view(record, event_times, retention=result["retentions"].get(record.memory_id)) for record in records],
        "total": result["total"],
        "page": result["page"],
        "pageSize": result["pageSize"],
    }


# 必须位于 /{memory_id} 前，确保静态搜索路径不会被当作 id。
async def _with_entities(request: Request, runtime, role_id: str, data, scope_id: str | None = None):
    """D25 §3.4: ``entities`` (name and avatar) next to every ``entity_ids``, each ID resolved once."""
    return await run_in_threadpool(IdentityResolver(request.app, runtime, role_id, scope_id).attach, data)


@router.get("/search")
async def search_frontend(request: Request, scope_id: Annotated[Scope, Query()],
                          role_id: Annotated[RoleId, Query()],
                          q: str = Query("", max_length=2000),
                          page: int = Query(1, ge=1, le=10000), pageSize: int = Query(20, ge=1, le=100)):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    result = await run_in_threadpool(list_frontend_memories, runtime, role_id, scope_id,
                                    q, [], "updatedAt", "desc", page, pageSize)
    return envelope(request, await _with_entities(request, runtime, role_id, result, scope_id))


@router.get("")
async def list_memories(request: Request, scope_id: Annotated[Scope, Query()],
                        role_id: Annotated[RoleId, Query()],
                        page: int = Query(1, ge=1, le=10000), pageSize: int = Query(20, ge=1, le=100),
                        search: str = Query("", max_length=2000), tags: list[str] = Query(default=[], max_length=100),
                        sortBy: Literal["createdAt", "updatedAt", "title"] = "updatedAt",
                        sortOrder: Literal["asc", "desc"] = "desc",
                        retention: Literal["short", "mid", "long"] | None = None,
                        include_dormant: bool = False,
                        # K45 / K43: only these layers (repeatable); without it every layer except
                        # the duplicate turn events K37 retired, which need the event layer asked for.
                        layers: list[MemoryLayerName] = Query(default=[], max_length=8)):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    result = await run_in_threadpool(list_frontend_memories, runtime, role_id, scope_id,
                                    search, tags, sortBy, sortOrder, page, pageSize, retention, include_dormant,
                                    layers)
    return envelope(request, await _with_entities(request, runtime, role_id, result, scope_id))


def create_frontend_memory(runtime, payload, role_id):
    from stella.memory.models import MemoryLayer, MemoryRecord, MemoryTier
    from uuid import uuid4
    memory_id = str(uuid4())
    layer = MemoryLayer(payload.layer)
    tier = MemoryTier(payload.tier or ("hot" if layer is MemoryLayer.EVENT else "warm"))
    record = MemoryRecord(memory_id=memory_id, scope_id=payload.scope_id,
                          content=payload.content, layer=layer, tier=tier, source="desktop_user",
                          entity_ids=tuple(payload.entity_ids), importance=payload.importance,
                          confidence=payload.confidence, role_id=role_id,
                          metadata={"title": payload.title, "tags": payload.tags, "relatedMemories": payload.relatedMemories},
                          provenance={"source": "desktop_user"})
    if layer is MemoryLayer.EVENT:
        content_hash = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
        committed_id = runtime.store.put_event(
            record,
            event_id=f"desktop_event_{memory_id}",
            idempotency_key=f"desktop-memory:{memory_id}",
            scope_id=record.scope_id,
            content_hash=content_hash,
            occurred_at=record.created_at,
            payload={"source": "desktop_user", "entity_ids": list(record.entity_ids)},
        )
        record = runtime.store.get(committed_id) or record
    else:
        runtime.store.put(record)
    return frontend_memory(record, runtime)


@router.post("", status_code=201)
async def create_memory(payload: MemoryCreate, request: Request,
                        role_id: Annotated[RoleId, Query()]):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(payload.scope_id,))
    return envelope(request, await run_in_threadpool(create_frontend_memory, runtime, payload, role_id))


@router.get("/constellation", response_model=ConstellationEnvelope)
async def memory_constellation(
    request: Request,
    scope_id: Annotated[Scope, Query()],
    role_id: Annotated[RoleId, Query()],
    limit: int = Query(300, ge=1, le=500),
    include_dormant: bool = False,
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    read_snapshot = getattr(runtime.store, "constellation_snapshot", None)
    if not callable(read_snapshot):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Constellation read service is unavailable")
    try:
        from stella.memory.constellation import build_constellation
    except (ImportError, AttributeError):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Constellation read service is unavailable") from None
    try:
        snapshot = await run_in_threadpool(
            read_snapshot,
            scope_id=scope_id,
            role_id=role_id,
            limit=limit,
            include_dormant=include_dormant,
        )
        projected = await run_in_threadpool(
            build_constellation,
            snapshot,
            role_id=role_id,
            scope_id=scope_id,
        )
        data = ConstellationData.model_validate(projected).model_dump(mode="json")
        json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (ValidationError, TypeError, ValueError, OverflowError, json.JSONDecodeError):
        raise role_error(
            503,
            "CONSTELLATION_DATA_INVALID",
            "Persisted constellation data is invalid",
        ) from None
    except sqlite3.OperationalError as exc:
        if str(exc) != "malformed JSON":
            raise
        raise role_error(
            503,
            "CONSTELLATION_DATA_INVALID",
            "Persisted constellation data is invalid",
        ) from None
    return envelope(request, data)


def _encode_episode_cursor(cursor: tuple[str, str] | None, total_estimate: int) -> str | None:
    if cursor is None:
        return None
    raw = json.dumps(
        {"occurred_at": cursor[0], "memory_id": cursor[1], "total_estimate": total_estimate},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_episode_cursor(value: str | None) -> tuple[tuple[str, str], int | None] | None:
    if value is None:
        return None
    try:
        padding = "=" * (-len(value) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(value + padding))
        required = {"occurred_at", "memory_id"}
        if (
            not isinstance(decoded, dict)
            or not required.issubset(decoded)
            or set(decoded) - required - {"total_estimate"}
        ):
            raise ValueError
        occurred_at = _timestamp(str(decoded["occurred_at"]))
        memory_id = decoded["memory_id"]
        if not isinstance(memory_id, str) or not memory_id or len(memory_id) > 256:
            raise ValueError
        total_estimate = decoded.get("total_estimate")
        if total_estimate is not None and (type(total_estimate) is not int or total_estimate < 0):
            raise ValueError
        return (occurred_at or "", memory_id), total_estimate
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "Invalid episode cursor") from None


def _query_time(value: datetime | None, field_name: str) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(422, f"{field_name} must include a timezone")
    return _timestamp(value.isoformat())


def _project_episode_narrative(consolidation: dict[str, Any], summary: str) -> tuple[str | None, str]:
    kind = consolidation.get("narrative_kind")
    if kind == "unavailable":
        return None, "unavailable"
    narrative = consolidation.get("narrative")
    if kind != "llm_micro_story_v1" or consolidation.get("narrative_status") != "generated" or not isinstance(narrative, str):
        return None, "deterministic_multi_event"
    value = narrative.strip()
    if not value or len(value) > 2_000:
        return None, "deterministic_multi_event"
    if any(unicodedata.category(char).startswith("C") and char not in "\n\r\t" for char in value):
        return None, "deterministic_multi_event"
    try:
        json.loads(value)
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    else:
        return None, "deterministic_multi_event"
    if "```" in value or _NARRATIVE_INLINE_MARKUP.search(value) or any(
        re.match(r"^(?:#{1,6}|>|[-*+]|\d+[.)])\s", line.lstrip())
        for line in value.splitlines()
    ):
        return None, "deterministic_multi_event"
    if _normalized_narrative(value) == _normalized_narrative(summary):
        return None, "deterministic_multi_event"
    return value, "llm_micro_story_v1"


def _episode_narrative(record) -> tuple[str | None, str]:
    """(narrative, narrative_kind) of one episode record, the same projection everywhere."""
    return _project_episode_narrative(_consolidation_of(record), record.content)


def _consolidation_of(record) -> dict[str, Any]:
    metadata = record.metadata if isinstance(record.metadata, dict) else {}
    consolidation = metadata.get("consolidation", {})
    return consolidation if isinstance(consolidation, dict) else {}


# K44: tries per episode before the backfill gives up (Core ConsolidationConfig default).
NARRATIVE_BACKFILL_MAX_ATTEMPTS = 3


def _backfill_running_ids(request: Request) -> frozenset[str]:
    """K47: episodes the backfill is writing right now; empty when the service cannot say."""
    reader = getattr(getattr(request.app.state, "stella_service", None), "narrative_backfill_running_ids", None)
    try:
        return frozenset(reader()) if callable(reader) else frozenset()
    except Exception as exc:  # only a hint: the episode then reads as pending
        logger.warning("narrative_backfill_running_ids_failed error_type=%s", type(exc).__name__)
        return frozenset()


def _episode_narrative_status(record, running_ids: frozenset[str]) -> str:
    """K47 (K44b): pending / running / generated / failed, the same rule as narrative-status."""
    return narrative_state(_consolidation_of(record), max_attempts=NARRATIVE_BACKFILL_MAX_ATTEMPTS,
                           running=record.memory_id in running_ids)


def _normalized_narrative(value: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKC", value).casefold()
        if char.isalnum()
    )


@router.get("/episodes")
async def list_episodes(
    request: Request,
    scope_id: Annotated[Scope, Query()],
    role_id: Annotated[RoleId, Query()],
    before: str | None = Query(default=None, max_length=512),
    limit: int = Query(20, ge=1, le=20),
    entity_id: str | None = Query(default=None, min_length=1, max_length=256),
    include_dormant: bool = False,
    occurred_after: datetime | None = None,
    occurred_before: datetime | None = None,
    importance_min: float | None = Query(default=None, ge=0, le=1),
    importance_max: float | None = Query(default=None, ge=0, le=1),
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    decoded_cursor = _decode_episode_cursor(before)
    try:
        result = await run_in_threadpool(
            runtime.store.list_episode_page,
            scope_id=scope_id,
            role_id=role_id,
            limit=limit,
            before=decoded_cursor[0] if decoded_cursor else None,
            entity_id=entity_id.strip() if entity_id else None,
            include_dormant=include_dormant,
            occurred_after=_query_time(occurred_after, "occurred_after"),
            occurred_before=_query_time(occurred_before, "occurred_before"),
            importance_min=importance_min,
            importance_max=importance_max,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    ids = [item["record"].memory_id for item in result["items"]]
    retentions = await run_in_threadpool(runtime.store.retention_values, ids)
    cursor_total = decoded_cursor[1] if decoded_cursor and decoded_cursor[1] is not None else 0
    total_estimate = max(result["total_estimate"], cursor_total)
    running_ids = _backfill_running_ids(request)
    items = []
    for item in result["items"]:
        record = item["record"]
        retention = retentions.get(record.memory_id, {})
        narrative_value, narrative_kind_value = _episode_narrative(record)
        items.append({
            "narrative_status": _episode_narrative_status(record, running_ids),
            "id": record.memory_id,
            "summary": record.content,
            "narrative": narrative_value,
            "narrative_kind": narrative_kind_value,
            "occurred_at": item["occurred_at"],
            "entity_ids": list(record.entity_ids),
            "importance": record.importance,
            "retention_score": item["retention_score"],
            "dormant": item["dormant"],
            "evidence_count": item["evidence_count"],
            "promoted_semantic_count": item["promoted_semantic_count"],
            "retention": retention.get("retention", "mid"),
        })
    return envelope(request, await _with_entities(request, runtime, role_id, {
        "items": items,
        "next_cursor": _encode_episode_cursor(result["next_cursor"], total_estimate),
        "total_estimate": total_estimate,
    }, scope_id))


@router.get("/episodes/narrative-status")
async def episode_narrative_status(request: Request, role_id: Annotated[RoleId, Query()]):
    """K44: micro-story backfill progress of one role.

    ``pending`` still waits for a story (``running`` of them are being written right now),
    ``failed`` ran out of tries, ``generated`` has one. K47: ``rate_per_hour`` is how many
    stories the backfill wrote in the last hour (0 when none: no time estimate then)."""
    runtime = await require_role_context(request, role_id=role_id, scope_ids=())
    counts = await run_in_threadpool(runtime.store.narrative_status_counts, role_id=role_id,
                                     max_attempts=NARRATIVE_BACKFILL_MAX_ATTEMPTS)
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds").replace("+00:00", "Z")
    rate = await run_in_threadpool(runtime.store.narrative_backfilled_since, since=since, role_id=role_id)
    service = getattr(request.app.state, "stella_service", None)
    reader = getattr(service, "narrative_backfill_running", None)
    try:
        running = int(reader()) if callable(reader) else 0
    except Exception as exc:  # the counts still answer; "running" is only a hint
        logger.warning("narrative_backfill_running_failed error_type=%s", type(exc).__name__)
        running = 0
    return envelope(request, {**counts, "running": min(running, counts["pending"]), "rate_per_hour": rate})


@router.get("/episodes/{episode_id}/evidence")
async def episode_evidence(
    episode_id: str,
    request: Request,
    scope_id: Annotated[Scope, Query()],
    role_id: Annotated[RoleId, Query()],
    limit: int = Query(500, ge=1, le=500),
    offset: int = Query(0, ge=0, le=100_000),
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    try:
        result = await run_in_threadpool(
            runtime.store.get_episode_evidence,
            episode_id,
            scope_id=scope_id,
            role_id=role_id,
            limit=limit,
            offset=offset,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if result is None:
        record = await run_in_threadpool(runtime.store.get, episode_id)
        if record is not None and record.scope_id == scope_id and record.role_id != role_id:
            raise cross_role_denied()
        raise HTTPException(404, "Episode not found in scope")
    return envelope(request, result)


@router.get("/{memory_id}/trace")
async def memory_trace(memory_id: str, request: Request, scope_id: Annotated[Scope, Query()],
                       role_id: Annotated[RoleId, Query()]):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    trace = await run_in_threadpool(runtime.store.get_memory_trace, memory_id, scope_id=scope_id, role_id=role_id)
    if trace is None:
        record = await run_in_threadpool(runtime.store.get, memory_id)
        if record is not None and record.scope_id == scope_id and record.role_id != role_id:
            raise cross_role_denied()
        raise HTTPException(404, "Memory not found in scope")
    if not trace["complete"]:
        raise HTTPException(409, detail={
            "code": "INCOMPLETE_TRACE",
            "message": "No authorized source event is reachable for this semantic memory",
        })
    retention_values = await run_in_threadpool(
        runtime.store.retention_values,
        [item.memory_id for item in trace["episodes"]] + [trace["memory"].memory_id],
    )
    running_ids = _backfill_running_ids(request)
    return envelope(request, await _with_entities(request, runtime, role_id, {
        "memory": memory_view(trace["memory"], retention=retention_values.get(trace["memory"].memory_id)),
        "path_types": trace["path_types"],
        "episodes": [
            {
                "id": episode.memory_id,
                "summary": episode.content,
                # K45: the micro-story too, projected like GET /memory/episodes.
                "narrative": _episode_narrative(episode)[0],
                "narrative_kind": _episode_narrative(episode)[1],
                "narrative_status": _episode_narrative_status(episode, running_ids),
                "created_at": episode.created_at,
                "dormant": retention_values.get(episode.memory_id, {}).get("dormant_at") is not None,
            }
            for episode in trace["episodes"]
        ],
        "events": trace["events"],
    }, scope_id))


@router.get("/{memory_id}")
async def get_memory(memory_id: str, request: Request, scope_id: Annotated[Scope, Query()],
                     role_id: Annotated[RoleId, Query()]):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    record = await run_in_threadpool(scoped_record, runtime, memory_id, scope_id, role_id)
    view = await run_in_threadpool(frontend_memory, record, runtime)
    return envelope(request, await _with_entities(request, runtime, role_id, view, scope_id))


def update_frontend_memory(store, memory_id, scope, payload, role_id):
    from dataclasses import replace
    # transaction() 在此仅用于持有 Core store 的可重入锁；外层不写 SQL。
    # 唯一记忆变更由 Core put 提交，不依赖嵌套事务的多写回滚语义。
    with store.runtime.store.transaction():
        record = scoped_record(store.runtime, memory_id, scope, role_id)
        patch = payload.model_dump(exclude_unset=True)
        metadata = dict(record.metadata)
        for name in ("title", "tags", "relatedMemories"):
            if name in patch:
                metadata[name] = patch.pop(name)
        updated = replace(record, **patch, metadata=metadata, updated_at=timestamp())
        store.runtime.store.put(updated)
        return frontend_memory(updated, store.runtime)


@router.put("/{memory_id}")
async def update_memory(memory_id: str, payload: MemoryPatch, request: Request,
                        scope_id: Annotated[Scope, Query()], role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    return envelope(request, await run_in_threadpool(
        update_frontend_memory, desktop_for(request), memory_id, scope_id, payload, role_id,
    ))


def delete_frontend_memory(store, memory_id, scope, role_id):
    # 保持校验到 tombstone 的同一 Core 临界区；写入和审计副作用仍归 Core。
    with store.runtime.store.transaction():
        scoped_record(store.runtime, memory_id, scope, role_id)
        store.runtime.store.tombstone(memory_id, reason="desktop_delete", actor="desktop_user")
    return {"id": memory_id, "deleted": True, "soft_deleted": True}


@router.delete("/{memory_id}")
async def delete_memory(memory_id: str, request: Request, scope_id: Annotated[Scope, Query()],
                        role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    return envelope(request, await run_in_threadpool(
        delete_frontend_memory, desktop_for(request), memory_id, scope_id, role_id,
    ))
