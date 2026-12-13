from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, Sequence

from .models import Lifecycle, MemoryLayer, MemoryRecord, normalize_timestamp
from .store import MemoryStore
from ..capabilities import CapabilityStatus


class EmbeddingProvider(Protocol):
    model: str
    version: str

    def embed(self, text: str) -> Sequence[float]: ...

    def capability_status(self) -> dict[str, CapabilityStatus]: ...


class HashEmbeddingProvider:
    """Deterministic local embedding fallback; replaceable by a real provider."""

    model = "stella-hash"
    version = "1"

    def __init__(self, dimensions: int = 96) -> None:
        if dimensions < 8:
            raise ValueError("dimensions must be at least 8")
        self.dimensions = dimensions

    def embed(self, text: str) -> Sequence[float]:
        values = [0.0] * self.dimensions
        tokens = _tokens(text)
        for token in tokens:
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            values[index] += sign * (1.0 + min(len(token), 8) / 8.0)
        norm = math.sqrt(sum(value * value for value in values))
        return tuple(value / norm for value in values) if norm else tuple(values)

    def capability_status(self) -> dict[str, CapabilityStatus]:
        return {
            "embedding": CapabilityStatus(
                "embedding", "degraded", "semantic_embedding_provider_not_configured",
                {"provider": "hash_fallback", "model": self.model, "version": self.version, "dimensions": self.dimensions},
            )
        }


@dataclass(frozen=True)
class RetrievalItem:
    record: MemoryRecord
    score: float
    lexical_score: float
    vector_score: float
    citation: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalResult:
    status: str
    route_mode: str
    query: str
    items: tuple[RetrievalItem, ...] = ()
    vector_generation: int = 0
    candidate_count: int = 0
    diagnostic: str | None = None


class HybridRetriever:
    def __init__(self, store: MemoryStore, *, embedding_provider: EmbeddingProvider | None = None) -> None:
        self.store = store
        self.embedding_provider = embedding_provider

    def rebuild_index(self) -> int:
        if self.embedding_provider is None:
            return 0
        records = self.store.list(include_tombstoned=False)
        vectors: dict[str, Sequence[float]] = {}
        revisions: dict[str, tuple[str, str]] = {}
        for record in records:
            vector = tuple(float(value) for value in self.embedding_provider.embed(record.content))
            if len(vector) < 2 or any(not math.isfinite(value) for value in vector):
                raise ValueError("embedding provider returned an invalid vector")
            vectors[record.memory_id] = vector
            revisions[record.memory_id] = (record.updated_at, hashlib.sha256(record.content.encode("utf-8")).hexdigest())
        return self.store.replace_vectors(
            model=self.embedding_provider.model,
            version=self.embedding_provider.version,
            vectors=vectors,
            expected_revisions=revisions,
        )

    def index_pending(self, *, limit: int = 100, after_memory_id: str = "") -> tuple[int, int, int, str]:
        if self.embedding_provider is None:
            return 0, 0, 0, ""
        records = self.store.unindexed_memories(
            model=self.embedding_provider.model,
            version=self.embedding_provider.version,
            limit=limit,
            after_memory_id=after_memory_id,
        )
        indexed = stale = failed = 0
        for record in records:
            try:
                content_hash = hashlib.sha256(record.content.encode("utf-8")).hexdigest()
                vector = tuple(float(value) for value in self.embedding_provider.embed(record.content))
                if len(vector) < 2 or any(not math.isfinite(value) for value in vector):
                    raise ValueError("embedding provider returned an invalid vector")
                if self.store.put_vector(
                    model=self.embedding_provider.model,
                    version=self.embedding_provider.version,
                    record=record,
                    vector=vector,
                    content_hash=content_hash,
                ):
                    indexed += 1
                else:
                    stale += 1
            except Exception:
                failed += 1
                logging.getLogger("stella.memory.embedding_index").exception(
                    "stella_vector_index_record_failed", extra={"memory_id": record.memory_id}
                )
        return indexed, stale, failed, records[-1].memory_id if records else ""

    def search(
        self,
        query: str,
        *,
        scope_id: str,
        entity_ids: Sequence[str] = (),
        layers: Sequence[MemoryLayer] = (),
        role_id: str | None = None,
        limit: int = 8,
        offset: int = 0,
        created_after: str | None = None,
        created_before: str | None = None,
        importance_min: float | None = None,
        importance_max: float | None = None,
        confidence_min: float | None = None,
        confidence_max: float | None = None,
        lifecycles: Sequence[str] | None = None,
        touch_results: bool = True,
        browse_without_query: bool = False,
    ) -> RetrievalResult:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if not isinstance(scope_id, str) or not scope_id.strip():
            raise ValueError("scope_id must be non-empty")
        if type(limit) is not int or limit <= 0 or limit > 10_000:
            raise ValueError("limit must be between 1 and 10000")
        if type(offset) is not int or not 0 <= offset <= 1_000_000:
            raise ValueError("offset must be between 0 and 1000000")
        created_after = normalize_timestamp(created_after, field_name="created_after", allow_none=True)
        created_before = normalize_timestamp(created_before, field_name="created_before", allow_none=True)
        if created_after is not None and created_before is not None and created_after > created_before:
            raise ValueError("created_after must be less than or equal to created_before")
        bounds = (importance_min, importance_max, confidence_min, confidence_max)
        for name, value in zip(("importance_min", "importance_max", "confidence_min", "confidence_max"), bounds):
            if value is not None and not 0 <= float(value) <= 1:
                raise ValueError(f"{name} must be between 0 and 1")
        if importance_min is not None and importance_max is not None and importance_min > importance_max:
            raise ValueError("importance_min must be less than or equal to importance_max")
        if confidence_min is not None and confidence_max is not None and confidence_min > confidence_max:
            raise ValueError("confidence_min must be less than or equal to confidence_max")
        requested_lifecycles = set(lifecycles) if lifecycles is not None else None
        known_lifecycles = {item.value for item in Lifecycle} | {"superseded"}
        if requested_lifecycles is not None and (not requested_lifecycles or requested_lifecycles - known_lifecycles):
            raise ValueError("lifecycles contains an unsupported lifecycle")
        records = self.store.list(
            scope_id=scope_id,
            entity_ids=entity_ids,
            role_id=role_id,
            include_tombstoned=requested_lifecycles is not None and Lifecycle.TOMBSTONED.value in requested_lifecycles,
            include_invalidated=requested_lifecycles is not None and "superseded" in requested_lifecycles,
        )
        if layers:
            allowed = {layer if isinstance(layer, MemoryLayer) else MemoryLayer(layer) for layer in layers}
            records = [record for record in records if record.layer in allowed]
        if created_after is not None:
            records = [record for record in records if record.created_at >= created_after]
        if created_before is not None:
            records = [record for record in records if record.created_at <= created_before]
        if importance_min is not None:
            records = [record for record in records if record.importance >= importance_min]
        if importance_max is not None:
            records = [record for record in records if record.importance <= importance_max]
        if confidence_min is not None:
            records = [record for record in records if record.confidence >= confidence_min]
        if confidence_max is not None:
            records = [record for record in records if record.confidence <= confidence_max]
        if requested_lifecycles is not None:
            records = [
                record for record in records
                if ("superseded" if record.invalid_at is not None else record.lifecycle.value) in requested_lifecycles
            ]
        candidate_count = len(records)
        if not query.strip() and not browse_without_query:
            return RetrievalResult("empty", "structured_fallback", query, diagnostic="empty_query")
        if not query.strip():
            records.sort(key=lambda record: (record.updated_at, record.memory_id), reverse=True)
            items = tuple(RetrievalItem(record, 0.0, 0.0, 0.0) for record in records[offset:offset + limit])
            if touch_results:
                for item in items:
                    self.store.touch(item.record.memory_id)
            return RetrievalResult(
                "ready" if records else "empty",
                "structured_fallback",
                query,
                items,
                candidate_count=candidate_count,
                diagnostic="browse_without_keyword",
            )
        if not records:
            return RetrievalResult("empty", "structured_fallback", query, candidate_count=0)
        lexical = {record.memory_id: _lexical_score(query, record.content) for record in records}
        vector_scores: dict[str, float] = {}
        generation = 0
        vector_diagnostic: str | None = None
        if self.embedding_provider is not None:
            generation, rows = self.store.vector_representation_rows(model=self.embedding_provider.model, version=self.embedding_provider.version, scope_id=scope_id, role_id=role_id)
            if rows:
                try:
                    query_vector = tuple(float(value) for value in self.embedding_provider.embed(query))
                    indexed_dimensions = {len(row[3]) for row in rows}
                    if len(query_vector) < 2 or any(not math.isfinite(value) for value in query_vector):
                        vector_diagnostic = "INVALID_QUERY_EMBEDDING"
                    elif indexed_dimensions != {len(query_vector)}:
                        vector_diagnostic = "EMBEDDING_DIMENSION_MISMATCH"
                    else:
                        for memory_id, _namespace, _representation_id, vector, source_revision, _row_scope, _row_role, content_hash in rows:
                            record = next((item for item in records if item.memory_id == memory_id), None)
                            if record is None:
                                continue
                            if source_revision != record.updated_at or content_hash != hashlib.sha256(record.content.encode("utf-8")).hexdigest():
                                continue
                            vector_scores[memory_id] = max(vector_scores.get(memory_id, 0.0), _cosine(query_vector, vector))
                except Exception as exc:
                    vector_diagnostic = "VECTOR_QUERY_EMBEDDING_FAILED"
                    logging.getLogger("stella.memory.retrieval").warning(
                        "stella_vector_query_embedding_failed", extra={"error_type": type(exc).__name__}
                    )
        scored: list[RetrievalItem] = []
        for record in records:
            lexical_score = lexical[record.memory_id]
            vector_score = vector_scores.get(record.memory_id, 0.0)
            recency = _recency_score(record.updated_at)
            score = (0.55 * lexical_score) + (0.35 * vector_score if vector_scores else 0.0) + (0.10 * (record.importance * 0.7 + recency * 0.3))
            if lexical_score == 0 and vector_score <= 0:
                score = 0.02 * (record.importance * 0.7 + recency * 0.3)
            scored.append(RetrievalItem(record, score, lexical_score, vector_score, {"memory_id": record.memory_id, "scope_id": record.scope_id, "source_event_ids": list(record.provenance.get("source_event_ids", ())) if isinstance(record.provenance, dict) else []}))
        scored.sort(key=lambda item: (item.score, item.record.updated_at, item.record.memory_id), reverse=True)
        route = "hybrid_vector" if vector_scores else "structured_fallback"
        status = "ready" if scored else "empty"
        diagnostic = None if vector_scores else (vector_diagnostic or ("VECTOR_INDEX_UNAVAILABLE" if self.embedding_provider is None or generation == 0 else "VECTOR_NO_VALID_HITS"))
        page = scored[offset:offset + limit]
        if touch_results:
            for item in page:
                self.store.touch(item.record.memory_id)
        return RetrievalResult(status, route, query, tuple(page), generation, candidate_count, diagnostic)


def _tokens(text: str) -> tuple[str, ...]:
    lowered = text.lower()
    words = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]", lowered)
    return tuple(words)


def _lexical_score(query: str, content: str) -> float:
    query_tokens = set(_tokens(query))
    content_tokens = set(_tokens(content))
    if not query_tokens:
        return 0.0
    return len(query_tokens.intersection(content_tokens)) / len(query_tokens)


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right):
        return 0.0
    denominator = math.sqrt(sum(value * value for value in left)) * math.sqrt(sum(value * value for value in right))
    if denominator == 0:
        return 0.0
    return max(0.0, sum(a * b for a, b in zip(left, right)) / denominator)


def _recency_score(value: str) -> float:
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        age_days = max(0.0, (datetime.now(timezone.utc) - timestamp).total_seconds() / 86_400)
    except ValueError:
        return 0.0
    return math.exp(-age_days / 30.0)


@dataclass(frozen=True)
class EmbeddingIndexConfig:
    interval_seconds: float = 30.0
    batch_size: int = 16

    def __post_init__(self) -> None:
        interval = float(self.interval_seconds)
        if not math.isfinite(interval) or interval < 0:
            raise ValueError("interval_seconds must be finite and non-negative")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 1_000:
            raise ValueError("batch_size must be between 1 and 1000")


class EmbeddingIndexWorker:
    """Incrementally index missing or updated records; missing rows survive restarts."""

    def __init__(self, retriever: HybridRetriever, *, config: EmbeddingIndexConfig | None = None, diagnostic_sink=None) -> None:
        if retriever.embedding_provider is None:
            raise ValueError("embedding provider is required")
        self.retriever = retriever
        self.store = retriever.store
        self.config = config or EmbeddingIndexConfig()
        self.diagnostic_sink = diagnostic_sink
        self.logger = logging.getLogger("stella.memory.embedding_index")
        self._cursor = ""
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._stop_event is not None and not self._stop_event.is_set()

    def process_once(self) -> dict[str, int]:
        try:
            indexed, stale, failed, last_id = self.retriever.index_pending(limit=self.config.batch_size, after_memory_id=self._cursor)
            self._cursor = last_id
            if last_id:
                self._diagnostic("vector_index_batch", last_id, {"indexed": indexed, "stale": stale, "failed": failed})
            return {"indexed": indexed, "stale": stale, "failed": failed}
        except Exception as exc:
            self.logger.error("stella_vector_index_batch_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
            self._diagnostic("vector_index_batch_failed", "worker", {"error_type": type(exc).__name__})
            return {"indexed": 0, "stale": 0, "failed": 1}

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="stella-memory-embedding-index")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        task, self._task = self._task, None
        if task is not None:
            await task
        self._stop_event = None

    async def _run(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            await asyncio.to_thread(self.process_once)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.01, self.config.interval_seconds))
            except asyncio.TimeoutError:
                continue

    def _diagnostic(self, action: str, subject_id: str, detail: dict[str, object]) -> None:
        if self.diagnostic_sink is not None:
            self.diagnostic_sink(action, subject_id, detail)

