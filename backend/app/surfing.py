"""D27 (K49, K51): a role's surfing settings, stored as a desktop document (kind ``surfing``).

Nothing is written to the thought pool or shared until ``enabled`` is true; K51's
``PATCH /v1/roles/{role_id}/surfing`` turns it on. A missing or
unreadable document means everything is off. ``sources.bilibili`` is K50's (§6.2).
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger("stella_desktop_api")

KIND, SCOPE = "surfing", "desktop"
DEFAULT_DAILY_SHARE_LIMIT = 2
MAX_DAILY_SHARE_LIMIT = 5
DEFAULT_DAILY_READ_LIMIT = 5
MAX_DAILY_READ_LIMIT = 10
MAX_ZONES = 5
MAX_UP_UIDS = 20
BILIBILI_KEYS = frozenset({"enabled", "zones", "up_uids", "daily_read_limit", "watch_frames", "native_video",
                           "native_video_daily_limit", "watch"})
# D28 §11.7 (K69): how she watches a video, on WeChat and when browsing. ``(default, low, high)``;
# ``max_height`` is one of ``WATCH_HEIGHTS`` and ``frame_count`` is 0 (automatic) or 4–16.
WATCH_HEIGHTS = (360, 480, 720)
WATCH_RANGES = {"max_height": (360, 360, 720), "max_download_mb": (48, 12, 200), "fetch_seconds": (120, 30, 600),
                "max_minutes": (10, 1, 60), "frame_count": (0, 4, 16), "model_timeout_seconds": (240, 60, 600)}
WATCH_DEFAULTS = {key: spec[0] for key, spec in WATCH_RANGES.items()}
DEFAULT_NATIVE_DAILY_LIMIT = 3
MAX_NATIVE_DAILY_LIMIT = 10
BILIBILI_READ_ONLY = frozenset({"login_state", "logged_in_at", "paused_until", "pause_reason"})


def _zones(value: Any) -> bool:
    return (isinstance(value, list) and len(value) <= MAX_ZONES
            and all(type(item) is int and 0 < item < 100000 for item in value))


def _uids(value: Any) -> bool:
    return (isinstance(value, list) and len(value) <= MAX_UP_UIDS
            and all(isinstance(item, str) and item.isascii() and item.isdigit() and 1 <= len(item) <= 20
                    for item in value))


def _watch_value_ok(key: str, item: Any) -> bool:
    if type(item) is not int:
        return False
    if key == "max_height":
        return item in WATCH_HEIGHTS
    _default, low, high = WATCH_RANGES[key]
    return low <= item <= high or (key == "frame_count" and item == 0)


def _watch(value: Any) -> dict[str, Any]:
    """§11.7: every key present; a missing or invalid one takes its default (no migration)."""
    value = value if isinstance(value, dict) else {}
    return {key: value[key] if _watch_value_ok(key, value.get(key)) else default
            for key, default in WATCH_DEFAULTS.items()}


def _bilibili(value: Any) -> dict[str, Any]:
    value = value if isinstance(value, dict) else {}
    limit = value.get("daily_read_limit")
    native = value.get("native_video_daily_limit")
    return {"enabled": value.get("enabled") is True,
            "zones": list(dict.fromkeys(value["zones"])) if _zones(value.get("zones")) else [],
            "up_uids": list(dict.fromkeys(value["up_uids"])) if _uids(value.get("up_uids")) else [],
            "daily_read_limit": limit if type(limit) is int and 1 <= limit <= MAX_DAILY_READ_LIMIT
            else DEFAULT_DAILY_READ_LIMIT,
            # D28 §6 / §10.3: download and look at the picture. On by default; it alone decides
            # whether a video link sent on WeChat is watched (not ``enabled``, not the login).
            "watch_frames": value.get("watch_frames", True) is not False,
            # D28 §4.2 / §6 (K59): the whole video for her own browsing; off by default.
            "native_video": value.get("native_video") is True,
            "native_video_daily_limit": native if type(native) is int and 0 <= native <= MAX_NATIVE_DAILY_LIMIT
            else DEFAULT_NATIVE_DAILY_LIMIT,
            "watch": _watch(value.get("watch"))}


def document_id(role_id: str) -> str:
    return f"surfing:{role_id}"


def normalize(value: Any) -> dict[str, Any]:
    """The stored document with defaults filled in; unknown or ill-typed values fall back."""
    value = value if isinstance(value, dict) else {}
    limit = value.get("daily_share_limit")
    sources = value.get("sources") if isinstance(value.get("sources"), dict) else {}
    user_shared = sources.get("user_shared") if isinstance(sources.get("user_shared"), dict) else {}
    return {
        "enabled": value.get("enabled") is True,
        "daily_share_limit": limit if type(limit) is int and 0 <= limit <= MAX_DAILY_SHARE_LIMIT
        else DEFAULT_DAILY_SHARE_LIMIT,
        "sources": {"user_shared": {"enabled": user_shared.get("enabled", True) is not False},
                    "bilibili": _bilibili(sources.get("bilibili"))},
    }


def load(desktop, role_id: str) -> dict[str, Any]:
    """Worker thread. Missing document → defaults (off)."""
    try:
        value = desktop.get(KIND, SCOPE, document_id(role_id), role_id=role_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        value = {}
    return normalize(value)


class SettingsInvalid(ValueError):
    """A PATCH body that breaks §5; ``field`` names where (never the value)."""

    def __init__(self, field: str, reason: str | None = None) -> None:
        super().__init__(field)
        self.field = field
        self.reason = reason


TOP_LEVEL = frozenset({"enabled", "daily_share_limit", "sources"})
READ_ONLY = frozenset({"thought_counts"})
SOURCE_KEYS = frozenset({"user_shared", "bilibili"})


def apply_patch(current: dict[str, Any], body: Any, native_ready=lambda: False) -> dict[str, Any]:
    """D27 §5 PATCH: only the fields sent change. Raises ``SettingsInvalid``."""
    if not isinstance(body, dict):
        raise SettingsInvalid("body")
    for key in body:
        if key in READ_ONLY or key not in TOP_LEVEL:
            raise SettingsInvalid(str(key)[:64])
    value = normalize(current)
    if "enabled" in body:
        if type(body["enabled"]) is not bool:
            raise SettingsInvalid("enabled")
        value["enabled"] = body["enabled"]
    if "daily_share_limit" in body:
        limit = body["daily_share_limit"]
        if type(limit) is not int or not 0 <= limit <= MAX_DAILY_SHARE_LIMIT:
            raise SettingsInvalid("daily_share_limit")
        value["daily_share_limit"] = limit
    if "sources" in body:
        sources = body["sources"]
        if not isinstance(sources, dict):
            raise SettingsInvalid("sources")
        for name, patch in sources.items():
            if name not in SOURCE_KEYS:
                raise SettingsInvalid(f"sources.{str(name)[:32]}")
            if not isinstance(patch, dict):
                raise SettingsInvalid(f"sources.{name}")
            allowed = BILIBILI_KEYS if name == "bilibili" else {"enabled"}
            for key in patch:
                if key not in allowed:
                    raise SettingsInvalid(f"sources.{name}.{str(key)[:32]}")
            if "enabled" in patch and type(patch["enabled"]) is not bool:
                raise SettingsInvalid(f"sources.{name}.enabled")
            if "watch_frames" in patch and type(patch["watch_frames"]) is not bool:
                raise SettingsInvalid("sources.bilibili.watch_frames")
            if "native_video" in patch and type(patch["native_video"]) is not bool:
                raise SettingsInvalid("sources.bilibili.native_video")
            if "native_video_daily_limit" in patch and not (
                    type(patch["native_video_daily_limit"]) is int
                    and 0 <= patch["native_video_daily_limit"] <= MAX_NATIVE_DAILY_LIMIT):
                raise SettingsInvalid("sources.bilibili.native_video_daily_limit")
            if patch.get("native_video") is True and not native_ready() \
                    and value["sources"][name].get("native_video") is not True:
                raise SettingsInvalid("sources.bilibili.native_video", reason="video_input_test_required")
            if "zones" in patch and not _zones(patch["zones"]):
                raise SettingsInvalid("sources.bilibili.zones")
            if "up_uids" in patch and not _uids(patch["up_uids"]):
                raise SettingsInvalid("sources.bilibili.up_uids")
            if "daily_read_limit" in patch and not (
                    type(patch["daily_read_limit"]) is int and 1 <= patch["daily_read_limit"] <= MAX_DAILY_READ_LIMIT):
                raise SettingsInvalid("sources.bilibili.daily_read_limit")
            if "watch" in patch:
                watch = patch["watch"]
                if not isinstance(watch, dict):
                    raise SettingsInvalid("sources.bilibili.watch")
                for key, item in watch.items():
                    if key not in WATCH_DEFAULTS:
                        raise SettingsInvalid(f"sources.bilibili.watch.{str(key)[:32]}")
                    if not _watch_value_ok(key, item):
                        raise SettingsInvalid(f"sources.bilibili.watch.{key}")
                # Partial: only the keys sent change.
                patch = {**patch, "watch": {**value["sources"][name].get("watch", {}), **watch}}
            value["sources"][name].update(patch)
            value["sources"][name] = (_bilibili(value["sources"][name]) if name == "bilibili"
                                      else value["sources"][name])
    return value


def save(desktop, role_id: str, value: dict[str, Any]) -> None:
    desktop.upsert(KIND, SCOPE, normalize(value), item_id=document_id(role_id), role_id=role_id)


def _pool(runtime):
    from stella.surfing.pool import ThoughtPool
    return ThoughtPool(runtime.store)


def view(desktop, runtime, role_id: str, machine: dict[str, Any] | None = None,
         native_ready: bool = False) -> dict[str, Any]:
    """Worker thread. §5 GET body; ``machine`` is the machine-wide Bilibili state (§6.2);
    ``native_ready``: the video input test passed for the active provider (D28 §4.2)."""
    value = load(desktop, role_id)
    value["sources"]["bilibili"].update(machine or {"login_state": "anonymous", "logged_in_at": None,
                                                    "paused_until": None, "pause_reason": None})
    value["sources"]["bilibili"]["native_video_ready"] = bool(value["sources"]["bilibili"]["native_video"]
                                                             and native_ready)
    return {**value, "thought_counts": _pool(runtime).counts(role_id)}


def update(desktop, runtime, role_id: str, body: Any, machine: dict[str, Any] | None = None,
           native_ready: bool = False) -> dict[str, Any]:
    """Worker thread. Validate, store, return the §5 GET body. Takes effect at the next use (no restart)."""
    value = apply_patch(load(desktop, role_id), body, lambda: native_ready)
    save(desktop, role_id, value)
    logger.info("surfing_settings_updated role_id=%s enabled=%s", role_id, value["enabled"],
                extra={"role_id": role_id, "enabled": value["enabled"]})
    return view(desktop, runtime, role_id, machine, native_ready)


def thoughts(runtime, role_id: str, *, status: str | None, limit: int) -> list[dict[str, Any]]:
    """§5 thought list: no excerpt, no sender or recipient IDs."""
    return [{"thought_id": item.thought_id, "source": item.source, "title": item.title, "thought": item.thought,
             "url": item.url, "status": item.status, "shared_count": len(item.shared_to),
             "created_at": item.created_at, "expires_at": item.expires_at,
             # D28 §5 (K59): native / frames / text_only for a video she watched, else null.
             "watched": getattr(item, "watched", None)}
            for item in _pool(runtime).listing(role_id, status=status, limit=limit)]


def make_settings_provider(app):
    """``provider(role_id)`` for Core's ``StellaService.set_surfing_settings``. Never raises: a
    failure to read reads as "off" (Core treats an exception the same way, this just logs it)."""
    def provider(role_id: str) -> dict[str, Any]:
        try:
            return load(app.state.desktop, role_id)
        except Exception as exc:
            logger.warning("surfing_settings_read_failed error_type=%s", type(exc).__name__,
                           extra={"role_id": role_id, "error_type": type(exc).__name__})
            return normalize({})
    return provider


__all__ = ["DEFAULT_DAILY_SHARE_LIMIT", "KIND", "MAX_DAILY_SHARE_LIMIT", "SCOPE", "SettingsInvalid", "apply_patch",
           "document_id", "load", "make_settings_provider", "normalize", "save", "thoughts", "update", "view"]
