"""N12 §5 companion drawing: a proactive message may carry a freshly drawn sticker.

Settings live per role in the desktop document store (kind ``sticker_drawing``):
``enabled`` (default off), ``daily_limit`` 1–10 (default 3), today's count (Asia/Shanghai
calendar day) and the "no longer used" list (emotion + scene of deleted AI drawings).

Core calls ``draw_sticker(query, deadline)`` from its proactive poller thread when the
local library cannot match the model's ``[sticker_query:…]``; Core itself never reaches
an image provider. Text is already sent by then; at most 30 seconds are spent here.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import time
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app import sticker_drawing, sticker_style, stickers
from app.role_registry import role_error

logger = logging.getLogger("stella_desktop_api.sticker_drawing")
SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
KIND, SCOPE = "sticker_drawing", "desktop"
DEFAULT_LIMIT = 3


def _today() -> str:
    return datetime.now(SHANGHAI).date().isoformat()


def _document_id(role_id: str) -> str:
    return f"sticker-drawing:{role_id}"


def load(desktop, role_id: str) -> dict:
    """Worker thread. Missing document → defaults."""
    try:
        value = desktop.get(KIND, SCOPE, _document_id(role_id), role_id=role_id)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        value = {}
    limit = value.get("daily_limit")
    return {"enabled": value.get("enabled") is True,
            "daily_limit": limit if type(limit) is int and 1 <= limit <= 10 else DEFAULT_LIMIT,
            "count_day": value.get("count_day") if isinstance(value.get("count_day"), str) else "",
            "count": value.get("count") if type(value.get("count")) is int else 0,
            "blocked": [item for item in value.get("blocked") or []
                        if isinstance(item, dict) and item.get("emotion") in stickers.EMOTIONS
                        and item.get("scene") in stickers.SCENES]}


def _save(desktop, role_id: str, value: dict) -> None:
    desktop.upsert(KIND, SCOPE, value, item_id=_document_id(role_id), role_id=role_id)


def drawn_today(value: dict) -> int:
    return value["count"] if value["count_day"] == _today() else 0


def unavailable_reason(app, runtime, role_id: str) -> str | None:
    directory = sticker_style.style_directory(runtime, role_id)
    style = sticker_style.load(directory) if directory.exists() else sticker_style.empty_style()
    if style["status"] != "ready":
        return "style_not_ready"
    return sticker_drawing.availability(app)


def view(app, runtime, role_id: str) -> dict:
    value = load(app.state.desktop, role_id)
    reason = unavailable_reason(app, runtime, role_id)
    return {"enabled": value["enabled"] and reason is None, "daily_limit": value["daily_limit"],
            "drawn_today": drawn_today(value), "available": reason is None, "unavailable_reason": reason}


_REASON_CODES = {"style_not_ready": (409, "STICKER_STYLE_NOT_READY"),
                 "no_image_provider": (503, "NO_IMAGE_PROVIDER"),
                 "edits_unsupported": (409, "IMAGE_PROVIDER_EDITS_UNSUPPORTED")}


def update(app, runtime, role_id: str, enabled: bool, daily_limit: int) -> dict:
    reason = unavailable_reason(app, runtime, role_id)
    if enabled and reason is not None:
        status, code = _REASON_CODES[reason]
        # The client shows the reason; enabling is refused with the same code as drawing.
        raise role_error(409 if status == 503 else status, code)
    desktop = app.state.desktop
    with sticker_style.role_lock(role_id):
        value = load(desktop, role_id)
        value.update(enabled=enabled, daily_limit=daily_limit)
        _save(desktop, role_id, value)
    return view(app, runtime, role_id)


def block(desktop, role_id: str, emotion: str, scene: str) -> None:
    """A deleted AI drawing marks its emotion + scene as no longer used (N12 §5)."""
    if emotion not in stickers.EMOTIONS or scene not in stickers.SCENES:
        return
    with sticker_style.role_lock(role_id):
        value = load(desktop, role_id)
        if not any(item["emotion"] == emotion and item["scene"] == scene for item in value["blocked"]):
            value["blocked"].append({"emotion": emotion, "scene": scene,
                                     "blocked_at": datetime.now(SHANGHAI).isoformat(timespec="seconds")})
            _save(desktop, role_id, value)


def unblock(desktop, role_id: str, emotion: str, scene: str) -> None:
    with sticker_style.role_lock(role_id):
        value = load(desktop, role_id)
        kept = [item for item in value["blocked"] if not (item["emotion"] == emotion and item["scene"] == scene)]
        if len(kept) == len(value["blocked"]):
            raise role_error(404, "NOT_FOUND")
        value["blocked"] = kept
        _save(desktop, role_id, value)


def label(value: str, names: dict[str, str]) -> str | None:
    """A label the companion wrote (Chinese name or enum) → N11 enum, or None."""
    text = (value or "").strip().casefold()
    if not text:
        return None
    for key, chinese in names.items():
        if text in {key, key.replace("_", " "), chinese}:
            return key
    return None


GUIDANCE = (
    "【自己画一张】当你觉得这一刻真的适合配一张自己画的图时，可以在这条消息最后加一个标记："
    "[draw_sticker: 画面描述|情绪|场景]。画面描述用你自己的口吻去想，写动作、表情、构图、道具，"
    "不超过 300 字；不用写画风和长相，会按你的形象画。情绪只能从「{emotions}」里选一个，"
    "场景只能从「{scenes}」里选一个，选不出就留空，例如 [draw_sticker: 抱着枕头打哈欠||晚安]。"
    "大多数消息不需要画，今天最多还能画 {left} 张；同一条消息里不要再用 [sticker…] 标记。"
    "不要向对方解释这个标记，也不要说你在画。"
)


def guidance_text(app, runtime, role_id: str) -> str:
    """Worker thread. "" whenever she could not draw right now (off, unavailable, limit)."""
    value = load(app.state.desktop, role_id)
    if not value["enabled"] or unavailable_reason(app, runtime, role_id) is not None:
        return ""
    left = value["daily_limit"] - drawn_today(value)
    if left <= 0:
        return ""
    return GUIDANCE.format(emotions="、".join(sticker_drawing.EMOTION_CN.values()),
                           scenes="、".join(sticker_drawing.SCENE_CN.values()), left=left)


def _skip(role_id: str, started: float, reason: str, error_code: str | None = None) -> None:
    sticker_drawing.log_result("sticker_draw_failed", role_id=role_id, trigger="companion", started=started,
                               error_code=error_code, reason=reason)


async def companion_draw(app, runtime, role_id: str, prompt: str, emotion_text: str = "", scene_text: str = ""):
    """D22: draw what she described, or None. Never raises; the prompt is never logged."""
    from app.api.v1.routes.sticker_draw import draw_one, save_drawn
    from stella.media import StickerAsset
    started = time.monotonic()
    try:
        prompt = (prompt or "").strip()[:300]
        if not prompt:
            return _skip(role_id, started, "no_prompt")
        emotion = label(emotion_text, sticker_drawing.EMOTION_CN)
        scene = label(scene_text, sticker_drawing.SCENE_CN)
        desktop = app.state.desktop
        value = await run_in_threadpool(load, desktop, role_id)
        if not value["enabled"]:
            return _skip(role_id, started, "disabled")
        reason = await run_in_threadpool(unavailable_reason, app, runtime, role_id)
        if reason is not None:
            return _skip(role_id, started, reason)
        if emotion and scene and any(item["emotion"] == emotion and item["scene"] == scene
                                     for item in value["blocked"]):
            return _skip(role_id, started, "blocked")
        if drawn_today(value) >= value["daily_limit"]:
            return _skip(role_id, started, "daily_limit", "STICKER_DRAW_LIMIT_REACHED")
        picture, _background_ok = await draw_one(app, runtime, role_id, prompt, "", trigger="companion",
                                                 timeout=sticker_drawing.COMPANION_TIMEOUT_SECONDS)
        tagged, tagging = None, "done"
        if not (emotion and scene):
            try:
                tagged = await stickers.tag_image(app, picture)
            except HTTPException as exc:
                tagging = stickers.tagging_result(exc)

        def record():
            item = save_drawn(runtime, role_id, picture, emotion, scene, "", "companion", tagged=tagged,
                              tagging=tagging)
            with sticker_style.role_lock(role_id):
                current = load(desktop, role_id)
                today = _today()
                current["count"] = (current["count"] if current["count_day"] == today else 0) + 1
                current["count_day"] = today
                _save(desktop, role_id, current)
            directory = stickers.role_directory(runtime, role_id)
            library = stickers.load_library(directory, role_id)
            stored = next(row for row in library["stickers"] if row["slug"] == item["slug"])
            return StickerAsset(slug=stored["slug"], path=str(directory / stored["file"]), mime_type="image/png",
                                name=stored["name"], emotions=tuple(stored.get("emotions") or ()),
                                scenes=tuple(stored.get("scenes") or ()), persona_tags=(role_id,),
                                md5=stored["md5"], metadata={"delivery_mode": "image", "source": "ai_drawn"})
        asset = await run_in_threadpool(record)
        await stickers.reload_if_active(app, role_id)
        return asset
    except HTTPException:
        return None  # draw_one already logged sticker_draw_failed with the code
    except Exception as exc:
        logger.warning("sticker_draw_failed", extra={"role_id": role_id, "trigger": "companion",
                                                     "error_type": type(exc).__name__})
        return None


def make_draw_callback(app, loop: asyncio.AbstractEventLoop, runtime, role_id: str):
    """``draw_sticker(prompt, emotion, scene, deadline)``; Core calls it from a worker thread."""
    def draw_sticker(prompt: str, emotion: str, scene: str, deadline: float):
        future = asyncio.run_coroutine_threadsafe(companion_draw(app, runtime, role_id, prompt, emotion, scene), loop)
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except concurrent.futures.TimeoutError:
            future.cancel()
            _skip(role_id, deadline - sticker_drawing.COMPANION_TIMEOUT_SECONDS, "timeout", "UPSTREAM_TIMEOUT")
            return None
    return draw_sticker


def make_guidance(app, runtime, role_id: str):
    """``guidance()`` for Core's prompts: the instruction while she can draw, else "". Never raises."""
    def guidance() -> str:
        try:
            return guidance_text(app, runtime, role_id)
        except Exception as exc:
            logger.warning("sticker_draw_failed", extra={"role_id": role_id, "trigger": "companion",
                                                         "error_type": type(exc).__name__})
            return ""
    return guidance
