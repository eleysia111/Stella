from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient as _TestClient

from app.api.v1.routes.roles import ROLE_FILES, STELLA_OPTIONAL_FILES, STELLA_REQUIRED_FILES
from app.errors import DOMAIN_ERROR_MESSAGES, KNOWN_ERROR_CODES, SAFE_ERROR_PATHS, error_response


ROLE_ERROR_CODES = frozenset({
    "ROLE_NOT_FOUND",
    "ROLE_ACTIVE",
    "RESTART_IN_PROGRESS",
    "ROLE_DRAFT_CANNOT_ACTIVATE",
    "ROLE_RETAINED_CANNOT_ACTIVATE",
    "ROLE_PACKAGE_INVALID",
    "ROLE_ID_CONFLICT",
    "ROLE_SWITCH_UNSUPPORTED",
    "ROLE_BUNDLED_CANNOT_DELETE",
    "ROLE_ID_RESERVED",
    "ROLE_DATA_RESTORE_CONFIRMATION_REQUIRED",
    "ROLE_DATA_PURGE_CONFIRMATION_REQUIRED",
    "ROLE_SWITCH_FAILED",
    "ROLE_SWITCH_ROLLBACK_FAILED",
    "ROLE_SWITCH_DRAIN_TIMEOUT",
    "JOB_NOT_FOUND",
    "INVALID_INPUT",
    "SERVICE_UNAVAILABLE",
})


def _error_client(status_code: int, code: str, details: dict) -> _TestClient:
    app = FastAPI()

    @app.get("/error")
    def get_error(request: Request):
        return error_response(request, status_code, code=code, details=details)

    return _TestClient(app)


def _assert_shanghai_timestamp(value: str) -> None:
    parsed = datetime.fromisoformat(value)
    assert parsed.utcoffset() == timedelta(hours=8)
    assert value.endswith("+08:00")


def test_all_n2_role_error_codes_have_messages_and_are_documented():
    assert ROLE_ERROR_CODES <= KNOWN_ERROR_CODES
    for code in ROLE_ERROR_CODES:
        assert code in DOMAIN_ERROR_MESSAGES
        assert not DOMAIN_ERROR_MESSAGES[code].isascii()

    root = Path(__file__).resolve().parents[2]
    contract = (root / "docs" / "API-ERROR-CONTRACT.md").read_text(encoding="utf-8")
    assert all(f"`{code}`" in contract for code in ROLE_ERROR_CODES)


def test_role_error_path_allowlist_covers_package_files():
    package_paths = set(ROLE_FILES) | set(STELLA_REQUIRED_FILES) | set(STELLA_OPTIONAL_FILES)
    assert package_paths <= SAFE_ERROR_PATHS


def test_role_package_invalid_details_reach_client_with_safe_diagnostics():
    details = {
        "issues": [{
            "code": "WORLD_REFERENCE_UNKNOWN",
            "path": "world/world.yaml",
            "line": 18,
            "column": 3,
            "field": "activities[0].location",
            "message": "活动引用了未定义的地点",
        }],
    }
    with _error_client(422, "ROLE_PACKAGE_INVALID", details) as client:
        response = client.get("/error")

    body = response.json()
    assert response.status_code == 422
    assert body["error"]["code"] == "ROLE_PACKAGE_INVALID"
    assert body["error"]["message"] == "角色包校验失败"
    assert body["error"]["details"] == details
    _assert_shanghai_timestamp(body["meta"]["timestamp"])


def test_role_switch_unsupported_details_reach_client_with_blocked_channels():
    details = {
        "blocked_channels": [{
            "channel_id": "wechat-1",
            "channel_kind": "wechatpadpro",
            "reason_code": "INBOUND_REPLAY_UNAVAILABLE",
            "message": "该渠道不能在切换期间暂存或补拉入站消息",
        }],
    }
    with _error_client(409, "ROLE_SWITCH_UNSUPPORTED", details) as client:
        response = client.get("/error")

    body = response.json()
    assert response.status_code == 409
    assert body["error"]["code"] == "ROLE_SWITCH_UNSUPPORTED"
    assert body["error"]["message"] == "当前渠道不能安全切换角色"
    assert body["error"]["details"] == details
    _assert_shanghai_timestamp(body["meta"]["timestamp"])


def test_role_id_conflict_preserves_safe_role_and_version_details():
    details = {"role_id": "star-viewer", "existing_version": "2.4.0"}
    with _error_client(409, "ROLE_ID_CONFLICT", details) as client:
        body = client.get("/error").json()

    assert body["error"]["code"] == "ROLE_ID_CONFLICT"
    assert body["error"]["message"] == "角色 ID 已存在，请选择更新版本或新建角色"
    assert body["error"]["details"] == details


def test_role_package_details_reject_untrusted_path_field_and_message():
    details = {
        "issues": [{
            "code": "WORLD_REFERENCE_UNKNOWN",
            "path": "../../private.yaml",
            "line": 1,
            "field": "../../apiKey",
            "message": "secret value",
        }],
        "apiKey": "secret value",
    }
    with _error_client(422, "ROLE_PACKAGE_INVALID", details) as client:
        body = client.get("/error").json()

    assert body["error"]["details"] == {
        "issues": [{"code": "WORLD_REFERENCE_UNKNOWN", "line": 1, "message": "校验未通过"}],
    }
    assert "secret value" not in str(body)
