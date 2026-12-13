import asyncio

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app as _create_app

TEST_API_KEY = "test-api-key-" + "x" * 40


def create_app(**kwargs):
    kwargs.setdefault("api_key", TEST_API_KEY)
    return _create_app(**kwargs)


def authorized_client(app, **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    headers.setdefault("X-API-Key", TEST_API_KEY)
    return _TestClient(app, headers=headers, **kwargs)


class FakeService:
    def status(self):
        return {
            "running": True,
            "received_count": 3,
            "failed_count": 0,
            "capabilities": {"overall": "ready"},
        }


class FailingService:
    def status(self):
        raise RuntimeError("core status unavailable")


def test_status_reports_unavailable_core_without_claiming_system_is_healthy():
    response = authorized_client(create_app(), base_url="http://127.0.0.1").get("/api/v1/status")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["data"]["status"] == "degraded"
    assert body["data"]["stella_service"] == {"state": "unavailable", "details": None}
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"]


def test_status_includes_injected_service_status():
    response = authorized_client(create_app(stella_service=FakeService()), base_url="http://127.0.0.1").get("/api/v1/status")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["status"] == "ok"
    assert body["data"]["stella_service"]["state"] == "running"
    assert body["data"]["stella_service"]["details"]["received_count"] == 3


def test_status_is_degraded_when_service_runs_with_degraded_capabilities():
    service = FakeService()
    service.status = lambda: {
        "running": True,
        "capabilities": {"overall": "degraded"},
    }

    response = authorized_client(create_app(stella_service=service), base_url="http://127.0.0.1").get("/api/v1/status")

    assert response.status_code == 200
    assert response.json()["data"]["status"] == "degraded"
    assert response.json()["data"]["stella_service"]["state"] == "running"


def test_status_degrades_when_core_status_raises():
    response = authorized_client(create_app(stella_service=FailingService()), base_url="http://127.0.0.1").get("/api/v1/status")

    assert response.status_code == 200
    body = response.json()
    assert body["data"]["status"] == "degraded"
    assert body["data"]["stella_service"] == {"state": "unavailable", "details": None}


def test_validation_errors_use_documented_error_envelope():
    app = create_app()

    @app.get("/api/v1/test-validation")
    def validation_probe(request: Request, required: int, apiKey: int):
        return {
            "success": True,
            "data": {"required": required, "apiKey": apiKey},
            "error": None,
            "meta": {"request_id": request.state.request_id},
        }

    secret = "validation-secret-must-not-leak"
    response = authorized_client(app, base_url="http://127.0.0.1").get(
        "/api/v1/test-validation", params={"apiKey": secret}
    )

    assert response.status_code == 422
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "INVALID_INPUT"
    assert body["error"]["message"] == "请求参数无效"
    assert body["error"]["details"][0]["loc"] == ["query", "required"]
    assert "msg" not in body["error"]["details"][0]
    assert secret not in response.text
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"]


@pytest.mark.parametrize(("status", "expected_code", "expected_message"), [
    (400, "BAD_REQUEST", "请求格式不正确"),
    (401, "UNAUTHORIZED", "需要有效的 API 密钥"),
    (403, "PERMISSION_DENIED", "没有权限执行此操作"),
    (404, "NOT_FOUND", "请求的资源不存在"),
    (405, "METHOD_NOT_ALLOWED", "不支持此请求方法"),
    (409, "CONFLICT", "请求与当前资源状态冲突"),
    (413, "PAYLOAD_TOO_LARGE", "请求内容超过允许大小"),
    (415, "UNSUPPORTED_MEDIA_TYPE", "不支持此媒体类型"),
    (422, "INVALID_INPUT", "请求参数无效"),
    (429, "TOO_MANY_REQUESTS", "请求过于频繁"),
    (500, "INTERNAL_ERROR", "服务器内部错误"),
    (501, "NOT_IMPLEMENTED", "当前不支持此操作"),
    (502, "BAD_GATEWAY", "上游服务请求失败"),
    (503, "SERVICE_UNAVAILABLE", "服务暂不可用"),
    (504, "GATEWAY_TIMEOUT", "上游服务响应超时"),
    (418, "HTTP_ERROR", "请求无法完成"),
])
def test_http_errors_use_stable_codes_chinese_messages_and_request_ids(
    status, expected_code, expected_message
):
    app = create_app()

    @app.get("/api/v1/test-http-error/{status_code}")
    def fail(status_code: int):
        raise HTTPException(status_code, "untrusted English detail must not leak")

    request_id = "r13-http-error-test"
    response = authorized_client(app, base_url="http://127.0.0.1").get(
        f"/api/v1/test-http-error/{status}", headers={"X-Request-ID": request_id}
    )

    assert response.status_code == status
    body = response.json()
    assert set(body) == {"success", "error", "meta"}
    assert body["success"] is False
    assert body["error"]["code"] == expected_code
    assert body["error"]["message"] == expected_message
    assert "untrusted English detail" not in response.text
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"] == request_id


def test_oversized_request_id_is_replaced_with_bounded_generated_id():
    request_id = "x" * 129
    response = authorized_client(app=create_app(), base_url="http://127.0.0.1").get(
        "/api/v1/missing", headers={"X-Request-ID": request_id}
    )

    assert response.status_code == 404
    assert len(response.headers["X-Request-ID"]) <= 128
    assert response.headers["X-Request-ID"] != request_id
    assert response.json()["meta"]["request_id"] == response.headers["X-Request-ID"]


def test_structured_http_details_preserve_domain_code_and_filter_unsafe_values():
    app = create_app()
    secret = "detail-secret-must-not-leak"
    validation_secret = "validator-source-secret-must-not-leak"

    @app.get("/api/v1/test-structured-error")
    def fail():
        raise HTTPException(422, detail={
            "code": "INCOMPLETE_TRACE",
            "message": "untrusted English detail must not leak",
            "valid": False,
            "errors": [{"line": 2, "path": "$.role_id", "message": validation_secret,
                        "file": validation_secret}],
            "schema_violations": [validation_secret],
            "path": validation_secret,
            "apiKey": secret,
        })

    response = authorized_client(app, base_url="http://127.0.0.1").get("/api/v1/test-structured-error")

    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "INCOMPLETE_TRACE"
    assert body["error"]["message"] == "记忆来源链路不完整"
    assert body["error"]["details"] == {
        "valid": False,
        "errors": [{"line": 2, "path": "$.role_id", "message": "校验未通过"}],
        "schema_violations": ["校验未通过"],
    }
    assert secret not in response.text
    assert validation_secret not in response.text
    assert "untrusted English detail" not in response.text


def test_error_details_are_bounded_redacted_and_json_safe():
    app = create_app()
    nested = [{"line": index} for index in range(50)]
    for _ in range(5):
        nested = [nested] * 50

    @app.get("/api/v1/test-bounded-details")
    def fail():
        raise HTTPException(422, detail={
            "warnings": ["w" * 300 for _ in range(60)],
            "errors": [{"message": "m" * 1000}, nested],
            "path": "$.role_id",
            "type": "a" * 300,
            "statistics": {"count": float("nan")},
        })

    response = authorized_client(app, base_url="http://127.0.0.1").get("/api/v1/test-bounded-details")

    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert details["path"] == "$.role_id"
    assert details["errors"][0]["message"] == "校验未通过"
    assert len(details["warnings"]) == 50
    assert "type" not in details
    assert "count" not in details["statistics"]

    def node_count(value):
        if isinstance(value, dict):
            return 1 + sum(node_count(item) for item in value.values())
        if isinstance(value, list):
            return 1 + sum(node_count(item) for item in value)
        return 1

    assert node_count(details) <= 512

    def max_depth(value):
        if isinstance(value, dict):
            return 1 + max((max_depth(item) for item in value.values()), default=0)
        if isinstance(value, list):
            return 1 + max((max_depth(item) for item in value), default=0)
        return 0

    assert max_depth(details) <= 5


def test_undocumented_explicit_error_code_falls_back_to_status_default():
    app = create_app()

    @app.get("/api/v1/test-unknown-code")
    def fail():
        raise HTTPException(409, detail={"code": "NOT_DOCUMENTED", "valid": False})

    response = authorized_client(app, base_url="http://127.0.0.1").get("/api/v1/test-unknown-code")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"
    assert response.json()["error"]["details"] == {"valid": False}


def test_cors_allows_local_vite_but_not_arbitrary_origin():
    client = authorized_client(create_app(), base_url="http://127.0.0.1")

    allowed = client.options(
        "/api/v1/status",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    rejected = client.options(
        "/api/v1/status",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "GET",
            "X-Request-ID": "r13-cors-preflight-test",
        },
    )

    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert allowed.headers["X-Request-ID"]
    assert "access-control-allow-origin" not in rejected.headers
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "BAD_REQUEST"
    assert rejected.json()["meta"]["request_id"] == rejected.headers["X-Request-ID"] == "r13-cors-preflight-test"


def test_cors_headers_are_preserved_on_authentication_error():
    response = _TestClient(create_app(api_key=None), base_url="http://127.0.0.1").get(
        "/api/v1/status", headers={"Origin": "http://localhost:5173"}
    )

    assert response.status_code == 503
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert response.json()["meta"]["request_id"] == response.headers["X-Request-ID"]


def test_cors_exposes_download_and_asset_headers_to_tauri_webview():
    response = authorized_client(create_app(), base_url="http://127.0.0.1").get(
        "/api/v1/status", headers={"Origin": "http://tauri.localhost"}
    )

    assert response.headers["access-control-allow-origin"] == "http://tauri.localhost"
    exposed = {item.strip().lower() for item in response.headers["access-control-expose-headers"].split(",")}
    assert {"x-request-id", "content-disposition", "etag"} <= exposed


def test_method_not_allowed_preserves_allow_header():
    response = authorized_client(create_app(), base_url="http://127.0.0.1").post("/api/v1/status")

    assert response.status_code == 405
    assert response.headers["Allow"] == "GET"
    assert response.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


def test_unknown_api_route_uses_not_found_envelope():
    response = authorized_client(create_app(), base_url="http://127.0.0.1").get("/api/v1/missing")

    assert response.status_code == 404
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "NOT_FOUND"
    assert body["meta"]["request_id"]


def test_unexpected_api_error_is_redacted_and_uses_internal_error_envelope():
    app = create_app()

    @app.get("/api/v1/test-error")
    def fail():
        raise RuntimeError("internal detail must not leak")

    response = authorized_client(app, base_url="http://127.0.0.1", raise_server_exceptions=False).get("/api/v1/test-error")

    assert response.status_code == 500
    body = response.json()
    assert body["success"] is False
    assert body["error"] == {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"]


def test_untrusted_host_is_rejected():
    request_id = "r13-untrusted-host-test"
    response = authorized_client(create_app(), base_url="http://evil.example").get(
        "/api/v1/status", headers={"X-Request-ID": request_id}
    )

    assert response.status_code == 400
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "BAD_REQUEST"
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"] == request_id


def test_database_maintenance_rejection_uses_error_envelope():
    app = create_app()
    asyncio.run(app.state.enter_database_maintenance())
    try:
        response = authorized_client(app, base_url="http://127.0.0.1").get("/api/v1/status")
    finally:
        asyncio.run(app.state.exit_database_maintenance())

    assert response.status_code == 503
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert body["meta"]["request_id"] == response.headers["X-Request-ID"]


def test_api_requires_configured_key_and_rejects_missing_or_invalid_key():
    client = _TestClient(create_app(), base_url="http://127.0.0.1")

    missing = client.get("/api/v1/status")
    invalid = client.get("/api/v1/status", headers={"X-API-Key": "wrong"})
    valid = client.get("/api/v1/status", headers={"X-API-Key": TEST_API_KEY})

    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "UNAUTHORIZED"
    assert missing.json()["meta"]["request_id"] == missing.headers["X-Request-ID"]
    assert invalid.status_code == 401
    assert valid.status_code == 200


def test_health_probe_is_exempt_and_cors_preflight_does_not_require_key():
    client = _TestClient(_create_app(api_key=TEST_API_KEY), base_url="http://127.0.0.1")

    health = client.get("/healthz")
    preflight = client.options(
        "/api/v1/status",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "x-api-key",
        },
    )

    assert health.status_code == 200
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_app_rejects_a_runtime_that_is_not_owned_by_the_injected_service():
    service = FakeService()
    service.runtime = object()

    try:
        create_app(stella_service=service, stella_runtime=object())
    except ValueError as exc:
        assert "owned by stella_service" in str(exc)
    else:
        raise AssertionError("mismatched Stella runtime was accepted")


def test_api_key_must_have_sufficient_entropy_length():
    try:
        _create_app(api_key="too-short")
    except ValueError as exc:
        assert "at least 32 characters" in str(exc)
    else:
        raise AssertionError("short API key was accepted")


def test_unconfigured_api_key_fails_closed_for_api_routes():
    client = _TestClient(_create_app(), base_url="http://127.0.0.1")

    response = client.get("/api/v1/status")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_runtime_cannot_be_injected_without_its_existing_owner():
    try:
        create_app(stella_runtime=object())
    except ValueError as exc:
        assert "owned by stella_service" in str(exc)
    else:
        raise AssertionError("orphan Stella runtime was accepted")
