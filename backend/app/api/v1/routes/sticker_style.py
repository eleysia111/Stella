"""N12 §3 sticker style card routes, per role (N2 isolation)."""
from __future__ import annotations

import json
import time
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import StringConstraints
from starlette.concurrency import run_in_threadpool

from app import sticker_drawing, sticker_style
from app.desktop import envelope
from app.role_registry import role_error
from app.schemas import Input

router = APIRouter(prefix="/roles", tags=["sticker-style"])
MAX_UPLOAD_OVERHEAD = 64 * 1024
Token = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{24}$")]

STYLE_PROMPT = (
    "你在为一个虚构角色整理表情包形象卡。只根据图片里看得见的内容写，不识别图里是谁，不推断敏感属性。"
    "只返回 JSON 对象，不要代码块，不要说明："
    '{"style_description": "不超过 300 字：画风，例如 Q 版几头身、线条、上色方式、配色", '
    '"appearance_points": "不超过 300 字：外形要点，例如发型发色、眼睛、服装、标志性配饰，用分号分隔"}'
)
TURNAROUND_PROMPT = (
    "以参考图为准，画同一个角色的 Q 版三视图。一张图里从左到右横排三个角度：正面、侧面、背面，"
    "三个都是同一个角色，比例和配色一致，只有这一个角色。外形要点：{points}。"
    "透明背景，无边框，无水印，不要出现任何文字。"
)


class StyleConfirm(Input):
    style_description: Annotated[str, StringConstraints(max_length=sticker_style.MAX_TEXT)]
    appearance_points: Annotated[str, StringConstraints(max_length=sticker_style.MAX_TEXT)]
    turnaround_token: Token | None = None


class FromAsset(Input):
    from_asset: Literal["illustration", "avatar"]


async def _directory(request: Request, role_id: str, *, create: bool = False):
    from app.api.v1.routes.stickers import _role_runtime
    runtime = await run_in_threadpool(_role_runtime, request, role_id)
    return runtime, await run_in_threadpool(sticker_style.style_directory, runtime, role_id, create=create)


async def _read(directory):
    if not directory.exists():
        return sticker_style.empty_style()
    return await run_in_threadpool(sticker_style.load, directory)


@router.get("/{role_id}/sticker-style")
async def get_style(role_id: str, request: Request):
    _runtime, directory = await _directory(request, role_id)
    return envelope(request, sticker_style.public(await _read(directory)))


def _asset_bytes(runtime, role_id: str, asset: str) -> bytes:
    from app.api.v1.routes.roles import _asset_path
    try:
        path, _mime = _asset_path(runtime, role_id, asset)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise role_error(404, "NOT_FOUND", field="from_asset") from None
        raise
    return path.read_bytes()


@router.post("/{role_id}/sticker-style/references")
async def add_reference(role_id: str, request: Request):
    from app.api.v1.routes.roles import _bounded_request_body, _multipart_fields
    runtime, directory = await _directory(request, role_id, create=True)
    content_type = request.headers.get("content-type", "")
    if content_type.split(";", 1)[0].strip().casefold() == "multipart/form-data":
        raw = await _bounded_request_body(request, sticker_style.MAX_REFERENCE_BYTES + MAX_UPLOAD_OVERHEAD)
        try:
            fields = await run_in_threadpool(_multipart_fields, raw, content_type)
        except HTTPException as exc:
            if exc.status_code == 422:
                raise role_error(422, "INVALID_INPUT", field="file") from None
            raise
        upload = fields.get("file")
        if upload is None or upload[1] is None or not upload[0]:
            raise role_error(422, "INVALID_INPUT", field="file")
        data, source = upload[0], "user"
        if len(data) > sticker_style.MAX_REFERENCE_BYTES:
            raise role_error(413, "PAYLOAD_TOO_LARGE")
    else:
        try:
            payload = FromAsset.model_validate(json.loads(await request.body() or b"null"))
        except (ValueError, TypeError):
            raise role_error(422, "INVALID_INPUT", field="from_asset") from None
        data = await run_in_threadpool(_asset_bytes, runtime, role_id, payload.from_asset)
        source = "user"
    png = await run_in_threadpool(sticker_style.reference_png, data)

    def write():
        with sticker_style.role_lock(role_id):
            return sticker_style.add_reference(directory, png, source)
    return envelope(request, sticker_style.public(await run_in_threadpool(write)))


@router.get("/{role_id}/sticker-style/references/{file}")
async def reference_file(role_id: str, file: str, request: Request):
    _runtime, directory = await _directory(request, role_id)
    if not directory.exists():
        raise role_error(404, "NOT_FOUND")
    data = await run_in_threadpool(sticker_style.reference_bytes, directory, file)
    return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.delete("/{role_id}/sticker-style/references/{file}")
async def delete_reference(role_id: str, file: str, request: Request):
    _runtime, directory = await _directory(request, role_id)
    if not directory.exists():
        raise role_error(404, "NOT_FOUND")

    def remove():
        with sticker_style.role_lock(role_id):
            return sticker_style.remove_reference(directory, file)
    return envelope(request, sticker_style.public(await run_in_threadpool(remove)))


def _clean_text(value) -> str:
    return value.strip()[:sticker_style.MAX_TEXT] if isinstance(value, str) else ""


async def _describe(app, picture: bytes) -> dict:
    """The chat provider looks at the one reference and writes style and appearance."""
    from app import role_ai, stickers
    import base64
    snapshot = await run_in_threadpool(role_ai._provider_snapshot, app.state.desktop)
    frame = await run_in_threadpool(sticker_drawing.to_png, picture, edge=1024)
    content = [{"type": "text", "text": "整理这张参考图的画风和外形要点。"},
               {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(frame).decode()}}]
    messages = [{"role": "system", "content": STYLE_PROMPT}, {"role": "user", "content": content}]
    try:
        value = await role_ai.structured_reply(snapshot, messages, getattr(app.state, "role_ai_transport", None),
                                               sticker_drawing.MANUAL_TIMEOUT_SECONDS)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if detail.get("upstream_status") in {400, 413, 415, 422}:
            await run_in_threadpool(stickers.record_image_input, app, False)
            raise role_error(409, "STICKER_TAGGING_UNAVAILABLE") from None
        raise
    await run_in_threadpool(stickers.record_image_input, app, True)
    if not isinstance(value, dict):
        raise role_error(502, "AI_OUTPUT_INVALID", reason="json_parse")
    return {"style_description": _clean_text(value.get("style_description")),
            "appearance_points": _clean_text(value.get("appearance_points"))}


@router.post("/{role_id}/sticker-style/complete")
async def complete_style(role_id: str, request: Request):
    """AI 补全 (only with exactly one reference): describe it, then draw one turnaround. Not saved."""
    from app import stickers
    from app.image_provider import OPTIONAL_PARAMS
    app = request.app
    _runtime, directory = await _directory(request, role_id)
    value = await _read(directory)
    if len(value["references"]) != 1:
        raise role_error(422, "INVALID_INPUT", field="references")
    capability = await run_in_threadpool(stickers.tagging_capability, app)
    if capability["provider_id"] is None:
        raise role_error(503, "NO_ACTIVE_PROVIDER")
    if capability["image_input"] == "unsupported":
        raise role_error(409, "STICKER_TAGGING_UNAVAILABLE")
    snapshot = await run_in_threadpool(sticker_drawing.image_snapshot, app)
    started = time.monotonic()
    with sticker_drawing.DrawSlot(app, role_id):
        [picture] = await run_in_threadpool(sticker_style.references, directory)
        try:
            described = await _describe(app, picture)
            image = await sticker_drawing.draw(
                app, snapshot, TURNAROUND_PROMPT.format(points=described["appearance_points"] or "与参考图一致"),
                [picture], timeout=sticker_drawing.MANUAL_TIMEOUT_SECONDS, size="1536x1024",
                retry_drops=(*OPTIONAL_PARAMS, "size"))
            turnaround = await run_in_threadpool(sticker_drawing.to_png, image, edge=sticker_style.REFERENCE_EDGE)
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            sticker_drawing.log_result("sticker_draw_failed", role_id=role_id, trigger="manual", started=started,
                                       provider_id=snapshot.provider_id, error_code=detail.get("code"),
                                       reason=detail.get("reason") or "turnaround")
            raise
    token = sticker_drawing.put_preview(app, role_id, "turnaround", turnaround)
    sticker_drawing.log_result("sticker_style_completed", role_id=role_id, trigger="manual", started=started,
                               provider_id=snapshot.provider_id)
    return envelope(request, {**described, "turnaround_token": token})


@router.get("/{role_id}/sticker-style/complete/{token}/image")
async def completion_image(role_id: str, token: Token, request: Request):
    await _directory(request, role_id)
    preview = sticker_drawing.get_preview(request.app, role_id, "turnaround", token)
    return Response(preview.image, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.put("/{role_id}/sticker-style")
async def confirm_style(role_id: str, payload: StyleConfirm, request: Request):
    _runtime, directory = await _directory(request, role_id, create=True)
    turnaround = None
    if payload.turnaround_token:
        turnaround = sticker_drawing.get_preview(request.app, role_id, "turnaround", payload.turnaround_token).image

    def write():
        with sticker_style.role_lock(role_id):
            return sticker_style.confirm(directory, payload.style_description.strip(),
                                         payload.appearance_points.strip(), turnaround)
    value = await run_in_threadpool(write)
    if payload.turnaround_token:
        sticker_drawing.get_preview(request.app, role_id, "turnaround", payload.turnaround_token, pop=True)
    return envelope(request, sticker_style.public(value))
