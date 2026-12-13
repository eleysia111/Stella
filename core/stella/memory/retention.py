"""Daily, query-independent dormancy evaluation for episodic memories."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from typing import Any, Callable

from .store import MemoryStore
from .models import utc_now


@dataclass(frozen=True)
class RetentionConfig:
    enabled: bool = True
    interval_seconds: float = 86_400.0
    batch_size: int = 1_000

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be boolean")
        if not math.isfinite(float(self.interval_seconds)) or self.interval_seconds < 60:
            raise ValueError("interval_seconds must be at least 60")
        if type(self.batch_size) is not int or not 1 <= self.batch_size <= 10_000:
            raise ValueError("batch_size must be between 1 and 10000")


class RetentionWorker:
    def __init__(
        self,
        store: MemoryStore,
        *,
        config: RetentionConfig | None = None,
        diagnostic_sink: Callable[[str, str, dict[str, object]], None] | None = None,
    ) -> None:
        self.store = store
        self.config = config or RetentionConfig()
        self.diagnostic_sink = diagnostic_sink
        self.logger = logging.getLogger("stella.memory.retention")
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[Any] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._stop_event is not None and not self._stop_event.is_set()

    def process_once(self, *, now: str | None = None) -> dict[str, int]:
        result = self.store.evaluate_retention(now=now, limit=self.config.batch_size)
        if result["evaluated"]:
            self._diagnostic("memory_retention_evaluated", "daily", result)
        return result

    async def start(self) -> None:
        if not self.config.enabled or self.running:
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="stella-memory-retention")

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
                self.logger.error("stella_memory_retention_failed", extra={"error_type": type(exc).__name__}, exc_info=True)
                self._diagnostic("memory_retention_failed", "worker", {"error_type": type(exc).__name__})
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=float(self.config.interval_seconds))
            except asyncio.TimeoutError:
                continue

    def _diagnostic(self, action: str, subject_id: str, detail: dict[str, object]) -> None:
        if self.diagnostic_sink is not None:
            try:
                self.diagnostic_sink(action, subject_id, detail)
            except Exception as exc:
                self.logger.warning("stella_memory_retention_diagnostic_failed", extra={"error_type": type(exc).__name__})


__all__ = ["RetentionConfig", "RetentionWorker"]
