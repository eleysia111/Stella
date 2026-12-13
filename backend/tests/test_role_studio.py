from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient as _TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.desktop import DesktopStore
from app.errors import (
    DOMAIN_ERROR_MESSAGES, SAFE_DETAIL_KEYS, SAFE_ERROR_FILES, SAFE_ERROR_PATHS,
    SAFE_VALIDATION_MESSAGES, error_response,
)
from app.role_studio import router
from app.api.v1.routes import roles as roles_route
from stella.memory.store import MemoryStore


ROLE_ID = "star-viewer"
CIPHER_KEY = b"MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
PERSONA = "原始人设文本"
STYLE = "rules: 保持自然简短\n"


def _write_bundle(root: Path) -> None:
    role = root / ROLE_ID
    for directory in ("persona", "world", "assets"):
        (role / directory).mkdir(parents=True, exist_ok=True)
    (role / "manifest.json").write_text(json.dumps({
        "stella_spec_version": "1.0.0",
        "role_id": ROLE_ID,
        "name": "星见",
        "version": "1.0.0",
        "author": "Tests",
        "description": "Temporary role package",
        "created_at": "2026-11-09T12:00:00+08:00",
    }), encoding="utf-8")
    (role / "persona" / "prompt.txt").write_text(PERSONA, encoding="utf-8")
    (role / "persona" / "rules.yaml").write_text(STYLE, encoding="utf-8")
    (role / "world" / "schedule.yaml").write_text(
        "timezone_name: Asia/Shanghai\nday_boundary_minute: 0\nslot_definition: []\nschool: {}\n",
        encoding="utf-8",
    )
    (role / "world" / "places.yaml").write_text("places: []\n", encoding="utf-8")
    (role / "assets" / "avatar.png").write_bytes(b"temporary-avatar")


def _make_app(tmp_path: Path):
    bundled_root = tmp_path / "bundled"
    bundled_root.mkdir()
    _write_bundle(bundled_root)
    data_dir = tmp_path / "runtime-data"
    store = MemoryStore(tmp_path / "core.sqlite3", default_role_id=ROLE_ID).open()
    runtime = SimpleNamespace(data_dir=data_dir, config=SimpleNamespace(role_id=ROLE_ID), store=store)

    app = FastAPI()
    app.state.stella_runtime = runtime
    app.state.desktop = DesktopStore(runtime, encryption_key=CIPHER_KEY)
    app.state.role_bundled_root = bundled_root
    app.include_router(router, prefix="/api/v1")
    app.include_router(roles_route.router, prefix="/api/v1")

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        code = detail.get("code")
        details = {key: value for key, value in detail.items() if key not in {"code", "message"}}
        return error_response(request, exc.status_code, code=code, details=details, headers=exc.headers)

    return app, runtime, bundled_root


def _data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_persona_edit_uses_content_hash_and_writes_bundled_override(tmp_path):
    app, runtime, bundled_root = _make_app(tmp_path)
    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/persona"
        original = _data(client.get(url))
        assert original["text"] == PERSONA
        assert original["version"].startswith("sha256:")

        proposed = "更新后的人设"
        valid = _data(client.post(f"{url}/validate", json={"text": proposed, "version": original["version"]}))
        assert valid == {"valid": True, "errors": [], "warnings": []}

        saved = _data(client.post(f"{url}/update", json={"text": proposed, "version": original["version"]}))
        assert saved["version"] != original["version"]
        assert saved["applied"] is False and saved["requires_restart"] is True
        assert len(saved["pending_revision"]) == 32

        current = _data(client.get(url))
        assert current["text"] == proposed
        assert current["version"] == saved["version"]
        assert (bundled_root / ROLE_ID / "persona" / "prompt.txt").read_text(encoding="utf-8") == PERSONA
        assert (runtime.data_dir / "roles" / ROLE_ID / "persona" / "prompt.txt").read_text(encoding="utf-8") == proposed

        stale = client.post(f"{url}/update", json={"text": "旧页面内容", "version": original["version"]})
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "CONFLICT"
        assert _data(client.get(url))["text"] == proposed

    pending = app.state.desktop.pending_restarts()
    assert len(pending) == 1
    assert pending[0]["role_id"] == ROLE_ID and pending[0]["kind"] == "persona"
    runtime.store.close()


def test_speaking_style_validation_has_safe_yaml_location_and_update_is_atomic(tmp_path):
    app, runtime, _bundled_root = _make_app(tmp_path)
    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/speaking-style"
        original = _data(client.get(url))
        invalid = "rules: [unterminated\n"
        validation = _data(client.post(f"{url}/validate", json={
            "content": invalid, "version": original["version"],
        }))
        assert validation["valid"] is False
        issue = validation["errors"][0]
        assert issue == {
            "file": "persona/rules.yaml", "line": 2, "column": 1,
            "severity": "error", "code": "SPEAKING_STYLE_YAML_INVALID",
            "message": "说话方式 YAML 语法错误",
        }

        rejected = client.post(f"{url}/update", json={"content": invalid, "version": original["version"]})
        assert rejected.status_code == 422
        assert rejected.json()["error"]["code"] == "INVALID_INPUT"
        assert rejected.json()["error"]["details"]["issues"] == [issue]
        assert _data(client.get(url))["content"] == STYLE

        updated = _data(client.post(f"{url}/update", json={
            "content": "rules: 保留角色语气\n", "version": original["version"],
        }))
        assert updated["version"] != original["version"]
        assert updated["requires_restart"] is True and updated["applied"] is False
        assert _data(client.get(url))["content"] == "rules: 保留角色语气\n"

    pending = app.state.desktop.pending_restarts()
    assert any(item["kind"] == "speaking-style" and item["role_id"] == ROLE_ID for item in pending)
    runtime.store.close()


def test_unknown_role_is_rejected_without_creating_a_role_directory(tmp_path):
    app, runtime, _bundled_root = _make_app(tmp_path)
    with _TestClient(app) as client:
        response = client.get("/api/v1/roles/not-registered/persona")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert not (runtime.data_dir / "roles" / "not-registered").exists()
    runtime.store.close()


def test_failed_pending_record_restores_original_document(tmp_path, monkeypatch):
    app, runtime, _bundled_root = _make_app(tmp_path)

    def fail_pending(*_args, **_kwargs):
        raise RuntimeError("synthetic pending write failure")

    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/persona"
        original = _data(client.get(url))
        monkeypatch.setattr(app.state.desktop, "mark_pending_restart", fail_pending)
        with pytest.raises(RuntimeError, match="synthetic pending write failure"):
            client.post(f"{url}/update", json={"text": "不会留下的内容", "version": original["version"]})
        assert _data(client.get(url))["text"] == original["text"]
        assert _data(client.get(url))["version"] == original["version"]

    assert app.state.desktop.pending_restarts() == []
    runtime.store.close()


def test_missing_registered_document_can_be_repaired(tmp_path):
    app, runtime, bundled_root = _make_app(tmp_path)
    (bundled_root / ROLE_ID / "persona" / "rules.yaml").unlink()
    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/speaking-style"
        original = _data(client.get(url))
        assert original["content"] == "" and original["last_modified"] is None
        saved = _data(client.post(f"{url}/update", json={
            "content": "rules: 新的说话方式\n", "version": original["version"],
        }))
        assert saved["content"] == "rules: 新的说话方式\n"
        assert not (bundled_root / ROLE_ID / "persona" / "rules.yaml").exists()
    runtime.store.close()


def test_legacy_persona_is_read_as_text_and_saved_in_data_package(tmp_path, monkeypatch):
    app, runtime, bundled_root = _make_app(tmp_path)
    legacy = bundled_root / "shiroha"
    legacy.mkdir()
    for relative in (*roles_route.ROLE_FILES, "assets/avatar.png"):
        source = roles_route.ROLE_ROOT / "shiroha" / relative
        target = legacy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    monkeypatch.setattr(roles_route, "ROLE_ROOT", bundled_root)

    with _TestClient(app) as client:
        url = "/api/v1/roles/shiroha/persona-prompt"
        original = _data(client.get(url))
        assert "SHIROHA_VOICE_FINAL =" not in original["text"]
        assert "code" not in original and original["text"]
        original_source = (legacy / "wechat_persona_prompt.py").read_bytes()
        saved = _data(client.post(f"{url}/update", json={
            "content": "新的白羽人设", "version": original["version"],
        }))
        assert saved["text"] == "新的白羽人设"
        assert (legacy / "wechat_persona_prompt.py").read_bytes() == original_source
        override = runtime.data_dir / "roles" / "shiroha"
        assert (override / "manifest.json").is_file()
        assert (override / "persona" / "prompt.txt").read_text(encoding="utf-8") == "新的白羽人设"
        assert (override / "world" / "activities.yaml").read_bytes() == (legacy / "world" / "activities.yaml").read_bytes()
        from stella.proactive.world import RoleWorld
        world = RoleWorld.load("shiroha", root=override)
        assert len(world.activities["activities"]) == 28
        assert _data(client.get("/api/v1/roles/shiroha/speaking-style"))["content"].startswith("rules:")
    runtime.store.close()


def test_legacy_speaking_style_first_edit_converts_package_without_persona_edit(tmp_path, monkeypatch):
    app, runtime, bundled_root = _make_app(tmp_path)
    legacy = bundled_root / "shiroha"
    legacy.mkdir()
    for relative in (*roles_route.ROLE_FILES, "assets/avatar.png"):
        source = roles_route.ROLE_ROOT / "shiroha" / relative
        target = legacy / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    monkeypatch.setattr(roles_route, "ROLE_ROOT", bundled_root)

    with _TestClient(app) as client:
        url = "/api/v1/roles/shiroha/speaking-style"
        original = _data(client.get(url))
        saved = client.post(f"{url}/update", json={
            "content": "rules: 先清楚表达，再补充细节\n", "version": original["version"],
        })
        assert saved.status_code == 200, saved.text
        assert _data(saved)["content"] == "rules: 先清楚表达，再补充细节\n"
        override = runtime.data_dir / "roles" / "shiroha"
        assert (override / "persona/prompt.txt").read_text(encoding="utf-8")
        assert (override / "persona/rules.yaml").read_text(encoding="utf-8").startswith("rules:")
    runtime.store.close()


def test_legacy_persona_alias_treats_content_as_plain_text(tmp_path, monkeypatch):
    app, runtime, bundled_root = _make_app(tmp_path)
    monkeypatch.setattr(roles_route, "ROLE_ROOT", bundled_root)
    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/persona-prompt"
        current = _data(client.get(url))
        validation = _data(client.post(f"{url}/validate", json={
            "content": "   ", "version": current["version"],
        }))
        assert validation["valid"] is False
        assert validation["errors"][0] == {
            "file": "persona/prompt.txt", "line": None, "column": None,
            "severity": "error", "code": "PERSONA_EMPTY", "message": "人设文本不能为空",
        }
        saved = client.post(f"{url}/update", json={
            "content": "新的人设文案", "version": current["version"],
        })
        assert saved.status_code == 200
        assert _data(client.get(url))["text"] == "新的人设文案"
        stale = client.post(f"{url}/update", json={
            "content": "旧版本修改", "version": current["version"],
        })
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "CONFLICT"
    runtime.store.close()


def test_world_validation_is_role_aware_and_returns_located_safe_issues(tmp_path, monkeypatch):
    app, runtime, bundled_root = _make_app(tmp_path)
    monkeypatch.setattr(roles_route, "ROLE_ROOT", bundled_root)
    with _TestClient(app) as client:
        url = f"/api/v1/roles/{ROLE_ID}/world/world/validate"
        valid = _data(client.post(url, json={"content": f"role_id: {ROLE_ID}\nworld_version: '1'\n"}))
        assert valid == {"valid": True, "errors": [], "warnings": []}

        invalid_yaml = _data(client.post(url, json={"content": f"role_id: {ROLE_ID}\nworld_version: [\n"}))
        issue = invalid_yaml["errors"][0]
        assert issue["file"] == "world/world.yaml"
        assert issue["line"] == 3 and issue["column"] == 1
        assert issue["severity"] == "error" and issue["code"] == "WORLD_YAML_INVALID"
        assert issue["message"] == "世界 YAML 语法无效"

        other_role = _data(client.post(url, json={"content": "role_id: shiroha\nworld_version: '1'\n"}))
        assert other_role["errors"][0]["code"] == "WORLD_ROLE_ID_MISMATCH"
        assert other_role["errors"][0]["line"] == 1
    runtime.store.close()


def test_role_validation_codes_and_issue_fields_are_registered():
    codes = {
        "PERSONA_EMPTY", "SPEAKING_STYLE_YAML_INVALID", "SPEAKING_STYLE_MAPPING_REQUIRED",
        "SPEAKING_STYLE_RULES_REQUIRED", "SPEAKING_STYLE_FIELD_UNKNOWN", "WORLD_YAML_INVALID",
        "WORLD_MAPPING_REQUIRED", "WORLD_ROLE_ID_MISMATCH", "WORLD_VERSION_REQUIRED",
        "WORLD_FIELD_REQUIRED", "WORLD_STRICT_VALIDATION_FAILED", "WORLD_STRICT_VALIDATION_PENDING",
    }
    assert codes <= DOMAIN_ERROR_MESSAGES.keys()
    assert {"issues", "file", "line", "column", "severity", "code", "message"} <= SAFE_DETAIL_KEYS
    assert {"persona/prompt.txt", "persona/rules.yaml", "world/world.yaml", "world/activities.yaml"} <= SAFE_ERROR_FILES
    assert {"persona/prompt.txt", "persona/rules.yaml", "world/world.yaml", "world/activities.yaml"} <= SAFE_ERROR_PATHS
    assert {"人设文本不能为空", "说话方式 YAML 语法错误", "世界 YAML 语法无效"} <= SAFE_VALIDATION_MESSAGES


def test_strict_world_diagnostics_do_not_echo_validator_input():
    result = roles_route._strict_world_validation({
        "valid": False,
        "errors": ["activities.yaml: uploaded phrase must not be echoed"],
        "pending": ["mates.yaml: private uploaded content"],
        "statistics": {"activities": 1, "places": 2},
    })
    assert result["errors"] == [{
        "file": "world/activities.yaml", "line": None, "column": None,
        "severity": "error", "code": "WORLD_STRICT_VALIDATION_FAILED",
        "message": "世界内容未通过严格校验",
    }]
    assert result["warnings"] == [{
        "file": "world/mates.yaml", "line": None, "column": None,
        "severity": "warning", "code": "WORLD_STRICT_VALIDATION_PENDING",
        "message": "世界内容仍有待确认项",
    }]
