from __future__ import annotations

import logging
import hmac
import asyncio
import copy
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.routing import APIRoute, request_response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.v1.routes.status import router as status_router
from app.api.v1.routes.memory import router as memory_router
from app.api.v1.routes.settings import _apply_log_level, apply_active_provider_config, router as settings_router
from app.api.v1.routes.contacts import router as contacts_router
from app.api.v1.routes.roles import router as roles_router
from app.api.v1.routes.stickers import router as stickers_router
from app.api.v1.routes.sticker_style import router as sticker_style_router
from app.api.v1.routes.sticker_draw import router as sticker_draw_router
from app.api.v1.routes.surfing import login_router as bilibili_login_router
from app.api.v1.routes.surfing import video_test_router as video_input_test_router
from app.api.v1.routes.surfing import router as surfing_router
from app.api.v1.routes.diagnostics import router as diagnostics_router
from app.api.v1.routes.relationships import router as relationships_router
from app.api.v1.routes.backups import router as backups_router
from app.api.v1.routes.beliefs import router as beliefs_router
from app.api.v1.routes.system import RestartJobManager, router as system_router
from app.api.v1.routes.companion import router as companion_router
from app.api.v1.routes.contact_impression import router as contact_impression_router
from app.role_studio import router as role_studio_router
from app.role_notebook import router as role_notebook_router
from app.role_generation import router as role_generation_router
from app.role_voice_upgrade import router as role_voice_upgrade_router
from app.model_schedule import router as model_schedule_router
from app.api.v1.routes.channels import router as channels_router
from app.api.v1.routes.events import router as events_router
from app.api.v1.routes.data_imports import router as data_imports_router
from app.data_import import DataImportManager
from app.event_feed import EventFeed
from app.wechat_channel import ChannelManager
from app.desktop import DesktopStore
from app.errors import SAFE_VALIDATION_FIELDS, error_response, request_id_for
from app.runtime_logs import REQUEST_ID_CONTEXT, install_runtime_log_capture
from app.role_registry import RoleRegistryStore
from app.role_switch import RoleSwitchCoordinator

logger = logging.getLogger("stella_desktop_api")
API_PREFIX = "/api/v1"
LOCAL_FRONTEND_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
)
def _validation_details(errors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    details = []
    for error in errors:
        location = [part if type(part) is int or part in SAFE_VALIDATION_FIELDS else "field"
                    for part in error.get("loc", ())]
        details.append({"loc": location, "type": str(error.get("type", "invalid"))[:100],
                        "message": "参数格式或范围不符合要求"})
    return details


def create_app(
    *,
    stella_service: Any | None = None,
    stella_runtime: Any | None = None,
    api_key: str | None = None,
    desktop_encryption_key: bytes | None = None,
    schedule_tasks: bool = False,
    channel_autostart: bool = False,
) -> FastAPI:
    configured_key = api_key if api_key is not None else os.environ.get("STELLA_API_KEY")
    if configured_key is not None and (not isinstance(configured_key, str) or len(configured_key) < 32):
        raise ValueError("STELLA_API_KEY must contain at least 32 characters")
    service_runtime = getattr(stella_service, "runtime", None) if stella_service is not None else None
    if stella_runtime is not None and service_runtime is not stella_runtime:
        raise ValueError("stella_runtime must be the runtime owned by stella_service")

    @asynccontextmanager
    async def lifespan(application):
        if application.state.desktop is not None:
            saved_settings = await run_in_threadpool(application.state.desktop.settings)
            if application.state.role_registry is not None:
                await run_in_threadpool(application.state.role_registry.ensure_migrated)
                await run_in_threadpool(application.state.role_registry.discover_orphans)
                from app.notebook_operations import recover as recover_notebook_operations
                await run_in_threadpool(recover_notebook_operations, application.state.role_registry)
            _apply_log_level(saved_settings.get("advanced", {}).get("logLevel", "info"))
            active_provider_id = saved_settings.get("active_provider_id")
            active_provider = next((item for item in saved_settings.get("providers", [])
                                    if item.get("id") == active_provider_id), None)
            application.state.active_provider_applied = True
            if active_provider_id:
                try:
                    if active_provider is None or application.state.stella_service is None:
                        application.state.active_provider_applied = False
                    else:
                        await run_in_threadpool(apply_active_provider_config, application.state.stella_service,
                                                application.state.desktop, active_provider)
                except Exception as exc:
                    application.state.active_provider_applied = False
                    logger.warning("active_provider_restore_failed error_type=%s", type(exc).__name__)
                if not application.state.active_provider_applied:
                    logger.warning("active_provider_restore_unavailable")
        runtime = application.state.stella_runtime
        if runtime is not None and getattr(runtime, "store", None) is not None and getattr(runtime, "data_dir", None):
            from app import person_scope
            # D24 §6.1: merge private + group into one person scope before anything runs;
            # a failure keeps the app up for diagnostics but stops channels and background work.
            application.state.data_upgrade = await run_in_threadpool(person_scope.run_startup_migration, runtime)
            from app.link_fetch import purge_failed_cache
            # K56: link failures used to be cached for 24 hours; drop the old ones.
            await run_in_threadpool(purge_failed_cache, runtime.data_dir)
            # D28 §3.9 (K58): stella-video-* folders a crash left in %TEMP%; only that prefix.
            from app.bilibili_video import cleanup_stale
            await run_in_threadpool(cleanup_stale)
        await application.state.restart_jobs.recover_interrupted()
        if (application.state.data_imports is not None and getattr(runtime, "data_dir", None) is not None
                and getattr(runtime, "store", None) is not None):
            from app import data_import
            # N8 §7: an import interrupted by a process exit never committed (or committed with its audit).
            await run_in_threadpool(data_import.recover, runtime.store, runtime.data_dir)
        if application.state.event_feed is not None:
            await application.state.event_feed.start()
        from app.person_scope import upgrade_failed
        from app.setup_state import setup_required
        # N13 K70b: no role yet, so no channel; the scheduler skips the placeholder per tick.
        upgrade_blocked = upgrade_failed(application) or setup_required(application)
        if application.state.channel_manager is not None and not upgrade_blocked:
            # D16: 「这就是我」's minimum tier applies in desktop-local too.
            await run_in_threadpool(application.state.channel_manager.sync_relationship_min_tiers)
            # D24: group names for memory origins.
            await run_in_threadpool(application.state.channel_manager.refresh_origin_labels)
        if (application.state.channel_autostart and application.state.channel_manager is not None
                and not upgrade_blocked):
            # N8 §2.2: desktop-full only from complete saved settings; any failure
            # leaves desktop-local with channels=false before ready is reported.
            await application.state.channel_manager.startup()
        scheduler = None
        if application.state.stella_runtime is not None:
            from app import model_schedule
            # N9 §10: an interrupted generation is failed, never re-run.
            await model_schedule.recover(application)
            if application.state.schedule_tasks and not upgrade_blocked:
                # N7 §4 exception: 04:00 generation, startup catch-up and
                # commitment reschedule also run in desktop-local.
                scheduler = model_schedule.start_scheduler(application)
        diagnostic_sync = None
        if application.state.stella_runtime is not None and application.state.diagnostic_sync_seconds:
            from app import diagnostic_sync as diagnostic_sync_module
            # K27: warnings reach the disk without anyone opening the diagnostics page.
            diagnostic_sync = asyncio.create_task(diagnostic_sync_module.run(application))
        try:
            yield
        finally:
            if diagnostic_sync is not None:
                diagnostic_sync.cancel()
                await asyncio.gather(diagnostic_sync, return_exceptions=True)
                from app import diagnostic_sync as diagnostic_sync_module
                await diagnostic_sync_module.sync_once(application)
            if scheduler is not None:
                scheduler.cancel()
                await asyncio.gather(scheduler, return_exceptions=True)
            if application.state.event_feed is not None:
                await application.state.event_feed.stop()
            if application.state.data_imports is not None:
                await application.state.data_imports.drain()

    app = FastAPI(title="Stella Desktop API", version="0.1.0", lifespan=lifespan)
    app.state.stella_service = stella_service
    app.state.stella_runtime = service_runtime if service_runtime is not None else stella_runtime
    app.state.api_key = configured_key
    app.state.active_provider_applied = None
    app.state.restore_coordinator = getattr(stella_service, "restore_database_backup", None)
    maintenance_condition = asyncio.Condition()
    maintenance = {"active": False, "inflight": 0}

    async def enter_database_maintenance() -> None:
        async with maintenance_condition:
            if maintenance["active"]:
                raise RuntimeError("database_maintenance_already_active")
            maintenance["active"] = True
            try:
                await maintenance_condition.wait_for(lambda: maintenance["inflight"] == 0)
            except BaseException:
                maintenance["active"] = False
                maintenance_condition.notify_all()
                raise

    async def exit_database_maintenance() -> None:
        async with maintenance_condition:
            maintenance["active"] = False
            maintenance_condition.notify_all()

    app.state.enter_database_maintenance = enter_database_maintenance
    app.state.database_maintenance_active = lambda: maintenance["active"]
    app.state.diagnostic_sync_seconds = 30.0
    app.state.exit_database_maintenance = exit_database_maintenance
    bind_maintenance = getattr(stella_service, "bind_database_maintenance", None)
    if callable(bind_maintenance):
        bind_maintenance(enter_database_maintenance, exit_database_maintenance)
    app.state.started_monotonic = time.monotonic()
    app.state.desktop = DesktopStore(app.state.stella_runtime, encryption_key=desktop_encryption_key) if app.state.stella_runtime else None
    app.state.restart_jobs = RestartJobManager(app)
    app.state.role_registry = (RoleRegistryStore(app.state.stella_runtime)
                               if app.state.stella_runtime is not None else None)
    app.state.role_switch_coordinator = (RoleSwitchCoordinator(app)
                                         if app.state.stella_runtime is not None else None)
    app.state.runtime_log_buffer = install_runtime_log_capture()

    # 仅供测试注入模拟传输；生产默认使用标准 HTTPX transport。
    app.state.provider_test_transport = None
    app.state.provider_test_timeout_seconds = 8.0
    # Test generation goes through relays and thinking models: it gets its own, longer budget.
    app.state.provider_generation_timeout_seconds = 30.0
    # N12 §2: the image test draws twice (generations, then edits); both share this budget.
    app.state.image_provider_test_timeout_seconds = 120.0
    app.state.image_transport = None  # tests inject a fake image upstream for drawing
    from app.role_ai import configured_timeout
    app.state.role_ai_transport = None
    app.state.role_ai_timeout_seconds = configured_timeout()
    app.state.schedule_tasks = schedule_tasks
    app.state.channel_autostart = channel_autostart
    from app.person_scope import PersonScopeMiddleware, ok_state
    app.state.data_upgrade = ok_state()  # D24 §6.1; replaced by the startup migration's result
    app.state.event_feed = EventFeed(app) if app.state.stella_runtime is not None else None
    app.state.channel_manager = ChannelManager(app) if app.state.stella_runtime is not None else None
    app.state.data_imports = DataImportManager(app) if app.state.stella_runtime is not None else None
    app.state.wechat_bridge = None  # tests inject a fake bridge; default is the vendored one
    app.state.channel_clock = None
    app.state.schedule_clock = None  # tests inject a fixed clock
    app.state.schedule_tick_seconds = 60.0
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    # D24 §7: scope_id may be omitted; v1.1.8 aliases read as wechatauto.
    app.add_middleware(PersonScopeMiddleware, api_app=app, prefix=API_PREFIX)
    from app import setup_state
    # N13 K70b: the placeholder runtime only serves setup routes; registered inside the API-key check.
    setup_state.install(app)

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request_id_for(request)
        if request.url.path.startswith(f"{API_PREFIX}/"):
            expected_key = request.app.state.api_key
            supplied_key = request.headers.get("X-API-Key", "")
            if expected_key is None:
                return error_response(request, 503, code="SERVICE_UNAVAILABLE")
            if not hmac.compare_digest(supplied_key.encode("utf-8"), expected_key.encode("utf-8")):
                return error_response(request, 401, code="UNAUTHORIZED")
            is_restore = (
                request.method == "POST"
                and request.url.path.startswith(f"{API_PREFIX}/config/backup/")
                and request.url.path.endswith("/restore")
            )
            if not is_restore:
                async with maintenance_condition:
                    if maintenance["active"]:
                        return error_response(request, 503, code="SERVICE_UNAVAILABLE")
                    maintenance["inflight"] += 1
                try:
                    response = await call_next(request)
                finally:
                    async with maintenance_condition:
                        maintenance["inflight"] -= 1
                        maintenance_condition.notify_all()
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        if (request.url.path.startswith(f"{API_PREFIX}/") and response.status_code >= 400
                and not response.headers.get("content-type", "").startswith("application/json")):
            response = error_response(request, response.status_code)
        response.headers["X-Request-ID"] = request_id
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(LOCAL_FRONTEND_ORIGINS),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", "X-Request-ID", "Last-Event-ID"],
        # Tauri WebView（http://tauri.localhost）访问 sidecar 是跨源请求，不列出就读不到下载文件名和素材版本（F14-B1）
        expose_headers=["X-Request-ID", "Content-Disposition", "ETag", "X-Stella-Stickers-Skipped"],
    )

    @app.middleware("http")
    async def api_error_envelope_outer(request: Request, call_next):
        request_id = request_id_for(request)
        response = await call_next(request)
        if (request.url.path.startswith(f"{API_PREFIX}/") and response.status_code >= 400
                and not response.headers.get("content-type", "").startswith("application/json")):
            response = error_response(request, response.status_code)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.middleware("http")
    async def request_log_context(request: Request, call_next):
        token = REQUEST_ID_CONTEXT.set(request_id_for(request))
        try:
            return await call_next(request)
        finally:
            REQUEST_ID_CONTEXT.reset(token)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = _validation_details(exc.errors())
        if request.url.path in {f"{API_PREFIX}/diagnostics/logs", f"{API_PREFIX}/diagnostics/logs/stream",
                                f"{API_PREFIX}/diagnostics/export"}:
            location = details[0]["loc"] if details else []
            field = next((part for part in location if part not in {"query", "header", "body", "path"}
                          and isinstance(part, str)), "field")
            details = {"field": field, "issues": details}
        return error_response(request, 422, code="INVALID_INPUT",
                              details=details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = detail.get("code") if isinstance(detail.get("code"), str) and detail["code"] else None
        details = {key: value for key, value in detail.items() if key not in {"code", "message"}}
        return error_response(request, exc.status_code, code=code, details=details,
                              headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled_request_error error_type=%s", type(exc).__name__)
        return error_response(request, 500, code="INTERNAL_ERROR")

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.router.routes.extend(_api_routes_for(app))
    return app


# Register static/nested relationship routes before /contacts/{contact_id}.
_API_ROUTERS = (
    status_router, memory_router, beliefs_router, settings_router,
    relationships_router, contacts_router, companion_router, contact_impression_router,
    sticker_draw_router, surfing_router, bilibili_login_router, video_input_test_router, stickers_router, sticker_style_router, roles_router, role_studio_router, role_notebook_router, role_generation_router, role_voice_upgrade_router, model_schedule_router,
    diagnostics_router, channels_router, events_router, data_imports_router,
    backups_router, system_router,
)
_API_ROUTE_TEMPLATES: tuple[Any, ...] | None = None


def _api_routes_for(app: FastAPI) -> list[Any]:
    """Routes equivalent to ``app.include_router`` for every API router.

    ``include_router`` rebuilds each route's dependant graph and pydantic
    response fields; with hundreds of apps per test run that dominated the
    gate. Build the templates once, then give each app shallow copies whose
    request handler is rebound to that app as dependency-overrides provider,
    exactly as ``app.include_router`` would.
    """
    global _API_ROUTE_TEMPLATES
    if _API_ROUTE_TEMPLATES is None:
        template = APIRouter()
        for router in _API_ROUTERS:
            template.include_router(router, prefix=API_PREFIX)
        _API_ROUTE_TEMPLATES = tuple(template.routes)
    routes = []
    for template_route in _API_ROUTE_TEMPLATES:
        route = copy.copy(template_route)
        if isinstance(route, APIRoute):
            route.dependency_overrides_provider = app
            route.app = request_response(route.get_route_handler())
        routes.append(route)
    return routes


app = create_app()
