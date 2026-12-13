"""D27 §5–§6 (K51, K50): a role's surfing settings, the thoughts she kept, and the Bilibili login."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from app import bilibili, surfing
from app.desktop import envelope
from app.role_registry import role_error

router = APIRouter(prefix="/roles", tags=["surfing"])
login_router = APIRouter(prefix="/surfing/bilibili", tags=["surfing"])


async def _role(request: Request, role_id: str):
    from app.api.v1.routes.stickers import _role_runtime
    return await run_in_threadpool(_role_runtime, request, role_id)


def _machine(request: Request) -> dict:
    return bilibili.make_service(request.app).public_state()


def _native_ready(request: Request) -> bool:
    from app import video_input_test
    try:
        return video_input_test.ready(request.app.state.desktop, Path(request.app.state.stella_runtime.data_dir))
    except Exception:
        return False


@router.get("/{role_id}/surfing")
async def get_surfing(role_id: str, request: Request):
    runtime = await _role(request, role_id)
    machine = await run_in_threadpool(_machine, request)
    ready = await run_in_threadpool(_native_ready, request)
    return envelope(request, await run_in_threadpool(surfing.view, request.app.state.desktop, runtime, role_id,
                                                     machine, ready))


@router.patch("/{role_id}/surfing")
async def patch_surfing(role_id: str, request: Request):
    runtime = await _role(request, role_id)
    try:
        body = await request.json()
    except ValueError:
        raise role_error(422, "SURFING_SETTINGS_INVALID", field="body") from None
    machine = await run_in_threadpool(_machine, request)
    ready = await run_in_threadpool(_native_ready, request)
    try:
        value = await run_in_threadpool(surfing.update, request.app.state.desktop, runtime, role_id, body, machine,
                                        ready)
    except surfing.SettingsInvalid as exc:
        if exc.reason == "video_input_test_required":
            raise role_error(422, "SURFING_SETTINGS_INVALID", field=exc.field, reason=exc.reason,
                             detail="先在「她在看什么」页做一次视频输入测试") from None
        raise role_error(422, "SURFING_SETTINGS_INVALID", field=exc.field) from None
    return envelope(request, value)


@router.get("/{role_id}/surfing/thoughts")
async def list_thoughts(role_id: str, request: Request,
                        status: Literal["pending", "shared", "expired"] | None = None,
                        limit: int = Query(50, ge=1, le=100)):
    runtime = await _role(request, role_id)
    items = await run_in_threadpool(surfing.thoughts, runtime, role_id, status=status, limit=limit)
    return envelope(request, {"items": items})


def _unavailable(exc: bilibili.Unavailable):
    details = {"reason_code": exc.reason_code if exc.reason_code in {"PAUSED", "BUDGET_EXHAUSTED"}
               else "UPSTREAM_ERROR"}
    if exc.retry_at:
        details["retry_at"] = exc.retry_at
    return role_error(503, "BILIBILI_UNAVAILABLE", **details)


@login_router.post("/login")
async def start_login(request: Request):
    service = await run_in_threadpool(bilibili.make_service, request.app)
    try:
        value = await run_in_threadpool(service.start_login)
    except bilibili.LoginInProgress:
        raise role_error(409, "BILIBILI_LOGIN_IN_PROGRESS") from None
    except bilibili.Unavailable as exc:
        raise _unavailable(exc) from None
    return envelope(request, value)


@login_router.get("/login/{login_id}")
async def poll_login(login_id: str, request: Request):
    service = await run_in_threadpool(bilibili.make_service, request.app)
    try:
        value = await run_in_threadpool(service.poll_login, login_id)
    except bilibili.LoginNotFound:
        raise role_error(404, "BILIBILI_LOGIN_NOT_FOUND") from None
    return envelope(request, value)


@login_router.delete("/login", status_code=204)
async def logout(request: Request):
    service = await run_in_threadpool(bilibili.make_service, request.app)
    await run_in_threadpool(service.logout)
    return Response(status_code=204)


# ---- D28 §4.2 step 1 (K59): the video input test ------------------------------------------
video_test_router = APIRouter(prefix="/surfing", tags=["surfing"])


@video_test_router.get("/video-input-test")
async def get_video_input_test(request: Request):
    from app import video_input_test
    data_dir = Path(request.app.state.stella_runtime.data_dir)
    return envelope(request, await run_in_threadpool(video_input_test.status, request.app.state.desktop, data_dir))


@video_test_router.post("/video-input-test")
async def run_video_input_test(request: Request):
    from app import video_input_test
    from app.role_ai import _provider_snapshot
    desktop = request.app.state.desktop
    snapshot = await run_in_threadpool(_provider_snapshot, desktop)
    data_dir = Path(request.app.state.stella_runtime.data_dir)
    try:
        value = await run_in_threadpool(lambda: video_input_test.run(desktop, data_dir, snapshot=snapshot))
    except video_input_test.Running:
        raise role_error(409, "VIDEO_INPUT_TEST_RUNNING") from None
    except video_input_test.TooSoon as exc:
        raise role_error(429, "VIDEO_INPUT_TEST_TOO_SOON", retry_at=exc.retry_at) from None
    return envelope(request, value)
