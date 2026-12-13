"""D28 §4.2 step 1 (K59): can the active chat provider watch a video?

One request to the active provider (OpenAI compatible) with a 3-second clip made here: three
background colours picked at random from red, green, blue and yellow, in random order. The
answer must name them in that order. The result is one file per machine,
``<data_dir>/surfing/video-input-test.json``: never the key, never request headers, the endpoint
host only. It stays valid while the active provider, its selected model and its endpoint host
are the ones it was made with; two ``model_rejected`` the same day (native mode, §4.2 step 3)
also void it.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.bilibili import _iso, _today

logger = logging.getLogger("stella_desktop_api")

STATE_NAME = Path("surfing") / "video-input-test.json"
MIN_GAP_SECONDS = 60
TIMEOUT_SECONDS = 60.0
MAX_TOKENS = 1024
QUESTION = "这段 3 秒视频的背景颜色按什么顺序出现？只回答颜色，用顿号分开。"
NAMES = {
    "红": ("红色", "红", "red"),
    "绿": ("绿色", "绿", "green"),
    "蓝": ("蓝色", "蓝", "blue"),
    "黄": ("黄色", "黄", "yellow"),
}
STATUSES = ("passed", "failed", "inconclusive")
_LOCK = threading.RLock()
_RUNNING = {"busy": False, "started": 0.0}


class Running(Exception):
    pass


class TooSoon(Exception):
    def __init__(self, retry_at: str) -> None:
        super().__init__(retry_at)
        self.retry_at = retry_at


# ---- judging (§4.2 step 1, fixed rules) ---------------------------------------------------
def _first_positions(text: str) -> dict[str, int]:
    lowered = text.casefold()
    found = {}
    for color, words in NAMES.items():
        positions = [lowered.find(word.casefold()) for word in words]
        positions = [value for value in positions if value >= 0]
        if positions:
            found[color] = min(positions)
    return found


def judge(text: str | None, finish_reason: str | None, colors: list[str]) -> tuple[str, str | None]:
    """``(status, reason)`` for an answer that came back (HTTP 2xx)."""
    found = _first_positions(str(text or ""))
    order = [color for color, _at in sorted(found.items(), key=lambda item: item[1])]
    if any(color not in colors for color in order[:3]):
        return "failed", "wrong_order"
    if all(color in found for color in colors):
        if order[:3] != colors:
            return "failed", "wrong_order"
        return "passed", None
    if finish_reason == "length":
        return "inconclusive", "truncated"
    return "failed", "no_answer"


# ---- the stored result ------------------------------------------------------------------
def _path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_NAME


def read(data_dir: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("status") in STATUSES else None


def _write(data_dir: Path, value: dict[str, Any]) -> None:
    target = _path(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)


def binding(desktop) -> dict[str, str] | None:
    """The active provider, its selected model and its endpoint host (never the key)."""
    settings = desktop.settings()
    active = settings.get("active_provider_id")
    provider = next((item for item in settings.get("providers", []) if item.get("id") == active), None)
    if not active or provider is None or provider.get("enabled") is False:
        return None
    host = urlsplit(str(provider.get("endpoint") or "")).hostname or ""
    return {
        "provider_id": str(active),
        "model": str(provider.get("selected_model") or ""),
        "endpoint_host": host,
    }


def _invalid_reason(stored: dict[str, Any], current: dict[str, str] | None) -> str | None:
    if stored.get("voided") == "model_rejected":
        return "model_rejected"
    if current is None or stored.get("provider_id") != current["provider_id"]:
        return "provider_changed"
    if stored.get("model") != current["model"]:
        return "model_changed"
    if stored.get("endpoint_host") != current["endpoint_host"]:
        return "endpoint_changed"
    return None


def status(desktop, data_dir: Path) -> dict[str, Any]:
    with _LOCK:
        return _status(desktop, data_dir)


def _status(desktop, data_dir: Path) -> dict[str, Any]:
    """The GET body. A result that no longer fits is reported once per reason (§8)."""
    stored = read(data_dir)
    if stored is None:
        return {"status": "untested"}
    try:
        current = binding(desktop)
    except Exception:
        current = None
    reason = _invalid_reason(stored, current)
    if reason is not None and stored.get("logged_invalid") != reason:
        logger.info("video_input_test_invalidated reason=%s", reason, extra={"reason": reason})
        stored["logged_invalid"] = reason
        try:
            _write(data_dir, stored)
        except OSError:
            pass
    return {
        "status": stored["status"],
        "valid": reason is None,
        "provider_id": stored.get("provider_id"),
        "model": stored.get("model"),
        "tested_at": stored.get("tested_at"),
        "elapsed_ms": stored.get("elapsed_ms"),
        "usage": stored.get("usage") or {"prompt_tokens": None, "completion_tokens": None},
        "reason": stored.get("reason"),
    }


def ready(desktop, data_dir: Path) -> bool:
    """A passed result that still fits the active provider."""
    value = status(desktop, data_dir)
    return value["status"] == "passed" and value.get("valid") is True


def note_model_rejected(data_dir: Path, *, clock: Callable[[], float] = time.time) -> bool:
    """§4.2 step 3: the second ``model_rejected`` the same day voids the result. Returns whether
    it did. ``payload_too_large`` never comes here."""
    with _LOCK:
        stored = read(data_dir)
        if stored is None:
            return False
        today = _today(clock())
        seen = stored.get("rejected") if isinstance(stored.get("rejected"), dict) else {}
        count = int(seen.get("count") or 0) + 1 if seen.get("day") == today else 1
        stored["rejected"] = {"day": today, "count": count}
        voided = count >= 2 and stored.get("voided") != "model_rejected"
        if voided:
            stored["voided"] = "model_rejected"
            stored["logged_invalid"] = "model_rejected"
            logger.info(
                "video_input_test_invalidated reason=model_rejected", extra={"reason": "model_rejected"}
            )
        _write(data_dir, stored)
    return voided


def reset_rejections(data_dir: Path) -> None:
    """Only consecutive native refusals count; other outcomes break the streak."""
    with _LOCK:
        stored = read(data_dir)
        if stored and stored.pop("rejected", None) is not None:
            _write(data_dir, stored)


# ---- running one test --------------------------------------------------------------------
def _answer(body: Any) -> tuple[str, str | None, dict[str, Any]]:
    choices = body.get("choices") if isinstance(body, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else {}
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    usage = (body or {}).get("usage") if isinstance(body, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    return (
        content if isinstance(content, str) else "",
        choice.get("finish_reason") if isinstance(choice, dict) else None,
        {
            key: usage[key] if type(usage.get(key)) is int and usage[key] >= 0 else None
            for key in ("prompt_tokens", "completion_tokens")
        },
    )


def run(
    desktop,
    data_dir: Path,
    *,
    snapshot,
    clock: Callable[[], float] = time.time,
    transport: httpx.BaseTransport | None = None,
    make_clip=None,
    rng: random.Random | None = None,
) -> dict:
    """POST: one test, synchronous. ``snapshot`` is ``role_ai.ProviderSnapshot`` of the active
    provider (url, model, key). Raises ``Running`` / ``TooSoon``."""
    with _LOCK:
        if _RUNNING["busy"]:
            raise Running()
        now = clock()
        if _RUNNING["started"] and now - _RUNNING["started"] < MIN_GAP_SECONDS:
            raise TooSoon(_iso(_RUNNING["started"] + MIN_GAP_SECONDS))
        _RUNNING.update(busy=True, started=now)
    try:
        return _run(
            desktop,
            data_dir,
            snapshot=snapshot,
            clock=clock,
            transport=transport,
            make_clip=make_clip,
            rng=rng or random.SystemRandom(),
        )
    finally:
        with _LOCK:
            _RUNNING["busy"] = False


def _run(desktop, data_dir, *, snapshot, clock, transport, make_clip, rng) -> dict:
    from app import bilibili_video as video

    colors = rng.sample(list(NAMES), 3)
    previous = read(data_dir) or {}
    if colors == previous.get("colors"):
        colors = colors[1:] + colors[:1]
    current = {
        "provider_id": snapshot.provider_id,
        "model": snapshot.model,
        "endpoint_host": urlsplit(snapshot.url).hostname or "",
    }
    started = time.monotonic()
    answer, finish, usage, status_value, reason = (
        "",
        None,
        {"prompt_tokens": None, "completion_tokens": None},
        "failed",
        "decoder_missing",
    )
    try:
        with video.VideoTemp() as folder:
            clip = (make_clip or (lambda colors, folder: video.color_clip(video.Ffmpeg(), colors, folder)))(
                colors, folder
            )
            data = base64.b64encode(Path(clip).read_bytes()).decode("ascii")
        payload = {
            "model": snapshot.model,
            "max_tokens": MAX_TOKENS,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": QUESTION},
                        {"type": "image_url", "image_url": {"url": f"data:video/mp4;base64,{data}"}},
                    ],
                }
            ],
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if snapshot.key:
            headers["Authorization"] = f"Bearer {snapshot.key}"
        try:
            with httpx.Client(
                transport=transport, timeout=TIMEOUT_SECONDS, trust_env=False, follow_redirects=False
            ) as client:
                response = client.post(snapshot.url, json=payload, headers=headers)
            if 400 <= response.status_code < 500:
                status_value, reason = "failed", "rejected"
            elif response.status_code >= 300:
                status_value, reason = "inconclusive", "http_error"
            else:
                answer, finish, usage = _answer(response.json())
                status_value, reason = judge(answer, finish, colors)
        except httpx.TimeoutException:
            status_value, reason = "inconclusive", "timeout"
        except (httpx.HTTPError, ValueError):
            status_value, reason = "inconclusive", "http_error"
    except (video.FfmpegMissing, video.FfmpegFailed, OSError):
        status_value, reason = "failed", "decoder_missing"
    elapsed = int((time.monotonic() - started) * 1000)
    stored = {
        **current,
        "status": status_value,
        "reason": reason,
        "tested_at": _iso(clock()),
        "elapsed_ms": elapsed,
        "usage": usage,
        "answer": answer[:200],
        "colors": colors,
    }
    if snapshot.key:
        stored["answer"] = answer.replace(snapshot.key, "[redacted]")[:200]
    with _LOCK:
        _write(data_dir, stored)
    level = logging.WARNING if status_value == "failed" else logging.INFO
    logger.log(
        level,
        "video_input_test status=%s reason=%s elapsed_ms=%d",
        status_value,
        reason or "",
        elapsed,
        extra={
            "status": status_value,
            "reason": reason,
            "elapsed_ms": elapsed,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
        },
    )
    return status(desktop, data_dir)


__all__ = [
    "MIN_GAP_SECONDS",
    "NAMES",
    "Running",
    "TooSoon",
    "binding",
    "judge",
    "note_model_rejected",
    "read",
    "ready",
    "run",
    "status",
]
