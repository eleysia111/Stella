"""N12 §4 "draw one": preview first, then save into this role's N11 library."""
from __future__ import annotations

import time
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import Field, StringConstraints, field_validator
from starlette.concurrency import run_in_threadpool

from app import sticker_drawing, sticker_style, stickers
from app.desktop import envelope
from app.role_registry import role_error
from app.schemas import Input

router = APIRouter(prefix="/roles", tags=["sticker-draw"])
Token = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{24}$")]
CAPTION_MAX = 8


PROMPT_MAX = 500


class DrawInput(Input):
    """D20: a free picture description; emotion and scene are optional labels (Q14)."""
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=PROMPT_MAX)]
    emotion: Literal[stickers.EMOTIONS] | None = None  # type: ignore[valid-type]
    scene: Literal[stickers.SCENES] | None = None  # type: ignore[valid-type]
    caption: str = ""

    @field_validator("caption")
    @classmethod
    def short_caption(cls, value: str) -> str:
        value = value.strip()
        if len(value) > CAPTION_MAX or any(ord(char) < 32 for char in value):
            raise ValueError("caption must be at most 8 characters")
        return value


async def _role(request: Request, role_id: str):
    from app.api.v1.routes.stickers import _role_runtime
    return await run_in_threadpool(_role_runtime, request, role_id)


def _style_ready(runtime, role_id: str) -> tuple[dict, list[bytes]]:
    directory = sticker_style.style_directory(runtime, role_id)
    value = sticker_style.load(directory) if directory.exists() else sticker_style.empty_style()
    if value["status"] != "ready":
        raise role_error(409, "STICKER_STYLE_NOT_READY")
    return value, sticker_style.references(directory)


def role_name(runtime, role_id: str) -> str:
    from app.role_registry import RoleRegistryStore
    try:
        record = RoleRegistryStore(runtime).get_role(role_id) or {}
    except Exception:
        record = {}
    name = str(record.get("name") or "").strip()
    return name or role_id


async def draw_one(app, runtime, role_id: str, content: str, caption: str, *, trigger: str,
                   timeout: float) -> tuple[bytes, bool]:
    """Shared by manual drawing and companion drawing. Raises HTTPException with N12 codes."""
    style, references = await run_in_threadpool(_style_ready, runtime, role_id)
    snapshot = await run_in_threadpool(sticker_drawing.image_snapshot, app)
    started = time.monotonic()
    slot = sticker_drawing.DrawSlot(app, role_id)
    if not slot.try_acquire():
        sticker_drawing.log_result("sticker_draw_failed", role_id=role_id, trigger=trigger, started=started,
                                   provider_id=snapshot.provider_id, error_code="STICKER_DRAW_BUSY")
        raise role_error(409, "STICKER_DRAW_BUSY")
    try:
        prompt = sticker_drawing.sticker_prompt(style, content, caption)
        image = await sticker_drawing.draw(app, snapshot, prompt, references, timeout=timeout)
        picture, background_ok = await run_in_threadpool(sticker_drawing.finish_picture, image)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        sticker_drawing.log_result("sticker_draw_failed", role_id=role_id, trigger=trigger, started=started,
                                   provider_id=snapshot.provider_id, error_code=detail.get("code"),
                                   reason=detail.get("reason"))
        raise
    finally:
        slot.release()
    sticker_drawing.log_result("sticker_draw_finished", role_id=role_id, trigger=trigger, started=started,
                               provider_id=snapshot.provider_id,
                               reason=None if background_ok else "background_not_removed")
    return picture, background_ok


def save_drawn(runtime, role_id: str, picture: bytes, emotion: str | None, scene: str | None, caption: str,
               trigger: str, *, tagged: dict | None = None, tagging: str = "done") -> dict:
    """Labels given by the user or the companion are kept; missing ones come from the
    N11 auto-tagger (``tagged``, Q14). Without either the sticker waits for tags."""
    tagged = tagged or {}
    emotions = [emotion] if emotion else list(tagged.get("emotions") or [])
    scenes = [scene] if scene else list(tagged.get("scenes") or [])
    first = emotions[0] if emotions else None
    if first or caption or not tagged.get("name"):
        name = " · ".join(part for part in (role_name(runtime, role_id),
                                           sticker_drawing.EMOTION_CN.get(first or "", ""), caption) if part)[:20]
    else:
        name = tagged["name"]
    labels = {"name": name, "emotions": emotions, "scenes": scenes,
              "description": tagged.get("description", ""), "tags": list(tagged.get("tags") or [])}
    info = stickers.inspect_image(picture)
    _status, slug = stickers._store_one(runtime, role_id, info, picture, None, labels,
                                        "done" if emotion and scene else tagging,
                                        source="ai_drawn", trigger=trigger)
    directory = stickers.role_directory(runtime, role_id)
    library = stickers.load_library(directory, role_id)
    item = next(row for row in library["stickers"] if row["slug"] == slug)
    return stickers.public(item, stickers.send_stats(runtime, role_id))


class DrawingSettings(Input):
    enabled: bool
    daily_limit: Annotated[int, Field(strict=True, ge=1, le=10)]


@router.get("/{role_id}/sticker-drawing")
async def get_drawing(role_id: str, request: Request):
    from app import companion_drawing
    runtime = await _role(request, role_id)
    return envelope(request, await run_in_threadpool(companion_drawing.view, request.app, runtime, role_id))


@router.put("/{role_id}/sticker-drawing")
async def put_drawing(role_id: str, payload: DrawingSettings, request: Request):
    from app import companion_drawing
    runtime = await _role(request, role_id)
    return envelope(request, await run_in_threadpool(companion_drawing.update, request.app, runtime, role_id,
                                                     payload.enabled, payload.daily_limit))


@router.get("/{role_id}/sticker-drawing/blocked")
async def list_blocked(role_id: str, request: Request):
    from app import companion_drawing
    await _role(request, role_id)
    value = await run_in_threadpool(companion_drawing.load, request.app.state.desktop, role_id)
    return envelope(request, {"items": value["blocked"]})


@router.delete("/{role_id}/sticker-drawing/blocked/{emotion}/{scene}")
async def delete_blocked(role_id: str, emotion: str, scene: str, request: Request):
    from app import companion_drawing
    await _role(request, role_id)
    await run_in_threadpool(companion_drawing.unblock, request.app.state.desktop, role_id, emotion, scene)
    return envelope(request, {"emotion": emotion, "scene": scene, "deleted": True})


class PolishInput(Input):
    prompt: Annotated[str, StringConstraints(max_length=PROMPT_MAX)] = ""


POLISH_PROMPT = (
    "你在帮用户写一张表情包的画面描述，画的是下面这个虚构角色。把用户的话改写成一段具体的画面描述："
    "动作、表情、构图、道具，一段话，不超过 300 字。不要写画风和外形（另有规定），不要写配字，"
    "不要加任何说明。用户什么都没写时，按角色的性格自己想一个适合做表情包的画面。"
    '只返回 JSON 对象，不要代码块：{"prompt": "画面描述"}'
)


def _polish_context(runtime, role_id: str) -> dict:
    """Role name, a persona summary and the style card, as plain data for the model."""
    from app.role_studio import _read_locked
    from app.role_registry import RoleRegistryStore
    registry = RoleRegistryStore(runtime)
    record = registry.get_role(role_id) or {}
    try:
        persona = str(_read_locked(registry, role_id, "persona").get("content") or "")
    except Exception:
        persona = ""
    directory = sticker_style.style_directory(runtime, role_id)
    style = sticker_style.load(directory) if directory.exists() else sticker_style.empty_style()
    return {"role_name": role_name(runtime, role_id), "description": str(record.get("description") or "")[:300],
            "persona_summary": persona.strip()[:400], "style_description": style["style_description"],
            "appearance_points": style["appearance_points"]}


@router.post("/{role_id}/stickers/prompt-polish")
async def polish_prompt(role_id: str, payload: PolishInput, request: Request):
    """D21: rewrite the user's words into a concrete picture description. Not saved."""
    import json
    from app import role_ai
    runtime = await _role(request, role_id)
    context = await run_in_threadpool(_polish_context, runtime, role_id)
    snapshot = await run_in_threadpool(role_ai._provider_snapshot, request.app.state.desktop)
    messages = [{"role": "system", "content": POLISH_PROMPT},
                {"role": "user", "content": json.dumps({**context, "user_words": payload.prompt.strip()},
                                                       ensure_ascii=False)}]
    value = await role_ai.structured_reply(snapshot, messages, getattr(request.app.state, "role_ai_transport", None),
                                           sticker_drawing.MANUAL_TIMEOUT_SECONDS)
    text = value.get("prompt") if isinstance(value, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise role_error(502, "AI_OUTPUT_INVALID", reason="json_parse")
    return envelope(request, {"prompt": text.strip()[:300]})


@router.post("/{role_id}/stickers/draw")
async def draw(role_id: str, payload: DrawInput, request: Request):
    runtime = await _role(request, role_id)
    picture, background_ok = await draw_one(request.app, runtime, role_id, payload.prompt,
                                            payload.caption, trigger="manual",
                                            timeout=sticker_drawing.MANUAL_TIMEOUT_SECONDS)
    token = sticker_drawing.put_preview(request.app, role_id, "draw", picture, emotion=payload.emotion,
                                        scene=payload.scene, caption=payload.caption)
    return envelope(request, {"draw_token": token,
                              "preview_url": f"/api/v1/roles/{role_id}/stickers/draw/{token}/image",
                              "background_removed": background_ok})


@router.get("/{role_id}/stickers/draw/{token}/image")
async def draw_image(role_id: str, token: Token, request: Request):
    await _role(request, role_id)
    preview = sticker_drawing.get_preview(request.app, role_id, "draw", token)
    return Response(preview.image, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/{role_id}/stickers/draw/{token}/save")
async def save_draw(role_id: str, token: Token, request: Request):
    runtime = await _role(request, role_id)
    preview = sticker_drawing.get_preview(request.app, role_id, "draw", token)
    emotion, scene = preview.meta.get("emotion"), preview.meta.get("scene")
    tagged, tagging = None, "done"
    if not (emotion and scene):
        # Q14: labels not given → the N11 tagger looks at the picture; without vision it waits.
        try:
            tagged = await stickers.tag_image(request.app, preview.image)
        except HTTPException as exc:
            tagging = stickers.tagging_result(exc)
    item = await run_in_threadpool(lambda: save_drawn(runtime, role_id, preview.image, emotion, scene,
                                                      preview.meta["caption"], "manual", tagged=tagged,
                                                      tagging=tagging))
    sticker_drawing.get_preview(request.app, role_id, "draw", token, pop=True)
    await stickers.reload_if_active(request.app, role_id)
    return envelope(request, item)
