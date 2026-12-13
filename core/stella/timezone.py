from __future__ import annotations

from datetime import timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


# Fixed-offset fallbacks cover the deployment defaults without making tzdata a
# hard dependency.  ZoneInfo is still preferred whenever the host provides it.
_FIXED_OFFSETS = {
    "UTC": 0,
    "Etc/UTC": 0,
    "Asia/Shanghai": 8 * 60,
    "Asia/Taipei": 8 * 60,
    "Asia/Tokyo": 9 * 60,
    "Asia/Seoul": 9 * 60,
    "Asia/Singapore": 8 * 60,
}


def get_timezone(name: str) -> tzinfo:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("timezone name must be non-empty")
    return _resolve(name.strip())


@lru_cache(maxsize=64)
def _resolve(normalized: str) -> tzinfo:
    # Without tzdata every ZoneInfo lookup searches the filesystem again before
    # failing (about 1 ms on Windows); the result is immutable, so resolve once.
    # Unknown names raise and are not cached.
    try:
        return ZoneInfo(normalized)
    except ZoneInfoNotFoundError:
        minutes = _FIXED_OFFSETS.get(normalized)
        if minutes is None:
            raise ValueError(f"unknown timezone without tzdata: {normalized}")
        return timezone(timedelta(minutes=minutes), name=normalized)
