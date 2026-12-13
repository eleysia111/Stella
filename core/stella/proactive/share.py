"""Structured local share-event sources owned by Stella.

The source is intentionally a file-backed feed rather than an LLM-generated
event. Applications can replace it with a calendar/news adapter implementing
the same protocol; every emitted item still has an explicit source and id.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from .events import ShareEvent, ShareEventSource
from .models import ProactiveTarget, parse_time


class ShareEventSourceError(RuntimeError):
    pass


@dataclass(frozen=True)
class JsonShareEventSource:
    path: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path).expanduser())

    def discover(self, target: ProactiveTarget, *, now: datetime) -> Sequence[ShareEvent]:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ShareEventSourceError("share_event_feed_invalid") from exc
        rows = payload.get("events") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ShareEventSourceError("share_event_feed_must_be_array")
        current = now.astimezone(timezone.utc)
        result: list[ShareEvent] = []
        for index, raw in enumerate(rows):
            if not isinstance(raw, dict):
                raise ShareEventSourceError(f"share_event[{index}]_must_be_object")
            try:
                event = _parse_event(raw)
                if not _matches(event, raw, target, current):
                    continue
                result.append(event)
            except (TypeError, ValueError, KeyError) as exc:
                raise ShareEventSourceError(f"share_event[{index}]_invalid") from exc
        return tuple(result)


def _parse_event(raw: dict[str, Any]) -> ShareEvent:
    event_id = str(raw["event_id"]).strip()
    title = str(raw["title"]).strip()
    details = str(raw["details"]).strip()
    source = str(raw.get("source", "stella.feed")).strip()
    occurred_at = str(raw.get("occurred_at", "")).strip()
    expires_at = raw.get("expires_at")
    # Undated feed entries could otherwise become "today" again on every restart.
    parse_time(occurred_at, "occurred_at")
    if expires_at is not None:
        expires_at = str(expires_at).strip()
        parse_time(expires_at, "expires_at")
    return ShareEvent(title, details, source, str(raw.get("url", "")), event_id, occurred_at, expires_at,
                      float(raw.get("share_value", 0.0)), str(raw.get("tier_floor", "acquaintance")), float(raw.get("mood_delta", 0.0)))


def _matches(event: ShareEvent, raw: dict[str, Any], target: ProactiveTarget, now: datetime) -> bool:
    entities = raw.get("target_entity_ids", raw.get("entity_ids", ()))
    scopes = raw.get("target_scope_ids", raw.get("scope_ids", ()))
    if isinstance(entities, str):
        entities = (entities,)
    if isinstance(scopes, str):
        scopes = (scopes,)
    if entities and target.entity_id not in set(str(item) for item in entities):
        return False
    if scopes and target.scope_id not in set(str(item) for item in scopes):
        return False
    if event.occurred_at and parse_time(event.occurred_at) > now:
        return False
    if event.expires_at and parse_time(event.expires_at) <= now:
        return False
    return True


__all__ = ["JsonShareEventSource", "ShareEventSourceError"]
