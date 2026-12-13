from __future__ import annotations

import json
import asyncio
import logging
import time
from contextvars import ContextVar
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import desktop_for, envelope, timestamp
from app.errors import error_response
from app.schemas import ActiveProviderInput, ApiPatch, ProviderCreate, ProviderPatch, ProviderTestInput, UnsavedProviderTestInput, SettingsPatch

router = APIRouter(prefix="/settings", tags=["settings"])
provider_logger = logging.getLogger("stella_desktop_api.provider")


def _install_probe_log_factory():
    previous = logging.getLogRecordFactory()
    existing = getattr(previous, "_stella_probe_context", None)
    if existing is not None:
        return existing
    context = ContextVar("provider_probe_http_logging", default=False)

    def factory(*args, **kwargs):
        # Capture both objects in a closure: module reload must neither repoint
        # the previous factory at ourselves nor detach the active ContextVar.
        record = previous(*args, **kwargs)
        if context.get() and (record.name == "httpx" or record.name.startswith("httpx.")
                              or record.name == "httpcore" or record.name.startswith("httpcore.")):
            record.msg, record.args = "provider_probe_http_event", ()
            record.exc_info, record.exc_text, record.stack_info = None, None, None
        return record

    factory._stella_probe_context = context
    logging.setLogRecordFactory(factory)
    return context


_probe_http_logging = _install_probe_log_factory()

ADVANCED_SETTING_STATUS = {
    "logLevel": {"applied": True, "requires_restart": False, "supported": True},
    "enableCache": {"applied": False, "requires_restart": False, "supported": False},
    "cacheTTL": {"applied": False, "requires_restart": False, "supported": False},
    "enableMetrics": {"applied": False, "requires_restart": False, "supported": False},
    "autoBackup": {"applied": False, "requires_restart": False, "supported": False},
}


REPLY_TIMEOUT_FLOOR_SECONDS = 60.0


def apply_active_provider_config(service, store, config):
    if service is None:
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    if config is None:
        clear = getattr(service, "clear_active_text_provider", None)
        if not callable(clear):
            raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
        return clear()
    activate = getattr(service, "set_active_text_provider", None)
    if not callable(activate):
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    from stella.providers import OpenAICompatibleProvider

    current = service.text_provider_snapshot().provider
    provider = OpenAICompatibleProvider(
        config["endpoint"],
        store.cipher.decrypt(config["apiKey"]) if config.get("apiKey") else "",
        # v1.1.6 K27: the reply chain gets at least 60 s (slow relays answer in ~25 s).
        timeout_seconds=max(REPLY_TIMEOUT_FLOOR_SECONDS, float(getattr(current, "timeout_seconds", 90.0) or 90.0)),
        retry_attempts=getattr(current, "retry_attempts", 2),
        retry_backoff_seconds=getattr(current, "retry_backoff_seconds", 1.0),
    )
    return activate(provider, config["selected_model"], config["id"])


def runtime_provider_callback(request: Request, store):
    service = getattr(request.app.state, "stella_service", None)

    def apply(config):
        try:
            result = apply_active_provider_config(service, store, config)
        except Exception:
            request.app.state.active_provider_applied = False
            raise
        request.app.state.active_provider_applied = True
        return result

    return apply


def _apply_log_level(level: str) -> None:
    import logging

    levels = {"debug": logging.DEBUG, "info": logging.INFO,
              "warn": logging.WARNING, "error": logging.ERROR}
    logging.getLogger().setLevel(levels.get(level, logging.INFO))


def _settings_status(value: dict, request: Request) -> dict:
    active_id = value.get("active_provider_id")
    provider = next((item for item in value.get("providers", []) if item.get("id") == active_id), None)
    applied = active_id is None or getattr(request.app.state, "active_provider_applied", False) is True
    return {"applied": applied, "requires_restart": False,
            "api": {**value.get("api", {}), "apiKey": "",
                    "apiKeyConfigured": bool(getattr(request.app.state, "api_key", None))},
            "active_provider_id": active_id, "active_model": provider.get("selected_model") if provider else None,
            "advanced_status": ADVANCED_SETTING_STATUS}


@router.get("")
async def get_settings(request: Request):
    store = desktop_for(request)
    value = await run_in_threadpool(store.public_settings)
    return envelope(request, {**value, **_settings_status(value, request)})


@router.post("")
async def update_settings(payload: SettingsPatch, request: Request):
    store = desktop_for(request)
    patch = payload.model_dump(exclude_unset=True)
    if payload.providers is not None:
        providers = []
        for provider in payload.providers:
            value = provider.model_dump()
            if "selected_model" not in provider.model_fields_set:
                value.pop("selected_model", None)
            if "kind" not in provider.model_fields_set:
                value.pop("kind", None)  # an existing provider keeps its kind (N12 §2)
            providers.append(value)
        patch["providers"] = providers
    callback = runtime_provider_callback(request, store)
    value = await run_in_threadpool(store.update_settings, patch, on_active_provider_change=callback)
    if payload.advanced is not None and payload.advanced.logLevel is not None:
        _apply_log_level(payload.advanced.logLevel)
    return envelope(request, {**value, **_settings_status(value, request)})


@router.put("/active-provider")
async def set_active_provider(payload: ActiveProviderInput, request: Request):
    store = desktop_for(request)
    service = getattr(request.app.state, "stella_service", None)
    if not callable(getattr(service, "set_active_text_provider", None)):
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    callback = runtime_provider_callback(request, store)
    value = await run_in_threadpool(store.set_active_provider, payload.provider_id,
                                    on_active_provider_change=callback)
    return envelope(request, {"provider_id": payload.provider_id, "model": value["selected_model"],
                              "applied": True, "requires_restart": False})


@router.put("/active-image-provider")
async def set_active_image_provider(payload: ActiveProviderInput, request: Request):
    """N12 §2: the image provider in use, independent of the chat one."""
    value = await run_in_threadpool(desktop_for(request).set_active_image_provider, payload.provider_id)
    test = (value.get("last_tests") or {}).get("image") or {}
    return envelope(request, {"provider_id": payload.provider_id, "model": value["selected_model"],
                              "generations_ok": test.get("generations_ok") is True,
                              "edits_ok": test.get("edits_ok") is True,
                              "applied": True, "requires_restart": False})


@router.delete("/active-image-provider")
async def clear_active_image_provider(request: Request):
    await run_in_threadpool(desktop_for(request).clear_active_image_provider)
    return envelope(request, {"provider_id": None, "applied": True, "requires_restart": False})


@router.post("/api")
async def update_api(payload: ApiPatch, request: Request):
    value = await run_in_threadpool(desktop_for(request).update_settings, {"api": payload.model_dump(exclude_unset=True)})
    return envelope(request, {**value["api"], "apiKeyConfigured": bool(getattr(request.app.state, "api_key", None)),
                              "applied": True, "requires_restart": False})


@router.post("/providers", status_code=201)
async def create_provider(payload: ProviderCreate, request: Request):
    store = desktop_for(request)
    value = await run_in_threadpool(store.provider, payload.id, payload.model_dump(), create=True)
    return envelope(request, {**value, "applied": True, "requires_restart": False})


@router.post("/providers/test")
async def test_unsaved_provider(payload: UnsavedProviderTestInput, request: Request):
    key = payload.apiKey
    if payload.provider_id is not None:
        store = desktop_for(request)
        try:
            saved = await run_in_threadpool(store.provider, payload.provider_id)
        except HTTPException as exc:
            if exc.status_code == 404:
                raise HTTPException(404, detail={"code": "PROVIDER_NOT_FOUND"}) from None
            raise
    if key is None:
        # Compare the submitted string, before validate_endpoint normalizes a slash.
        submitted = (await request.json())["endpoint"]
        if payload.provider_id is None or submitted != saved["endpoint"]:
            raise HTTPException(422, detail={"code": "API_KEY_REQUIRED"})
        key = await run_in_threadpool(store.cipher.decrypt, saved["apiKey"]) if saved.get("apiKey") else ""
    result = await probe_configuration(payload.endpoint, key, payload.selected_model, payload.mode,
                                       request.app.state.provider_test_transport,
                                       probe_timeout(request, payload.mode))
    if payload.mode == "models":
        result.pop("generation_tested")
        result["models"] = [{"id": item, "name": item} for item in result["models"]]
    return envelope(request, result)


@router.put("/providers/{provider_id}")
async def update_provider(provider_id: str, payload: ProviderPatch, request: Request):
    store = desktop_for(request)
    value = await run_in_threadpool(store.provider, provider_id, payload.model_dump(exclude_unset=True),
                                    on_active_provider_change=runtime_provider_callback(request, store))
    return envelope(request, {**value, "applied": True, "requires_restart": False})


@router.delete("/providers/{provider_id}")
async def delete_provider(provider_id: str, request: Request):
    store = desktop_for(request)
    value = await run_in_threadpool(store.provider, provider_id, delete=True)
    return envelope(request, {**value, "applied": True, "requires_restart": False})


@router.get("/providers/{provider_id}")
async def get_provider(provider_id: str, request: Request):
    store = desktop_for(request)
    value = await run_in_threadpool(store.provider, provider_id, public=True)
    return envelope(request, value)


def models_url(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    path = parsed.path.rstrip("/")
    if not path:
        path = "/v1"
    for suffix in ("/chat/completions", "/embeddings", "/models"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parsed.scheme, parsed.netloc, path + "/models", "", ""))


def completions_url(endpoint: str) -> str:
    models = urlsplit(models_url(endpoint))
    return urlunsplit((models.scheme, models.netloc,
                       models.path.removesuffix("/models") + "/chat/completions", "", ""))


def upstream_error_code(status: int) -> str:
    return (
        "UPSTREAM_UNAUTHORIZED" if status in {401, 403} else
        "UPSTREAM_NOT_FOUND" if status == 404 else
        "UPSTREAM_RATE_LIMITED" if status == 429 else
        "UPSTREAM_SERVER_ERROR" if 500 <= status <= 599 else
        "UPSTREAM_INVALID_RESPONSE"
    )


async def probe_configuration(endpoint: str, key: str, model: str | None, mode: str,
                              transport, timeout: float, *, provider_id: str | None = None) -> dict:
    token = _probe_http_logging.set(True)
    try:
        return await _probe_configuration(endpoint, key, model, mode, transport, timeout, provider_id=provider_id)
    finally:
        _probe_http_logging.reset(token)




def probe_timeout(request: Request, mode: str) -> float:
    """Listing models stays short (8 s); a test generation through relays may need up to 30 s."""
    state = request.app.state
    return state.provider_generation_timeout_seconds if mode == "generation" else state.provider_test_timeout_seconds


async def _probe_configuration(endpoint, key, model, mode, transport, timeout, *, provider_id=None):
    """Bounded HTTP probe with no storage/runtime access or upstream text logging."""
    started = time.monotonic()
    event = "provider_generation_probe" if mode == "generation" else "provider_models_probe"

    def elapsed():
        return max(0, int((time.monotonic() - started) * 1000))

    def fail(status, code, *, upstream_status=None, extra=None):
        detail = {"code": code, "reachable": False, "latency_ms": elapsed(), **(extra or {})}
        log = {"error_code": code, "elapsed_ms": detail["latency_ms"], **(extra or {})}
        if upstream_status is not None:
            detail["upstream_status"] = upstream_status
            log["upstream_status"] = upstream_status
        # Unsaved input is never copied into logs, including user-controlled IDs.
        if provider_id and (not key or key not in provider_id):
            log["provider_id"] = provider_id
        provider_logger.warning(event + "_failed", extra=log)
        return HTTPException(status, detail=detail)

    if mode == "generation" and not model:
        raise fail(422, "MODEL_NOT_SELECTED")
    # A malicious form can repeat the credential in an endpoint or selected model.
    # Reject before httpx has a chance to log that URL, or we return that model.
    if key and any(key in value for value in (endpoint, model or "")):
        raise fail(422, "INVALID_INPUT")
    if any(ord(char) < 32 or ord(char) > 126 for char in key):
        raise fail(422, "INVALID_INPUT")
    if mode == "generation":
        return await _probe_generation(endpoint, key, model, transport, timeout, provider_id, fail, elapsed, event)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        deadline = time.monotonic() + timeout
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout), follow_redirects=False,
                                         trust_env=False, transport=transport) as client:
                async with client.stream("GET", models_url(endpoint), headers=headers) as response:
                    if not 200 <= response.status_code < 300:
                        code = upstream_error_code(response.status_code)
                        raise fail(502, code, upstream_status=response.status_code,
                                   extra={"reason": "http_status"} if code == "UPSTREAM_INVALID_RESPONSE" else None)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        if time.monotonic() > deadline:
                            raise TimeoutError()
                        raw.extend(chunk)
                        if len(raw) > 1_048_576:
                            raise fail(502, "UPSTREAM_INVALID_RESPONSE", upstream_status=response.status_code,
                                       extra={"reason": "too_large"})
                    try:
                        value = json.loads(raw)
                    except (ValueError, UnicodeError, RecursionError):
                        raise fail(502, "UPSTREAM_INVALID_RESPONSE", upstream_status=response.status_code,
                                   extra={"reason": "not_json"}) from None
                    log = {"http_status": response.status_code, "elapsed_ms": elapsed()}
                    if provider_id and (not key or key not in provider_id):
                        log["provider_id"] = provider_id
                        log["model"] = model
                    if not isinstance(value, dict) or not isinstance(value.get("data"), list):
                        raise fail(502, "UPSTREAM_INVALID_RESPONSE", upstream_status=response.status_code,
                                   extra={"reason": "model_list"})
                    models = sorted({item["id"].strip() for item in value["data"]
                                     if isinstance(item, dict) and isinstance(item.get("id"), str)
                                     and item["id"].strip()})
                    if len(models) > 10000 or any(len(item) > 256 or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in item)
                                                  or (key and key in item) for item in models):
                        raise fail(502, "UPSTREAM_INVALID_RESPONSE", upstream_status=response.status_code,
                                   extra={"reason": "model_list"})
                    result = {"reachable": True, "models": models, "modelCount": len(models),
                              "tested": "models", "generation_tested": False}
                    log["model_count"] = len(models)
                    provider_logger.info(event + "_succeeded", extra=log)
                    return {**result, "latency_ms": elapsed()}
    except (httpx.TimeoutException, TimeoutError):
        raise fail(504, "UPSTREAM_TIMEOUT") from None
    except (httpx.HTTPError, ValueError, UnicodeError):
        raise fail(502, "UPSTREAM_UNREACHABLE") from None


async def _probe_generation(endpoint, key, model, transport, timeout, provider_id, fail, elapsed, event):
    """K6: 测试生成 goes through role_ai's compat layer with the real request shape
    (streaming, structured {"ok":true} prompt, no max_tokens). Passing it means real
    generation can read this provider's replies too."""
    from app import role_ai
    snapshot = role_ai.ProviderSnapshot(provider_id or "", model, completions_url(endpoint), key)
    shape = role_ai.ResponseShape()
    try:
        await role_ai.probe_generation(snapshot, transport, timeout, shape)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        raise fail(exc.status_code, detail.get("code") or "UPSTREAM_INVALID_RESPONSE",
                   upstream_status=detail.get("upstream_status"),
                   extra={name: detail[name] for name in ("reason", "finish_reason") if isinstance(detail.get(name), str)}) from None
    log = {"elapsed_ms": elapsed(), "generation_ok": True, "streamed": shape.streamed,
           "frames": shape.frames, "done_received": shape.done_received, "content_kind": shape.content_kind,
           "has_reasoning": shape.has_reasoning}
    if shape.content_type:
        log["content_type"] = shape.content_type
    if shape.finish_reason:
        log["finish_reason"] = shape.finish_reason
    for name in ("prompt_tokens", "completion_tokens"):
        if getattr(shape, name) is not None:
            log[name] = getattr(shape, name)
    if provider_id and (not key or key not in provider_id):
        log["provider_id"] = provider_id
        log["model"] = model
    provider_logger.info(event + "_succeeded", extra=log)
    return {"reachable": True, "model": model, "generation_ok": True, "latency_ms": elapsed()}


async def _probe_saved(store, provider_id, mode, transport, timeout):
    try:
        provider = await run_in_threadpool(store.provider, provider_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, detail={"code": "PROVIDER_NOT_FOUND"}) from None
        raise
    fingerprint = store.provider_test_fingerprint(provider)
    key = await run_in_threadpool(store.cipher.decrypt, provider["apiKey"]) if provider.get("apiKey") else ""
    try:
        result = await probe_configuration(provider["endpoint"], key, provider.get("selected_model"), mode,
                                           transport, timeout, provider_id=provider_id)
    except HTTPException as exc:
        if exc.detail.get("code") != "MODEL_NOT_SELECTED":
            exc.provider_test_fingerprint = fingerprint
        raise
    return {**result, "id": provider_id, "_provider_test_fingerprint": fingerprint}


async def probe_provider(store, provider_id: str, transport, timeout: float) -> dict:
    return await _probe_saved(store, provider_id, "models", transport, timeout)


async def probe_provider_generation(store, provider_id: str, transport, timeout: float) -> dict:
    return await _probe_saved(store, provider_id, "generation", transport, timeout)


@router.get("/providers/{provider_id}/models")
async def get_provider_models(provider_id: str, request: Request):
    value = await run_recorded_probe(provider_id, "models", request)
    if not isinstance(value, dict):
        return value
    return envelope(request, {"provider_id": provider_id,
                              "models": [{"id": model, "name": model} for model in value["models"]]})


@router.post("/providers/{provider_id}/test")
async def test_provider(provider_id: str, payload: ProviderTestInput, request: Request):
    from app.desktop import provider_kind
    try:
        saved = await run_in_threadpool(desktop_for(request).provider, provider_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(404, detail={"code": "PROVIDER_NOT_FOUND"}) from None
        raise
    kind = provider_kind(saved)
    # N12 §2: an image provider has no chat generation, a chat provider no image test.
    if (payload.mode == "image") != (kind == "image") and payload.mode != "models":
        raise HTTPException(422, detail={"code": "INVALID_INPUT", "field": "mode"})
    if payload.mode == "image":
        from app.image_test import run_image_test
        return await run_image_test(provider_id, request)
    value = await run_recorded_probe(provider_id, payload.mode, request)
    if not isinstance(value, dict):
        return value
    if payload.mode == "generation":
        return envelope(request, {"reachable": True, "latency_ms": value["latency_ms"],
                                  "model": value["model"], "generation_ok": True})
    return envelope(request, {"id": provider_id, "reachable": True,
                              "modelCount": value["modelCount"], "tested": "models",
                              "generation_tested": False, "latency_ms": value["latency_ms"]})


async def run_recorded_probe(provider_id: str, mode: str, request: Request):
    started = time.monotonic()
    store = desktop_for(request)
    try:
        if mode == "generation":
            value = await probe_provider_generation(
                store, provider_id, request.app.state.provider_test_transport,
                probe_timeout(request, "generation"),
            )
        else:
            value = await probe_provider(store, provider_id,
                                         request.app.state.provider_test_transport,
                                         request.app.state.provider_test_timeout_seconds)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if detail.get("code") not in {
            "PROVIDER_NOT_FOUND", "UPSTREAM_UNAUTHORIZED", "UPSTREAM_NOT_FOUND",
            "UPSTREAM_RATE_LIMITED", "UPSTREAM_SERVER_ERROR", "UPSTREAM_INVALID_RESPONSE",
            "UPSTREAM_TIMEOUT", "UPSTREAM_UNREACHABLE", "MODEL_NOT_SELECTED",
            "UPSTREAM_OUTPUT_TRUNCATED", "AI_OUTPUT_INVALID",
        }:
            raise
        fingerprint = getattr(exc, "provider_test_fingerprint", None)
        if fingerprint is not None:
            record = {
                "reachable": False,
                "tested": mode,
                **({"generation_ok": False} if mode == "generation" else {}),
                "code": detail.get("code"),
                "checked_at": timestamp(),
                "latency_ms": detail.get("latency_ms", 0),
            }
            if isinstance(detail.get("upstream_status"), int):
                record["upstream_status"] = detail["upstream_status"]
            await run_in_threadpool(store.record_provider_test, provider_id, fingerprint, record)
        return error_response(request, exc.status_code, code=detail.get("code"),
                              details={key: value for key, value in detail.items() if key != "code"})
    fingerprint = value.pop("_provider_test_fingerprint")
    checked_at = timestamp()
    latency_ms = max(0, int((time.monotonic() - started) * 1000))
    record = {
        "reachable": True,
        "tested": mode,
        "checked_at": checked_at,
        "latency_ms": latency_ms,
    }
    if mode == "generation":
        record.update({"model": value["model"], "generation_ok": True})
    else:
        record["model_count"] = value["modelCount"]
    await run_in_threadpool(store.record_provider_test, provider_id, fingerprint, record)
    return {**value, "latency_ms": latency_ms}


@router.get("/{key}")
async def get_group(key: str, request: Request):
    store = desktop_for(request)
    if key not in {"api", "providers", "advanced"}:
        raise HTTPException(404, "Settings group not found")
    settings = await run_in_threadpool(store.public_settings)
    if key == "api":
        return envelope(request, {**settings[key],
                                  "apiKeyConfigured": bool(getattr(request.app.state, "api_key", None))})
    if key == "advanced":
        return envelope(request, {**settings[key], "status": ADVANCED_SETTING_STATUS})
    return envelope(request, settings[key])
