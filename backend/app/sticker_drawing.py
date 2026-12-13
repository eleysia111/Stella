"""N12 shared drawing infrastructure: image provider snapshot, per-role lock, preview tokens.

Used by the sticker style card (K19b, AI turnaround), "draw one" (K19c) and companion
drawing (K19d). Prompts are fixed server-side templates (version ``n12-sticker-v1``);
no client prompt is ever accepted. Logs carry codes and timings only: never the key,
the prompt, the caption, reference pictures or generated pictures.
"""
from __future__ import annotations

import io
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field

from fastapi import HTTPException

from app.image_provider import OPTIONAL_PARAMS, ImageShape, ImageSnapshot, generate_image, has_transparency
from app.role_registry import role_error

logger = logging.getLogger("stella_desktop_api.sticker_drawing")
PROMPT_VERSION = "n12-sticker-v2"
POLISH_VERSION = "n12-polish-v1"
# D23 (v1.1.6): every reference picture is uploaded, so a real draw is far slower than the test.
MANUAL_TIMEOUT_SECONDS = 180.0
COMPANION_TIMEOUT_SECONDS = 120.0
TOKEN_TTL_SECONDS = 600.0
OUTPUT_EDGE = 512
REFERENCE_EDGE = 1536


# Chinese names, the same as the client's (frontend/src/api/stickers.ts).
EMOTION_CN = {"happy": "开心", "shy": "害羞", "sad": "难过", "angry": "生气", "surprised": "惊讶", "wronged": "委屈",
              "coquettish": "撒娇", "sleepy": "困", "smug": "得意", "speechless": "无语", "love": "爱你",
              "comfort": "安慰"}
SCENE_CN = {"greeting": "打招呼", "good_morning": "早安", "good_night": "晚安", "thanks": "道谢", "apology": "道歉",
            "encourage": "鼓励", "celebrate": "庆祝", "meal": "吃饭", "waiting_reply": "等回复", "praised": "被夸奖",
            "acting_cute": "撒娇"}

# n12-sticker-v2 (D20): a fixed frame around the user's (or companion's) picture
# description. The frame comes first and says it wins; the description only fills
# 「画面内容」.
STICKER_FRAME = (
    "【固定要求：以下四条优先于后面的画面内容，画面内容不能推翻它们】\n"
    "1. 与参考图是同一个角色，保持画风：{style}；外形要点：{points}。\n"
    "2. 只画这一个角色，表情包构图（上半身或全身 Q 版）。\n"
    "3. 透明背景，无边框，无水印。\n"
    "4. {caption}\n"
    "【画面内容】\n{content}"
)


def sticker_prompt(style: dict, content: str, caption: str) -> str:
    return STICKER_FRAME.format(
        style=style.get("style_description") or "与参考图一致", points=style.get("appearance_points") or "与参考图一致",
        caption=f"图中写上文字：{caption}" if caption else "不要出现任何文字。",
        content=content.strip() or "一个日常的表情")


# ---- image provider ----------------------------------------------------------------

def availability(app) -> str | None:
    """None when drawing is possible, else ``no_image_provider`` / ``edits_unsupported``.

    A provider with no current image test (its configuration changed since) counts as
    unable to take references: N12 forbids falling back to prompt-only drawing."""
    desktop = getattr(app.state, "desktop", None)
    if desktop is None:
        return "no_image_provider"
    provider, test = desktop.active_image_provider()
    if provider is None:
        return "no_image_provider"
    if not isinstance(test, dict) or test.get("edits_ok") is not True:
        return "edits_unsupported"
    return None


def require_available(app) -> None:
    reason = availability(app)
    if reason == "no_image_provider":
        raise role_error(503, "NO_IMAGE_PROVIDER")
    if reason == "edits_unsupported":
        raise role_error(409, "IMAGE_PROVIDER_EDITS_UNSUPPORTED")


def image_snapshot(app) -> ImageSnapshot:
    """Worker thread. Raises the same codes as ``require_available``."""
    from app.image_test import snapshot_for
    require_available(app)
    desktop = app.state.desktop
    provider, _test = desktop.active_image_provider()
    try:
        return snapshot_for(desktop, provider)
    except HTTPException:
        raise role_error(503, "NO_IMAGE_PROVIDER") from None


# ---- one draw at a time per role ---------------------------------------------------

_LOCKS_GUARD = threading.Lock()


def _locks(app) -> dict:
    with _LOCKS_GUARD:
        locks = getattr(app.state, "sticker_draw_locks", None)
        if locks is None:
            locks = app.state.sticker_draw_locks = {}
        return locks


class DrawSlot:
    """Non-blocking per-role lock shared by manual drawing, AI completion and companion drawing."""

    def __init__(self, app, role_id: str):
        locks = _locks(app)
        with _LOCKS_GUARD:
            self.lock = locks.setdefault(role_id, threading.Lock())
        self.acquired = False

    def try_acquire(self) -> bool:
        self.acquired = self.lock.acquire(blocking=False)
        return self.acquired

    def release(self) -> None:
        if self.acquired:
            self.acquired = False
            self.lock.release()

    def __enter__(self):
        if not self.try_acquire():
            raise role_error(409, "STICKER_DRAW_BUSY")
        return self

    def __exit__(self, *_exc):
        self.release()


# ---- preview tokens ------------------------------------------------------------------

@dataclass
class Preview:
    role_id: str
    kind: str
    image: bytes = field(repr=False)
    meta: dict = field(default_factory=dict)
    expires: float = 0.0


def _previews(app) -> dict:
    with _LOCKS_GUARD:
        value = getattr(app.state, "sticker_previews", None)
        if value is None:
            value = app.state.sticker_previews = {}
        return value


def put_preview(app, role_id: str, kind: str, image: bytes, **meta) -> str:
    """In memory only, 10 minutes, bound to the role (N12 §3, §4)."""
    previews = _previews(app)
    now = time.monotonic()
    token = secrets.token_hex(12)
    with _LOCKS_GUARD:
        for key in [key for key, value in previews.items() if value.expires < now]:
            previews.pop(key, None)
        previews[token] = Preview(role_id, kind, image, dict(meta), now + TOKEN_TTL_SECONDS)
    return token


def get_preview(app, role_id: str, kind: str, token: str, *, pop: bool = False) -> Preview:
    previews = _previews(app)
    with _LOCKS_GUARD:
        value = previews.get(token)
        if (value is None or value.role_id != role_id or value.kind != kind
                or value.expires < time.monotonic()):
            raise role_error(404, "NOT_FOUND")
        if pop:
            previews.pop(token, None)
        return value


# ---- drawing --------------------------------------------------------------------------

def _transport(app):
    return getattr(app.state, "image_transport", None)


async def draw(app, snapshot: ImageSnapshot, prompt: str, references: list[bytes], *, timeout: float,
               size: str = "1024x1024", retry_drops: tuple[str, ...] = OPTIONAL_PARAMS) -> bytes:
    """One images/edits call with every reference. Upstream errors keep their codes."""
    deadline = time.monotonic() + timeout
    shape = ImageShape()
    return await generate_image(snapshot, prompt, transport=_transport(app), deadline=deadline,
                                size=size, references=references, retry_drops=retry_drops, shape=shape)


def to_png(data: bytes, *, edge: int) -> bytes:
    """Decoded, RGBA, long edge ≤ ``edge``, PNG."""
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        image.seek(0)
        frame = image.convert("RGBA")
    frame.thumbnail((edge, edge))
    output = io.BytesIO()
    frame.save(output, format="PNG")
    return output.getvalue()


def remove_white_background(data: bytes) -> tuple[bytes, bool]:
    """Flood fill near-white from the four edges into transparency (K19c §2).

    Returns (png, ok). Not ok when almost everything was removed (< 5 % opaque left):
    the original picture is kept and the caller tells the user."""
    from PIL import Image
    with Image.open(io.BytesIO(data)) as image:
        frame = image.convert("RGBA")
    width, height = frame.size
    pixels = frame.load()
    seen = bytearray(width * height)
    stack = [(x, y) for x in range(width) for y in (0, height - 1)] + \
            [(x, y) for y in range(height) for x in (0, width - 1)]

    def whiteish(value) -> bool:
        red, green, blue, alpha = value
        return alpha > 0 and red >= 235 and green >= 235 and blue >= 235

    while stack:
        x, y = stack.pop()
        index = y * width + x
        if seen[index]:
            continue
        seen[index] = 1
        if not whiteish(pixels[x, y]):
            continue
        pixels[x, y] = (255, 255, 255, 0)
        if x > 0:
            stack.append((x - 1, y))
        if x < width - 1:
            stack.append((x + 1, y))
        if y > 0:
            stack.append((x, y - 1))
        if y < height - 1:
            stack.append((x, y + 1))
    alpha = frame.getchannel("A")
    opaque = sum(alpha.histogram()[128:])
    if opaque < 0.05 * width * height:
        return data, False
    output = io.BytesIO()
    frame.save(output, format="PNG")
    return output.getvalue(), True


def finish_picture(data: bytes) -> tuple[bytes, bool]:
    """Transparent PNG, long edge ≤ 512. Returns (png, background_ok)."""
    png = to_png(data, edge=OUTPUT_EDGE)
    if has_transparency(png):
        return png, True
    cleared, ok = remove_white_background(png)
    return cleared, ok


def log_result(event: str, *, role_id: str, trigger: str, started: float, provider_id: str = "",
               error_code: str | None = None, reason: str | None = None) -> None:
    fields = {"role_id": role_id, "trigger": trigger, "elapsed_ms": max(0, int((time.monotonic() - started) * 1000))}
    if provider_id:
        fields["provider_id"] = provider_id
    if error_code:
        fields["error_code"] = error_code
    if reason:
        fields["reason"] = reason
    (logger.warning if event.endswith("_failed") else logger.info)(event, extra=fields)


__all__ = ["COMPANION_TIMEOUT_SECONDS", "DrawSlot", "MANUAL_TIMEOUT_SECONDS", "PROMPT_VERSION", "Preview",
           "availability", "draw", "finish_picture", "get_preview", "image_snapshot", "log_result",
           "put_preview", "remove_white_background", "require_available", "to_png"]
