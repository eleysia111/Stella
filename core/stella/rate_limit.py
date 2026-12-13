"""Desktop K41: one model cooldown shared by every background task, and a staggered start.

On launch, memory extraction, consolidation, mood expression and proactive messages all
asked the model at once and the upstream router answered 429. Two rules fix that:

- **Stagger**: after the service starts, the first background request of each kind waits
  for its own slot (``STARTUP_SLOTS`` × ``spacing``), so they do not leave together.
- **Shared cooldown**: any 429 (a chat reply's included) opens one cooldown for the whole
  process — ``Retry-After`` when the upstream gives it, otherwise exponential backoff.
  Background requests wait it out (up to ``max_wait``) before sending; chat replies are
  never held by it.

Only codes and seconds are logged, never prompts or keys.
"""
from __future__ import annotations

import logging
import threading
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from typing import Callable

LOGGER = logging.getLogger("stella.rate_limit")

# Requests that may wait: the user is not watching any of them.
BACKGROUND_PURPOSES = frozenset({"memory_extraction", "belief_extraction", "consolidation_narrative",
                                 "mood_expression", "proactive",
                                 # Desktop K49: a thought about something she read (D27 §3).
                                 "surfing_thought"})
# Order in which the first request of each background kind may leave after start.
STARTUP_SLOTS = {"memory_extraction": 0, "belief_extraction": 1, "consolidation_narrative": 2,
                 "mood_expression": 3, "proactive": 4, "surfing_thought": 5}
STARTUP_SPACING_SECONDS = 6.0
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_CAP_SECONDS = 300.0
MAX_WAIT_SECONDS = 60.0


class ModelCooldownActive(RuntimeError):
    """Raised for a background request whose wait would exceed ``max_wait``; reads as a 429."""

    def __init__(self) -> None:
        super().__init__("llm_http_429")
        self.retryable = True


def retry_after_seconds(value: object, *, now: Callable[[], datetime] | None = None) -> float | None:
    """``Retry-After`` as seconds (delta or HTTP date); None when absent or unreadable."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when - (now() if now else datetime.now(timezone.utc))).total_seconds()
    if seconds != seconds:  # NaN
        return None
    return max(0.0, min(seconds, BACKOFF_CAP_SECONDS))


class ModelCooldown:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
                 spacing: float = STARTUP_SPACING_SECONDS, max_wait: float = MAX_WAIT_SECONDS) -> None:
        self.clock = clock
        self.sleep = sleep
        self.spacing = float(spacing)
        self.max_wait = float(max_wait)
        self._lock = threading.Lock()
        self._until = 0.0
        self._strikes = 0
        self._started_at: float | None = None
        self._released: set[str] = set()

    def mark_started(self) -> None:
        """Called when the service starts: background kinds take their slots from now."""
        with self._lock:
            self._started_at = self.clock()
            self._released.clear()

    def reset(self) -> None:
        """Forget every cooldown and start slot (tests; a fresh process starts this way)."""
        with self._lock:
            self._until = 0.0
            self._strikes = 0
            self._started_at = None
            self._released.clear()

    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._until - self.clock())

    def note_rate_limited(self, retry_after: float | None = None) -> float:
        """Open (or extend) the shared cooldown; returns its length in seconds."""
        with self._lock:
            self._strikes += 1
            if retry_after is None:
                delay = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * (2 ** min(self._strikes - 1, 16)))
            else:
                delay = max(1.0, retry_after)
            self._until = max(self._until, self.clock() + delay)
            remaining = self._until - self.clock()
        LOGGER.warning("stella_llm_cooldown_started cooldown_seconds=%d source=%s", int(round(remaining)),
                       "retry_after" if retry_after is not None else "backoff",
                       extra={"cooldown_seconds": int(round(remaining)),
                              "source": "retry_after" if retry_after is not None else "backoff"})
        return remaining

    def note_success(self) -> None:
        with self._lock:
            self._strikes = 0

    def before_request(self, purpose: str) -> None:
        """Hold a background request for its start slot and for the shared cooldown."""
        if purpose not in BACKGROUND_PURPOSES:
            return
        with self._lock:
            slot_wait = 0.0
            if self._started_at is not None and purpose not in self._released:
                slot_wait = self._started_at + STARTUP_SLOTS.get(purpose, 0) * self.spacing - self.clock()
                self._released.add(purpose)
            cooldown_wait = self._until - self.clock()
        wait = max(0.0, slot_wait, cooldown_wait)
        if wait <= 0:
            return
        if cooldown_wait > self.max_wait:
            LOGGER.info("stella_llm_cooldown_deferred step=%s wait_seconds=%d", purpose, int(round(cooldown_wait)),
                        extra={"step": purpose, "wait_seconds": int(round(cooldown_wait))})
            raise ModelCooldownActive()
        if cooldown_wait > 0:
            LOGGER.info("stella_llm_cooldown_waited step=%s wait_seconds=%d", purpose, int(round(wait)),
                        extra={"step": purpose, "wait_seconds": int(round(wait))})
        self.sleep(wait)


SHARED_COOLDOWN = ModelCooldown()


def is_rate_limited(error: BaseException) -> bool:
    """True when the failure (or its cause chain) is a model 429."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ModelCooldownActive) or getattr(current, "code", None) == 429:
            return True
        if str(current).strip().casefold() in {"llm_http_429", "provider_http_429"}:
            return True
        current = current.__cause__ or current.__context__
    return False


__all__ = ["BACKGROUND_PURPOSES", "SHARED_COOLDOWN", "STARTUP_SLOTS", "ModelCooldown", "ModelCooldownActive",
           "is_rate_limited", "retry_after_seconds"]
