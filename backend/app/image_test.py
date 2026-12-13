"""N12 §2 「测试生成一张」：generations → edits → 透明检查，结果存进 ``last_tests.image``。"""
from __future__ import annotations

import logging
import time

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import desktop_for, envelope, timestamp
from app.errors import error_response
from app.image_provider import ImageSnapshot, probe_image_provider
from app.schemas import validate_endpoint

logger = logging.getLogger("stella_desktop_api.provider.image")
EVENT = "image_provider_test_finished"


def snapshot_for(store, provider: dict) -> ImageSnapshot:
    """Decrypt once and refuse a credential that would leak into a URL or header."""
    model = provider.get("selected_model")
    if not isinstance(model, str) or not model.strip():
        raise HTTPException(422, detail={"code": "MODEL_NOT_SELECTED"})
    key = store.cipher.decrypt(provider["apiKey"]) if provider.get("apiKey") else ""
    try:
        endpoint = validate_endpoint(provider["endpoint"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, detail={"code": "INVALID_INPUT"}) from None
    if key and (key in endpoint or key in model):
        raise HTTPException(422, detail={"code": "INVALID_INPUT"})
    if any(not 0x21 <= ord(char) <= 0x7E for char in key):
        raise HTTPException(422, detail={"code": "INVALID_INPUT"})
    return ImageSnapshot(provider["id"], model, endpoint, key)


def _log(provider_id: str, key: str, fields: dict, *, ok: bool) -> None:
    extra = dict(fields)
    if provider_id and (not key or key not in provider_id):
        extra["provider_id"] = provider_id
    (logger.info if ok else logger.warning)(EVENT, extra=extra)


async def run_image_test(provider_id: str, request: Request):
    from app.api.v1.routes.settings import _probe_http_logging
    store = desktop_for(request)
    started = time.monotonic()
    provider = await run_in_threadpool(store.provider, provider_id)
    fingerprint = store.provider_test_fingerprint(provider)
    try:
        snapshot = await run_in_threadpool(snapshot_for, store, provider)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return error_response(request, exc.status_code, code=detail.get("code"))
    transport = request.app.state.provider_test_transport
    timeout = request.app.state.image_provider_test_timeout_seconds
    token = _probe_http_logging.set(True)
    try:
        result = await probe_image_provider(snapshot, transport, timeout)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = detail.get("code") or "UPSTREAM_INVALID_RESPONSE"
        latency = max(0, int((time.monotonic() - started) * 1000))
        record = {"reachable": False, "tested": "image", "generations_ok": False, "edits_ok": False,
                  "transparent": False, "code": code, "checked_at": timestamp(), "latency_ms": latency}
        log = {"step": "generations", "error_code": code, "elapsed_ms": latency, "model": snapshot.model,
               "generations_ok": False, "edits_ok": False, "transparent": False}
        public = {"latency_ms": latency, "generations_ok": False, "edits_ok": False, "transparent": False}
        if isinstance(detail.get("upstream_status"), int):
            record["upstream_status"] = log["upstream_status"] = public["upstream_status"] = detail["upstream_status"]
        if isinstance(detail.get("reason"), str):
            record["reason"] = log["reason"] = public["reason"] = detail["reason"]
        await run_in_threadpool(store.record_provider_test, provider_id, fingerprint, record)
        _log(provider_id, snapshot.key, log, ok=False)
        return error_response(request, exc.status_code, code=code, details=public)
    finally:
        _probe_http_logging.reset(token)
    latency = max(0, int((time.monotonic() - started) * 1000))
    checked_at = timestamp()
    record = {"reachable": True, "tested": "image", "model": snapshot.model, "checked_at": checked_at,
              "latency_ms": latency, "generations_ok": True, "edits_ok": result["edits_ok"],
              "transparent": result["transparent"]}
    log = {"step": "edits", "elapsed_ms": latency, "model": snapshot.model, "generations_ok": True,
           "edits_ok": result["edits_ok"], "transparent": result["transparent"],
           "retried": result["retried_without_optional"], "content_kind": result["payload"] or "missing"}
    edits_error = result.get("edits_error") or {}
    if edits_error.get("code"):
        record["code"] = log["error_code"] = edits_error["code"]
        for name in ("reason", "upstream_status"):
            if name in edits_error:
                record[name] = log[name] = edits_error[name]
    await run_in_threadpool(store.record_provider_test, provider_id, fingerprint, record)
    ok = result["edits_ok"] and result["transparent"]
    _log(provider_id, snapshot.key, log, ok=ok)
    public = {"mode": "image", "ok": ok, "latency_ms": latency, "tested_at": checked_at,
              "generations_ok": True, "edits_ok": result["edits_ok"], "transparent": result["transparent"]}
    if record.get("code"):
        public["error_code"] = record["code"]
    return envelope(request, public)
