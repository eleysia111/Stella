"""Durable EPISODIC-to-SEMANTIC promotion worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .extraction import MemoryExtractionRequest, MemoryExtractor
from .fact_dedupe import display_subject
from .models import FactRecord, Lifecycle, MemoryLayer, MemoryRecord, MemoryTier, utc_now
from .store import MemoryStore, _normalized_fact_object


@dataclass(frozen=True)
class PromotionConfig:
    enabled: bool = True
    interval_seconds: float = 60.0
    batch_size: int = 20
    ready_episode_threshold: int = 8
    idle_seconds: int = 86_400
    retry_delay_seconds: int = 300
    lease_seconds: int = 300

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be boolean")
        if not math.isfinite(float(self.interval_seconds)) or self.interval_seconds < 1:
            raise ValueError("interval_seconds must be at least 1")
        for name in ("batch_size", "ready_episode_threshold", "idle_seconds", "retry_delay_seconds", "lease_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.batch_size > 1_000 or self.ready_episode_threshold > 1_000:
            raise ValueError("promotion batch and threshold must not exceed 1000")
        if self.retry_delay_seconds > 86_400 or self.lease_seconds > 86_400:
            raise ValueError("retry and lease durations must not exceed one day")


class MemoryPromotionWorker:
    def __init__(
        self,
        store: MemoryStore,
        provider: Any | None,
        *,
        model: str,
        role_id: str | None,
        config: PromotionConfig | None = None,
        diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None,
    ) -> None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be non-empty")
        self.store = store
        self.provider = provider
        self.model = model.strip()
        self.role_id = role_id
        self.config = config or PromotionConfig()
        self.diagnostic_sink = diagnostic_sink
        self.logger = logging.getLogger("stella.memory.promotion")
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[Any] | None = None
        self._extractor = MemoryExtractor(provider, model=self.model) if callable(getattr(provider, "complete", None)) else None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._stop_event is not None and not self._stop_event.is_set()

    def process_once(self, *, now: str | None = None) -> dict[str, int]:
        current = _normalize_timestamp(now or utc_now())
        self.store.schedule_due_promotion_jobs(
            role_id=self.role_id,
            now=current,
            batch_size=self.config.batch_size,
            threshold=self.config.ready_episode_threshold,
            interval_seconds=self.config.idle_seconds,
        )
        jobs = self.store.claim_promotion_jobs(
            role_id=self.role_id,
            limit=self.config.batch_size,
            now=current,
            lease_seconds=self.config.lease_seconds,
        )
        result = {"claimed": len(jobs), "completed": 0, "empty": 0, "partial": 0, "retried": 0}
        for job in jobs:
            job_id = str(job["job_id"])
            episode: MemoryRecord = job["episode"]
            if self._extractor is None:
                self.store.retry_promotion_job(
                    job_id,
                    claim_token=str(job["locked_at"]),
                    error_code="provider_unavailable",
                    now=current,
                    retry_delay_seconds=self.config.retry_delay_seconds,
                )
                result["retried"] += 1
                self._diagnostic("memory_promotion_provider_unavailable", episode.memory_id, {
                    "job_id": job_id,
                    "status": "retryable",
                    "provider_configured": False,
                })
                continue
            try:
                request = MemoryExtractionRequest(
                    source_event_id=episode.memory_id,
                    text=episode.content,
                    scope_id=episode.scope_id,
                    entity_ids=episode.entity_ids,
                    role_id=self.role_id,
                    scope_kind=episode.scope_kind,
                )
                extraction = self._extractor.extract(request)
                if extraction.status == "rejected":
                    self.store.retry_promotion_job(
                        job_id,
                        claim_token=str(job["locked_at"]),
                        error_code="candidate_validation_rejected",
                        now=current,
                        retry_delay_seconds=self.config.retry_delay_seconds,
                    )
                    result["retried"] += 1
                    self._diagnostic("memory_promotion_validation_rejected", episode.memory_id, {
                        "job_id": job_id,
                        "status": extraction.status,
                        "validation_diagnostic_count": len(extraction.diagnostics),
                    })
                    continue
                semantic_candidates = tuple(item for item in extraction.candidates if item.memory_type is MemoryLayer.SEMANTIC)
                occurred_at = self._episode_time(episode)
                outputs = tuple(self._build_output(episode, candidate, occurred_at) for candidate in semantic_candidates)
                result_count = self.store.save_episode_promotion(
                    job_id,
                    role_id=self.role_id,
                    claim_token=str(job["locked_at"]),
                    outputs=outputs,
                    now=current,
                    retry_error_code="candidate_validation_partial" if extraction.status == "partial" else None,
                    retry_delay_seconds=self.config.retry_delay_seconds,
                )
            except Exception as exc:
                self.store.retry_promotion_job(
                    job_id,
                    claim_token=str(job["locked_at"]),
                    error_code=type(exc).__name__,
                    now=current,
                    retry_delay_seconds=self.config.retry_delay_seconds,
                )
                result["retried"] += 1
                self.logger.error(
                    "stella_memory_promotion_failed",
                    extra={"episode_id": episode.memory_id, "job_id": job_id, "error_type": type(exc).__name__},
                    exc_info=True,
                )
                self._diagnostic("memory_promotion_failed", episode.memory_id, {
                    "job_id": job_id,
                    "status": "retryable",
                    "error_type": type(exc).__name__,
                })
                continue
            if extraction.status == "partial":
                result["partial"] += 1
                result["retried"] += 1
                self._diagnostic("memory_promotion_partially_rejected", episode.memory_id, {
                    "job_id": job_id,
                    "status": extraction.status,
                    "result_count": result_count,
                    "validation_diagnostic_count": len(extraction.diagnostics),
                })
            elif result_count:
                result["completed"] += 1
                self._diagnostic("memory_promotion_completed", episode.memory_id, {
                    "job_id": job_id,
                    "status": extraction.status,
                    "result_count": result_count,
                    "validation_diagnostic_count": len(extraction.diagnostics),
                })
            else:
                result["empty"] += 1
                self._diagnostic("memory_promotion_no_candidates", episode.memory_id, {
                    "job_id": job_id,
                    "status": extraction.status,
                    "validation_diagnostic_count": len(extraction.diagnostics),
                })
        return result

    def _episode_time(self, episode: MemoryRecord) -> str:
        times = self.store.episode_event_occurrence_times(
            episode.memory_id,
            scope_id=episode.scope_id,
            role_id=self.role_id,
        )
        if not times:
            return episode.created_at
        return min(times, key=lambda value: datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())

    def _build_output(self, episode: MemoryRecord, candidate: Any, occurred_at: str) -> tuple[MemoryRecord, FactRecord]:
        predicate = candidate.predicate or "stated"
        subject = display_subject(candidate.subject, episode.entity_ids)  # desktop K55
        object_value = candidate.object_value if candidate.object_value is not None else candidate.content
        normalized_object = _normalized_fact_object(object_value)
        identity = {
            "scope_id": episode.scope_id,
            "role_id": self.role_id,
            "entity_ids": sorted(episode.entity_ids),
            "subject": subject,
            "predicate": predicate,
            "normalized_object": normalized_object,
            "episode_id": episode.memory_id,
        }
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        semantic_id = f"promoted_{key[:32]}"
        provenance = {
            "source_episode_ids": [episode.memory_id],
            "source_memory_ids": list(episode.provenance.get("source_memory_ids", ())) if isinstance(episode.provenance, dict) else [],
            "promotion_schema": "stella.memory-promotion/1",
            "extractor_model": self.model,
            "candidate_fingerprint": candidate.fingerprint,
        }
        record = MemoryRecord(
            memory_id=semantic_id,
            scope_id=episode.scope_id,
            content=candidate.content,
            layer=MemoryLayer.SEMANTIC,
            tier=MemoryTier.WARM,
            source="stella.episode_promotion",
            entity_ids=episode.entity_ids,
            created_at=utc_now(),
            updated_at=utc_now(),
            valid_at=occurred_at,
            importance=candidate.importance,
            confidence=candidate.confidence,
            lifecycle=Lifecycle.ACTIVE,
            metadata={
                # Desktop D24: a promoted fact keeps where its episode was said.
                **({"origins": episode.metadata.get("origins")} if episode.metadata.get("origins") else {}),
                "promotion": {
                    "source_episode_id": episode.memory_id,
                    "summary_kind": "deterministic_multi_event",
                    "key_hash": key,
                    "conflict": False,
                },
            },
            provenance=provenance,
            scope_kind=episode.scope_kind,
            role_id=self.role_id,
        )
        fact = FactRecord(
            fact_id=f"fact_{semantic_id}",
            memory_id=semantic_id,
            subject=subject,
            predicate=predicate,
            object_value=object_value,
            valid_from=occurred_at,
            confidence=candidate.confidence,
            provenance={**provenance, "memory_id": semantic_id},
        )
        return record, fact

    async def start(self) -> None:
        if not self.config.enabled or self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="stella-memory-promotion")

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
            try:
                await asyncio.to_thread(self.process_once)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error("stella_memory_promotion_loop_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
                self._diagnostic("memory_promotion_loop_failed", "worker", {"error_type": type(exc).__name__})
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(self.config.interval_seconds))
            except asyncio.TimeoutError:
                continue

    def _diagnostic(self, action: str, subject_id: str, detail: dict[str, object]) -> None:
        if self.diagnostic_sink is not None:
            try:
                self.diagnostic_sink(action, subject_id, detail)
            except Exception as exc:
                self.logger.warning("stella_memory_promotion_diagnostic_failed", extra={"error_type": type(exc).__name__})


def _normalize_timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


__all__ = ["MemoryPromotionWorker", "PromotionConfig"]
