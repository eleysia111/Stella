"""Small send-side continuity checks for proactive conversation turns."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from .models import CandidateKind, ProactiveEvent, parse_time


# These patterns intentionally cover only advice categories that can become
# stale when a new world/share event arrives. They are not a general semantic
# duplicate detector: a new share may still reuse the conversation topic.
_ADVICE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "rest_when_tired",
        re.compile(r"(?:累|困|疲|乏|撑不住|没精神).{0,12}(?:休息|歇|放松|停一下|缓一会|睡一会)"),
    ),
    (
        "screen_break",
        re.compile(r"(?:别|不要|少|先别).{0,12}(?:一直|总是|不停|盯着|看着|刷着).{0,12}(?:屏幕|电脑|手机)"),
    ),
    (
        "work_pressure",
        re.compile(r"(?:别|不要|不用|没必要).{0,12}(?:把自己逼|太拼|太累|太紧|硬撑|撑太久)"),
    ),
    (
        "food_reminder",
        re.compile(r"(?:别|不要|记得|先).{0,8}(?:饿着|饿肚子|吃饭|吃点东西|挨饿)"),
    ),
    (
        "sleep_reminder",
        re.compile(r"(?:别|不要|早点|记得).{0,8}(?:熬夜|晚睡|睡觉|休息)"),
    ),
)

_HISTORY_HEADER = re.compile(r"^\s*\[[^\]]*\brole=(user|assistant)\]\s?(.*)\s*$")
_PLAIN_ROLE_LINE = re.compile(r"^\s*(user|assistant)\s*:\s*(.*)\s*$", re.IGNORECASE)
_RECENT_WINDOW = timedelta(hours=24)


def _normalize(value: str) -> str:
    value = re.sub(r"\[(?:sticker|sticker_query|draw_sticker|表情)\s*[:：][^\]]*\]", "", value, flags=re.IGNORECASE)
    return re.sub(r"[\s，。！？、,.!?：:；;（）()「」『』“”\"'…~～]+", "", value).casefold()


def _assistant_history(context: str, *, now: datetime, limit: int = 8) -> tuple[str, ...]:
    """Read recent, timestamped assistant blocks from rendered history."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current_time = now.astimezone(timezone.utc)
    blocks: list[str] = []
    role = ""
    current: list[str] = []
    occurred_at: datetime | None = None

    def flush() -> None:
        if role == "assistant" and occurred_at is not None and current:
            age = current_time - occurred_at
            if age < timedelta(0) or age > _RECENT_WINDOW:
                return
            value = "\n".join(item for item in current if item.strip()).strip()
            if value:
                blocks.append(value)

    for line in str(context or "").splitlines():
        header = _HISTORY_HEADER.match(line)
        if header:
            flush()
            role = header.group(1).casefold()
            timestamp = re.search(r"\bat=([^\s\]]+)", line)
            try:
                occurred_at = parse_time(timestamp.group(1), "history_timestamp") if timestamp else None
            except ValueError:
                occurred_at = None
            current = [header.group(2)] if header.group(2).strip() else []
            continue
        plain = _PLAIN_ROLE_LINE.match(line)
        if plain:
            flush()
            role = plain.group(1).casefold()
            occurred_at = None
            current = [plain.group(2)] if plain.group(2).strip() else []
            continue
        if line.lstrip().startswith("["):
            flush()
            role, current, occurred_at = "", [], None
            continue
        if role:
            current.append(line)
    flush()
    return tuple(blocks[-limit:])


def _advice_categories(value: str) -> frozenset[str]:
    normalized = _normalize(value)
    return frozenset(name for name, pattern in _ADVICE_PATTERNS if pattern.search(normalized))


def repeated_recent_advice(event: ProactiveEvent, reply_text: str, context: str, *, now: datetime) -> str | None:
    """Return a stable reason when a share repeats a recent assistant suggestion."""
    if event.kind is not CandidateKind.SHARE_EVENT:
        return None
    categories = _advice_categories(reply_text)
    if not categories:
        return None
    for previous in _assistant_history(context, now=now):
        if categories & _advice_categories(previous):
            return "repeated_recent_advice"
    return None

