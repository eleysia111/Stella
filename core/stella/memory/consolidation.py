"""Durable, restart-safe memory consolidation worker."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .models import Lifecycle, MemoryLayer, MemoryTier, utc_now
from .narrative import ConsolidationNarrativeGenerator
from .pipeline import MemoryPipeline


@dataclass(frozen=True)
class ConsolidationConfig:
    interval_seconds: float = 60.0
    min_age_seconds: int = 300
    batch_size: int = 20
    max_attempts: int = 3
    retry_delay_seconds: int = 60
    lease_seconds: int = 300
    summary_max_chars: int = 600
    cluster_window_seconds: int = 86_400
    # Desktop K37: episodes without a micro-story get one in idle passes, a few at a time.
    narrative_backfill_per_pass: int = 2
    narrative_backfill_max_attempts: int = 3
    narrative_backfill_rate_limit_seconds: int = 600

    def __post_init__(self) -> None:
        if not math.isfinite(float(self.interval_seconds)) or float(self.interval_seconds) < 0:
            raise ValueError("interval_seconds must be finite and non-negative")
        for name in ("min_age_seconds", "retry_delay_seconds", "lease_seconds", "cluster_window_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        if not 60 <= self.cluster_window_seconds <= 2_592_000:
            raise ValueError("cluster_window_seconds must be between 60 seconds and 30 days")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 1_000:
            raise ValueError("batch_size must be between 1 and 1000")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 20:
            raise ValueError("max_attempts must be between 1 and 20")
        if type(self.lease_seconds) is not int or self.lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        if type(self.summary_max_chars) is not int or not 80 <= self.summary_max_chars <= 4_000:
            raise ValueError("summary_max_chars must be between 80 and 4000")
        if type(self.narrative_backfill_per_pass) is not int or not 0 <= self.narrative_backfill_per_pass <= 20:
            raise ValueError("narrative_backfill_per_pass must be between 0 and 20")
        if type(self.narrative_backfill_max_attempts) is not int or not 1 <= self.narrative_backfill_max_attempts <= 10:
            raise ValueError("narrative_backfill_max_attempts must be between 1 and 10")
        if type(self.narrative_backfill_rate_limit_seconds) is not int or self.narrative_backfill_rate_limit_seconds < 1:
            raise ValueError("narrative_backfill_rate_limit_seconds must be positive")


# Provider codes that mean "too many requests": the backfill pauses instead of using up attempts.
RATE_LIMIT_CODES = frozenset({"llm_http_429"})
# Desktop K47: the provider refused the key or the request (a relay's 403 included). Retrying
# right away only burns tries, so the backfill pauses like for a 429, without counting a try.
# Unlike a 429 this does NOT open K41's shared cooldown: chat replies and other background
# work are not throttled by it; only this worker's backfill waits.
AUTH_REFUSED_CODES = frozenset({"llm_http_401", "llm_http_403"})
# Consecutive 401/403 outcomes after which a ``memory_narrative_backfill_paused`` diagnostic is kept.
AUTH_REFUSED_DIAGNOSTIC_AFTER = 3


class ConsolidationWorker:
    """Process SQLite-backed consolidation jobs without losing restart state."""

    def __init__(
        self,
        pipeline: MemoryPipeline,
        *,
        config: ConsolidationConfig | None = None,
        diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None,
        narrative_generator: ConsolidationNarrativeGenerator | None = None,
        backfill_only: bool = False,
    ) -> None:
        self.pipeline = pipeline
        self.store = pipeline.store
        self.config = config or ConsolidationConfig()
        self.diagnostic_sink = diagnostic_sink
        self.narrative_generator = narrative_generator
        self.logger = logging.getLogger("stella.memory.consolidation")
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[Any] | None = None
        self._backfill_resume_at: str | None = None
        # Desktop K44: without the WeChat channel only the micro-story backfill runs.
        self.backfill_only = backfill_only
        #: How many micro-stories this worker's backfill is generating right now (0 or 1).
        self.backfill_running = 0
        #: Desktop K47: the episode being generated right now, if any.
        self.backfill_running_id: str | None = None
        self._auth_refusals = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._stop_event is not None and not self._stop_event.is_set()

    def process_once(self, *, now: str | None = None) -> dict[str, int]:
        """Run one bounded pass synchronously; safe for tests and supervisors."""
        current = _normalize_timestamp(now or utc_now())
        self.store.enqueue_missing_consolidation_jobs(max_items=self.config.batch_size)
        jobs = self.store.claim_consolidation_jobs(limit=self.config.batch_size, now=current, lease_seconds=self.config.lease_seconds)
        result = {"claimed": len(jobs), "consolidated": 0, "deferred": 0, "failed": 0, "retried": 0, "skipped": 0}
        for job in jobs:
            memory_id = str(job["memory_id"])
            job_id = str(job["job_id"])
            try:
                record = self.store.get(memory_id)
                if (record is None or record.lifecycle is not Lifecycle.ACTIVE or record.layer is not MemoryLayer.EVENT
                        or record.tier is not MemoryTier.HOT or record.metadata.get("consolidation_excluded")):
                    self.store.finish_consolidation_job(job_id, success=True)
                    result["skipped"] += 1
                    self._diagnostic("memory_consolidation_skipped", memory_id, {"job_id": job_id, "reason": "source_not_eligible"})
                    continue
                ready_at = _shift_timestamp(record.updated_at, self.config.min_age_seconds)
                if ready_at > current:
                    self.store.defer_consolidation_job(job_id, available_at=ready_at)
                    result["deferred"] += 1
                    self._diagnostic("memory_consolidation_deferred", memory_id, {"job_id": job_id, "available_at": ready_at})
                    continue
                summary = self.pipeline.consolidate_event(
                    memory_id,
                    job_id=job_id,
                    summary_max_chars=self.config.summary_max_chars,
                    eligible_before=_shift_timestamp(current, -self.config.min_age_seconds),
                    max_sources=self.config.batch_size,
                    window_seconds=self.config.cluster_window_seconds,
                    narrative_generator=self.narrative_generator,
                )
                self.store.finish_consolidation_job(job_id, success=True)
                result["consolidated"] += 1
                self.logger.info("stella_memory_consolidated", extra={"memory_id": memory_id, "summary_memory_id": summary.memory_id, "job_id": job_id})
                self._diagnostic("memory_consolidation", memory_id, {"status": "completed", "job_id": job_id, "summary_memory_id": summary.memory_id, "source_count": summary.metadata.get("consolidation", {}).get("source_count", 1)})
                consolidation = summary.metadata.get("consolidation", {})
                if isinstance(consolidation, dict) and "narrative_kind" in consolidation:
                    self._diagnostic("memory_episode_narrative", memory_id, {
                        "job_id": job_id,
                        "summary_memory_id": summary.memory_id,
                        "status": str(consolidation.get("narrative_status", "unavailable")),
                        "kind": str(consolidation.get("narrative_kind", "unavailable")),
                        "timeout_seconds": _safe_nonnegative_float(consolidation.get("narrative_timeout_seconds")),
                        # Desktop K37 (K35 format): a fixed code saying why the story is missing.
                        **({"reason": str(consolidation["narrative_reason"])} if consolidation.get("narrative_reason") else {}),
                    })
            except Exception as exc:
                attempts = int(job.get("attempts") or 0)
                from ..proactive.failures import error_site, safe_error_code
                # v1.1.6 K27: a fixed code and the failing function (a bare RuntimeError said nothing).
                detail = {"job_id": job_id, "attempts": attempts, "error_type": type(exc).__name__,
                          "error_code": safe_error_code(exc), "error_site": error_site(exc)}
                if attempts < self.config.max_attempts:
                    retry_at = _shift_timestamp(current, self.config.retry_delay_seconds)
                    self.store.defer_consolidation_job(job_id, available_at=retry_at, error=type(exc).__name__)
                    result["retried"] += 1
                    detail["status"] = "retrying"
                    detail["retry_at"] = retry_at
                else:
                    self.store.finish_consolidation_job(job_id, success=False, error=type(exc).__name__)
                    result["failed"] += 1
                    detail["status"] = "failed"
                self.logger.error("stella_memory_consolidation_failed", extra={"memory_id": memory_id, **detail, "step": detail["error_site"]}, exc_info=True)
                self._diagnostic("memory_consolidation_failed", memory_id, detail)
        return result

    def backfill_narratives(self, *, now: str | None = None) -> dict[str, int]:
        """Desktop K37: give episodes without a micro-story one, at most a few per pass.

        Progress lives in each episode's metadata (a generated story is final; failed tries
        are counted), so the backfill can stop at any point and continues where it was.
        Provider 429 pauses it for ``narrative_backfill_rate_limit_seconds`` without
        counting a try; so do 401 / 403 (Desktop K47), which also keep a paused diagnostic
        once they repeat. A busy generator (a chat-time call still running) ends the pass.
        """
        result = {"attempted": 0, "generated": 0, "failed": 0, "rate_limited": 0}
        generator = self.narrative_generator
        if generator is None or self.config.narrative_backfill_per_pass == 0:
            return result
        current = _normalize_timestamp(now or utc_now())
        if self._backfill_resume_at is not None and current < self._backfill_resume_at:
            return result
        self._backfill_resume_at = None
        if not generator.ready():
            return result  # Desktop K44: no chat model configured: no try is spent
        episodes = self.store.list_narrative_backfill(limit=self.config.narrative_backfill_per_pass,
                                                      max_attempts=self.config.narrative_backfill_max_attempts)
        for episode in episodes:
            consolidation = episode.metadata.get("consolidation")
            attempts = int((consolidation or {}).get("narrative_backfill_attempts") or 0) if isinstance(consolidation, dict) else 0
            self.backfill_running, self.backfill_running_id = 1, episode.memory_id
            try:
                outcome = generator.generate(episode.content)
            finally:
                self.backfill_running, self.backfill_running_id = 0, None
            if outcome.status == "busy":
                break
            result["attempted"] += 1
            if outcome.reason in RATE_LIMIT_CODES:
                self._backfill_resume_at = _shift_timestamp(current, self.config.narrative_backfill_rate_limit_seconds)
                result["rate_limited"] += 1
                self._diagnostic("memory_narrative_backfill", episode.memory_id, {
                    "status": "rate_limited", "reason": outcome.reason, "attempts": attempts,
                    "retry_at": self._backfill_resume_at})
                break
            if outcome.reason in AUTH_REFUSED_CODES:
                self._backfill_resume_at = _shift_timestamp(current, self.config.narrative_backfill_rate_limit_seconds)
                self._auth_refusals += 1
                result["paused"] = result.get("paused", 0) + 1
                self._diagnostic("memory_narrative_backfill", episode.memory_id, {
                    "status": "paused", "reason": outcome.reason, "attempts": attempts,
                    "retry_at": self._backfill_resume_at})
                if self._auth_refusals == AUTH_REFUSED_DIAGNOSTIC_AFTER:
                    self._diagnostic("memory_narrative_backfill_paused", "worker", {
                        "reason": outcome.reason, "consecutive": self._auth_refusals,
                        "retry_at": self._backfill_resume_at})
                break
            self._auth_refusals = 0
            values: dict[str, Any] = {
                "narrative": outcome.narrative, "narrative_kind": outcome.kind, "narrative_status": outcome.status,
                "narrative_timeout_seconds": outcome.timeout_seconds, "narrative_backfilled_at": current,
                "narrative_backfill_attempts": attempts + 1,
            }
            if outcome.reason:
                values["narrative_reason"] = outcome.reason
            if not self.store.set_episode_narrative(episode.memory_id, values):
                continue
            result["generated" if outcome.status == "generated" else "failed"] += 1
            self._diagnostic("memory_narrative_backfill", episode.memory_id, {
                "status": outcome.status, "reason": outcome.reason, "attempts": attempts + 1})
        return result

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="stella-memory-consolidation")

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
                processed = {} if self.backfill_only else await asyncio.to_thread(self.process_once)
                if not processed.get("claimed") and not self._stop_event.is_set():
                    # Desktop K37: only idle passes backfill, so new episodes come first.
                    await asyncio.to_thread(self.backfill_narratives)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error("stella_memory_consolidation_loop_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
                self._diagnostic("memory_consolidation_loop_failed", "worker", {"error_type": type(exc).__name__})
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=max(0.01, float(self.config.interval_seconds)))
            except asyncio.TimeoutError:
                continue

    def _diagnostic(self, action: str, subject_id: str, detail: dict[str, object]) -> None:
        if self.diagnostic_sink is not None:
            self.diagnostic_sink(action, subject_id, detail)


def _normalize_timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _shift_timestamp(value: str, seconds: int) -> str:
    parsed = datetime.fromisoformat(_normalize_timestamp(value).replace("Z", "+00:00"))
    return (parsed + timedelta(seconds=seconds)).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_nonnegative_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) and parsed >= 0 else 0.0


__all__ = ["ConsolidationConfig", "ConsolidationWorker"]
