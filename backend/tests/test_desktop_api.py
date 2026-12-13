"""仅用临时 Core SQLite 和模拟 HTTP transport 验证桌面端点。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import io
import shutil
import threading
import zipfile
import struct
import zlib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app
from app.desktop import SecretCipher
from app.schemas import MemoryPatch
from app.api.v1.routes.memory import delete_frontend_memory, update_frontend_memory
from client_support import RoleAwareTestClient
from stella.memory.models import Lifecycle, MemoryRecord, MemoryLayer
from stella.memory.retrieval import HybridRetriever
from stella.memory.store import MemoryStore
from stella.memory.models import MemoryLayer, MemoryRecord
from stella.profile.contacts import ContactProfileService

KEY = "desktop-test-" + "x" * 40
CIPHER_KEY = base64.urlsafe_b64encode(b"T" * 32)
SECRET = "synthetic-provider-secret-DO-NOT-ECHO"


class Runtime:
    def __init__(self, path):
        self.data_dir = Path(path).parent
        self.store = MemoryStore(path, default_role_id="shiroha").open()
        self.config = SimpleNamespace(role_id="shiroha")
        self.store.register_role_scope(role_id="shiroha", scope_id="scope-a")
        self.store.register_role_scope(role_id="shiroha", scope_id="scope-b")
        self.retriever = HybridRetriever(self.store)
        profiles = ContactProfileService(self.store, role_id="shiroha")
        self.get_contact_profile = profiles.get_contact_profile
        self.list_contact_profiles = profiles.list_contact_profiles


def make_app(runtime=None, *, key=KEY, encryption_key=CIPHER_KEY):
    return create_app(stella_service=SimpleNamespace(runtime=runtime) if runtime else None,
                      api_key=key, desktop_encryption_key=encryption_key)


def core_runtime_for_test(data_dir):
    from stella.roles import load_role_package
    from stella.runtime import StellaConfig, StellaRuntime

    package = load_role_package("shiroha")
    return StellaRuntime(StellaConfig(
        data_dir=data_dir, role_id=package.role_id, world_role_id=package.role_id,
        role_package=package, role_package_root=package.root,
    ))


def client_for(app):
    return RoleAwareTestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"X-API-Key": app.state.api_key},
        default_query_params={"role_id": "shiroha"},
    )


@pytest.fixture(scope="module")
def baseline_runtime_database(migrated_memory_database):
    """Reuse schema and unchanged bundled catalog; each test owns a separate database."""
    return migrated_memory_database("shiroha")


@pytest.fixture
def runtime(tmp_path, baseline_runtime_database):
    shutil.copyfile(baseline_runtime_database, tmp_path / "core-test.sqlite3")
    value = Runtime(tmp_path / "core-test.sqlite3")
    yield value
    value.store.close()


@pytest.fixture
def client(runtime):
    return client_for(make_app(runtime))


def test_role_aware_test_client_merges_query_parameters(client):
    request = client.build_request(
        "GET",
        "/api/v1/memory?scope_id=url-scope&role_id=url-role&tag=a&tag=b",
        params={"scope_id": "explicit-scope"},
    )
    assert request.url.params.get("role_id") == "url-role"
    assert request.url.params.get("scope_id") == "explicit-scope"
    assert request.url.params.get_list("tag") == ["a", "b"]


def provider(**patch):
    return {"id": "provider-1", "name": "Test", "type": "openai", "endpoint": "https://models.invalid/v1",
            "apiKey": SECRET, "enabled": True, **patch}


async def read_sse_events(stream, count, *, timeout=0.5):
    events = []
    try:
        for _ in range(count):
            events.append(await asyncio.wait_for(stream.__anext__(), timeout=timeout))
    finally:
        await stream.aclose()
    return events


def stella_archive(*, manifest_patch=None, file_patch=None, directory_entries=()):
    import app.api.v1.routes.roles as roles
    manifest = {"stella_spec_version": "1.0.0", "role_id": "shiroha", "name": "白羽",
                "version": "2.4.0", "author": "Stella Core Team", "description": "A role",
                "created_at": "2026-11-07T12:00:00Z", **(manifest_patch or {})}
    avatar = (roles.CORE_ROOT / "stella" / "roles" / "shiroha" / "assets" / "avatar.png").read_bytes()
    files = {
        "manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        "persona/prompt.txt": "A concise persona.".encode(),
        "persona/rules.yaml": b"rules: []\n",
        "world/schedule.yaml": b"schedule: []\n",
        "world/places.yaml": b"places: []\n",
        "assets/avatar.png": avatar,
        **(file_patch or {}),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        for name in directory_entries:
            archive.writestr(name, b"")
    return buffer.getvalue()


def png_with_dimensions(width, height):
    def chunk(kind, content):
        return (struct.pack(">I", len(content)) + kind + content
                + struct.pack(">I", zlib.crc32(kind + content) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00")) + chunk(b"IEND", b""))


def memory(client, **patch):
    response = client.post("/api/v1/memory", json={"scope_id": "scope-a", "title": "Title", "content": "Body", **patch})
    assert response.status_code == 201, response.text
    return response.json()["data"]


def _voice_final(source: str) -> str:
    import ast
    tree = ast.parse(source)
    assignment = next(node for node in tree.body if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "SHIROHA_VOICE_FINAL" for target in node.targets))
    value = assignment.value
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "strip":
        value = value.func.value
    return ast.literal_eval(value)


def test_every_frontend_method_path_is_registered():
    routes = {(method.upper(), path) for path, operations in make_app().openapi()["paths"].items()
              for method in operations}
    declared = {
        ("GET", "/status/health"), ("GET", "/status/system-info"), ("GET", "/status/stats"),
        ("GET", "/settings"), ("POST", "/settings"), ("GET", "/settings/{key}"),
        ("PUT", "/settings/active-provider"),
        ("POST", "/settings/api"), ("POST", "/settings/providers"),
        ("GET", "/settings/providers/{provider_id}"),
        ("GET", "/settings/providers/{provider_id}/models"),
        ("PUT", "/settings/providers/{provider_id}"), ("DELETE", "/settings/providers/{provider_id}"),
        ("POST", "/settings/providers/{provider_id}/test"),
        ("GET", "/memory"), ("POST", "/memory"), ("GET", "/memory/search"), ("POST", "/memory/search"),
        ("GET", "/memory/{memory_id}"), ("PUT", "/memory/{memory_id}"), ("DELETE", "/memory/{memory_id}"),
        ("GET", "/contacts"), ("POST", "/contacts"), ("GET", "/contacts/{contact_id}"),
        ("PUT", "/contacts/{contact_id}"), ("DELETE", "/contacts/{contact_id}"),
        ("GET", "/roles"), ("POST", "/roles"), ("GET", "/roles/{role_id}"),
        ("PUT", "/roles/{role_id}"), ("DELETE", "/roles/{role_id}"), ("POST", "/roles/import"),
        ("GET", "/roles/{role_id}/export"), ("POST", "/roles/{role_id}/assets/upload"),
        ("GET", "/roles/{role_id}/assets/{asset_type}"), ("DELETE", "/roles/{role_id}/assets/{asset_type}"),
        ("POST", "/roles/studio/ai-complete"),
        ("POST", "/diagnostics/run"), ("GET", "/diagnostics/logs"),
        ("GET", "/diagnostics/logs/stream"), ("GET", "/diagnostics/export"),
    }
    assert {(method, "/api/v1" + path) for method, path in declared} <= routes


@pytest.mark.parametrize("method,path,payload", [
    ("GET", "/settings", None), ("POST", "/settings", {}),
    ("GET", "/memory?scope_id=a", None), ("POST", "/memory", {"scope_id": "a", "title": "x", "content": "y"}),
    ("GET", "/contacts?scope_id=a", None), ("POST", "/contacts?scope_id=a", {"name": "x"}),
    ("GET", "/roles", None), ("POST", "/roles/import", {"name": "x"}),
    ("POST", "/diagnostics/run", {}), ("GET", "/diagnostics/logs", None),
    ("GET", "/status/stats", None), ("GET", "/status/health", None),
    ("GET", "/roles/shiroha/persona-prompt", None),
    ("GET", "/roles/shiroha/world/world", None),
    ("POST", "/roles/shiroha/world/validate-strict", {}),
    ("POST", "/config/backup/create", {}),
    ("GET", "/config/backup/list", None),
    ("GET", "/contacts/list?scope_id=scope-a", None),
    ("GET", "/contacts/entity-a/relationship?scope_id=scope-a", None),
    ("GET", "/contacts/entity-a/relationship-evidence?scope_id=scope-a", None),
    ("GET", "/contacts/entity-a/emotion?scope_id=scope-a", None),
])
def test_missing_runtime_fails_closed(method, path, payload):
    response = client_for(make_app()).request(method, "/api/v1" + path, json=payload)
    assert response.status_code == 503, response.text


@pytest.mark.parametrize("key", [None, "incorrect"])
def test_authentication_precedes_all_desktop_reads(runtime, monkeypatch, key):
    def fail():
        raise AssertionError("Unauthenticated request accessed store")
    monkeypatch.setattr(runtime.store, "transaction", fail)
    client = _TestClient(make_app(runtime), base_url="http://127.0.0.1")
    headers = {"X-API-Key": key} if key else {}
    for path in ("/settings", "/contacts?scope_id=a", "/roles", "/diagnostics/logs", "/status/stats"):
        response = client.get("/api/v1" + path, headers=headers)
        assert response.status_code == 401


def test_settings_merge_encryption_redaction_and_restart(client, runtime):
    response = client.post("/api/v1/settings", json={"api": {"timeout": 1200}, "advanced": {"cacheTTL": 90},
                                                     "providers": [provider()]})
    assert response.status_code == 200, response.text
    value = response.json()["data"]
    assert value["api"]["timeout"] == 1200
    assert value["api"]["baseUrl"] == "http://localhost:8765/api"
    assert value["advanced"]["cacheTTL"] == 90
    assert value["applied"] is True and value["requires_restart"] is False
    assert value["advanced_status"]["logLevel"] == {
        "applied": True, "requires_restart": False, "supported": True,
    }
    assert value["advanced_status"]["enableCache"] == {
        "applied": False, "requires_restart": False, "supported": False,
    }
    assert value["providers"][0]["apiKey"] == ""
    assert value["providers"][0]["apiKeyConfigured"] is True
    assert SECRET not in response.text
    assert client.post("/api/v1/settings/api", json={"retryAttempts": 2}).status_code == 200
    assert client.post("/api/v1/settings", json={"providers": [provider(apiKey="", name="Renamed")]}).status_code == 200
    encrypted = runtime.store.transaction()
    with encrypted as tx:
        raw = tx.execute("SELECT payload_json FROM desktop_documents WHERE kind='settings'").fetchone()[0]
    assert SECRET not in raw and KEY not in raw and "fernet:" in raw
    path = runtime.store.path
    runtime.store.close()
    restarted = Runtime(path)
    try:
        other = client_for(make_app(restarted, key="new-launch-key-" + "y" * 40))
        public = other.get("/api/v1/settings/providers").json()["data"]
        assert public[0]["name"] == "Renamed" and public[0]["apiKeyConfigured"] is True
        assert other.get("/api/v1/settings/api").json()["data"]["retryAttempts"] == 2
        assert other.get("/api/v1/settings/advanced").json()["data"]["cacheTTL"] == 90
        assert restarted.store is other.app.state.stella_runtime.store
        decrypted = other.app.state.desktop.cipher.decrypt(other.app.state.desktop.provider("provider-1")["apiKey"])
        assert decrypted == SECRET
    finally:
        restarted.store.close()


def test_settings_invalid_secrets_and_errors_do_not_echo(client, caplog):
    response = client.post("/api/v1/settings", json={"api": {"apiKey": KEY}})
    assert response.status_code == 422 and KEY not in response.text
    response = client.post("/api/v1/settings/providers", json=provider(endpoint="file:///secret/path"))
    assert response.status_code == 422 and SECRET not in response.text
    assert "file:///secret/path" not in response.text
    assert client.post("/api/v1/settings", json={"providers": [provider(), provider()]}).status_code == 422
    assert client.post("/api/v1/settings", json={"api": {"timeout": -1}}).status_code == 422
    assert client.post("/api/v1/settings", json={"advanced": {"cacheTTL": None}}).status_code == 422
    assert client.get("/api/v1/settings/unknown").status_code == 404
    attacker_key = "arbitrary-private-client-field-9d8c7b6a"
    response = client.post("/api/v1/roles", json={"name": "Safe", attacker_key: SECRET})
    assert response.status_code == 422
    assert attacker_key not in response.text and SECRET not in response.text
    assert SECRET not in caplog.text


def test_invalid_endpoint_and_provider_identifiers_are_rejected_without_echo(client):
    response = client.post("/api/v1/settings/providers", json=provider(endpoint="https://[secret-DO-NOT-ECHO]/v1"))
    assert response.status_code == 422 and "secret-DO-NOT-ECHO" not in response.text
    assert client.post("/api/v1/settings/providers", json=provider(id="folder/provider")).status_code == 422
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"id": "folder/contact", "name": "x"}).status_code == 422
    assert client.post("/api/v1/roles", json={"id": "folder/role", "name": "x"}).status_code == 422
    assert client.post("/api/v1/settings", json={"providers": None}).status_code == 422


@pytest.mark.parametrize("mode", ["different_key", "missing_key", "damaged_ciphertext"])
def test_provider_probe_fails_closed_when_saved_secret_cannot_be_decrypted(runtime, caplog, mode):
    original = client_for(make_app(runtime))
    assert original.post("/api/v1/settings/providers", json=provider()).status_code == 201
    encryption_key = CIPHER_KEY
    if mode == "different_key":
        from cryptography.fernet import Fernet
        encryption_key = Fernet.generate_key()
    elif mode == "missing_key":
        encryption_key = None
    elif mode == "damaged_ciphertext":
        with runtime.store.transaction() as tx:
            row = tx.execute("SELECT payload_json FROM desktop_documents WHERE kind='settings' AND scope_id='desktop' AND id='settings'").fetchone()
            settings = json.loads(row[0])
            settings["providers"][0]["apiKey"] = "fernet:damaged-ciphertext"
            tx.execute("UPDATE desktop_documents SET payload_json=? WHERE kind='settings' AND scope_id='desktop' AND id='settings'", (json.dumps(settings),))
    app = make_app(runtime, key=KEY + "-second", encryption_key=encryption_key)
    requests = []
    app.state.provider_test_transport = httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(200, json={"data": []}))
    response = client_for(app).post("/api/v1/settings/providers/provider-1/test", json={})
    assert response.status_code == 503
    assert SECRET not in response.text and SECRET not in caplog.text and requests == []


def test_provider_crud_conflicts_and_no_provider_swap(client, runtime):
    original_config = runtime.config
    response = client.post("/api/v1/settings/providers", json=provider())
    assert response.status_code == 201 and response.json()["data"]["selected_model"] is None
    assert client.get("/api/v1/settings/providers/provider-1").json()["data"]["selected_model"] is None
    assert client.post("/api/v1/settings/providers", json=provider()).status_code == 409
    response = client.put("/api/v1/settings/providers/provider-1", json={"name": "New", "apiKey": ""})
    assert response.status_code == 200 and response.json()["data"]["apiKeyConfigured"] is True
    assert client.delete("/api/v1/settings/providers/missing").status_code == 404
    assert client.delete("/api/v1/settings/providers/provider-1").status_code == 200
    assert client.get("/api/v1/settings/providers").json()["data"] == []
    assert runtime.config is original_config


@pytest.mark.parametrize("endpoint,target", [
    ("https://models.invalid", "/v1/models"), ("https://models.invalid/v1/", "/v1/models"),
    ("https://models.invalid/api/v2", "/api/v2/models"),
    ("https://models.invalid/v1/chat/completions", "/v1/models"),
    ("https://models.invalid/v1/embeddings", "/v1/models"),
    ("https://models.invalid/v1/models", "/v1/models"),
])
def test_saved_provider_probe_uses_models_and_secret_only_for_transport(client, endpoint, target):
    assert client.post("/api/v1/settings/providers", json=provider(endpoint=endpoint)).status_code == 201
    seen = []
    def respond(request):
        seen.append(request)
        assert request.url.path == target
        assert request.headers["Authorization"] == "Bearer " + SECRET
        assert request.method == "GET"
        return httpx.Response(200, json={"data": [{"id": "model-test"}]})
    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["modelCount"] == 1
    assert response.json()["data"]["generation_tested"] is False
    assert len(seen) == 1 and SECRET not in response.text
    assert client.post("/api/v1/settings/providers/provider-1/test", json={"endpoint": "https://other.invalid"}).status_code == 422


def test_provider_selected_model_models_proxy_and_latency_are_safe(client):
    response = client.post("/api/v1/settings/providers", json=provider(selected_model="model-z"))
    assert response.status_code == 201 and response.json()["data"]["selected_model"] == "model-z"
    assert client.get("/api/v1/settings/providers/missing").status_code == 404
    missing = client.get("/api/v1/settings/providers/missing/models")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "PROVIDER_NOT_FOUND"
    missing_test = client.post("/api/v1/settings/providers/missing/test", json={})
    assert missing_test.status_code == 404 and missing_test.json()["error"]["code"] == "PROVIDER_NOT_FOUND"
    client.app.state.provider_test_transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={
        "data": [{"id": "model-z"}, {"id": "model-a"}, {"id": "model-z"}, {"name": "ignored"}],
    }))
    models = client.get("/api/v1/settings/providers/provider-1/models")
    assert models.status_code == 200
    assert models.json()["data"]["models"] == [
        {"id": "model-a", "name": "model-a"}, {"id": "model-z", "name": "model-z"},
    ]
    detail = client.get("/api/v1/settings/providers/provider-1").json()["data"]
    assert detail["selected_model"] == "model-z" and detail["apiKey"] == ""
    listed = client.get("/api/v1/settings/providers").json()["data"]
    assert listed[0]["selected_model"] == "model-z" and listed[0]["apiKey"] == ""
    assert client.put("/api/v1/settings/providers/provider-1", json={"name": "Renamed"}).json()["data"]["selected_model"] == "model-z"
    changed = client.put("/api/v1/settings/providers/provider-1", json={"selected_model": "model-a"}).json()["data"]
    assert changed["selected_model"] == "model-a"
    cleared = client.put("/api/v1/settings/providers/provider-1", json={"selected_model": None}).json()["data"]
    assert cleared["selected_model"] is None
    tested = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert tested.status_code == 200 and tested.json()["data"]["latency_ms"] >= 0
    assert SECRET not in models.text and SECRET not in tested.text


def test_provider_generation_test_uses_selected_model_without_returning_generated_text(client, runtime, caplog):
    caplog.set_level("INFO", logger="stella_desktop_api.provider")
    created = client.post("/api/v1/settings/providers", json=provider(selected_model="selected-model"))
    assert created.status_code == 201
    seen = []

    def respond(request):
        seen.append(request)
        assert str(request.url) == "https://models.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        assert body["model"] == "selected-model"
        # K6: the probe uses the real generation request shape.
        assert "max_tokens" not in body
        assert body["stream"] is True
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok":true,"note":"private generated text"}'}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        })

    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == 200, response.text
    assert set(response.json()["data"]) == {"reachable", "latency_ms", "model", "generation_ok"}
    assert response.json()["data"]["reachable"] is True
    assert response.json()["data"]["generation_ok"] is True
    assert response.json()["data"]["model"] == "selected-model"
    assert type(response.json()["data"]["latency_ms"]) is int
    assert len(seen) == 1
    assert SECRET not in response.text and "private generated text" not in response.text
    assert SECRET not in caplog.text and "private generated text" not in caplog.text
    runtime_log = next(
        item for item in reversed(client.app.state.runtime_log_buffer.tail(100))
        if item["message"] == "provider_generation_probe_succeeded"
        and item["detail"].get("provider_id") == "provider-1"
    )
    assert runtime_log["detail"]["prompt_tokens"] == 5
    assert runtime_log["detail"]["completion_tokens"] == 1
    assert runtime_log["detail"]["generation_ok"] is True
    assert "private generated text" not in str(runtime_log)
    with runtime.store.transaction() as tx:
        row = tx.execute(
            "SELECT payload_json FROM desktop_documents "
            "WHERE kind='provider_test' AND scope_id='desktop' AND role_id='' AND id='provider-1'"
        ).fetchone()
    record = json.loads(row[0])["generation"]  # D10: one entry per mode
    assert record["tested"] == "generation" and record["generation_ok"] is True
    assert record["model"] == "selected-model"


def test_provider_generation_requires_selected_model_without_upstream_request(client):
    assert client.post("/api/v1/settings/providers", json=provider()).status_code == 201
    seen = []
    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda request: seen.append(request) or httpx.Response(200, json={})
    )

    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "MODEL_NOT_SELECTED"
    assert seen == []
    missing = client.post("/api/v1/settings/providers/missing/test", json={"mode": "generation"})
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "PROVIDER_NOT_FOUND"


@pytest.mark.parametrize(("upstream_status", "error_code"), [
    (401, "UPSTREAM_UNAUTHORIZED"),
    (404, "UPSTREAM_NOT_FOUND"),
    (429, "UPSTREAM_RATE_LIMITED"),
    (503, "UPSTREAM_SERVER_ERROR"),
])
def test_provider_generation_errors_match_r2_codes_and_redact_body(client, upstream_status, error_code):
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="selected-model")).status_code == 201
    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda _request: httpx.Response(upstream_status, text=SECRET)
    )

    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == error_code
    assert response.json()["error"]["details"]["reachable"] is False
    assert response.json()["error"]["details"]["upstream_status"] == upstream_status
    assert SECRET not in response.text


def test_provider_generation_rejects_invalid_upstream_response(client):
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="selected-model")).status_code == 201
    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"choices": []})
    )

    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert response.json()["error"]["details"]["upstream_status"] == 200


def test_provider_generation_has_its_own_timeout_and_reports_empty_or_truncated_replies(client, caplog):
    """Thinking models behind relays: generation gets 30 s (lists keep 8 s). K6: a reply with
    only reasoning is empty_content, a length finish is UPSTREAM_OUTPUT_TRUNCATED."""
    assert client.app.state.provider_test_timeout_seconds == 8.0
    assert client.app.state.provider_generation_timeout_seconds == 30.0
    caplog.set_level("INFO", logger="stella_desktop_api.provider")
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="thinking-model")).status_code == 201
    # Scaled-down budgets keep the gate fast: 0.05 s stands for 8 s, 0.6 s for 30 s.
    client.app.state.provider_test_timeout_seconds = 0.05
    client.app.state.provider_generation_timeout_seconds = 0.6
    state = {"delay": 0.2, "content": '{"ok":true}', "finish": "stop"}

    async def respond(request):
        await asyncio.sleep(state["delay"])
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "thinking-model"}]})
        assert "max_tokens" not in json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"index": 0, "finish_reason": state["finish"],
                                                      "message": {"role": "assistant", "content": state["content"],
                                                                  "reasoning_content": "private thoughts"}}]})

    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    generate = lambda: client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})  # noqa: E731
    # Slower than the list budget, within the generation budget: success.
    response = generate()
    assert response.status_code == 200, response.text
    assert response.json()["data"]["generation_ok"] is True and response.json()["data"]["reachable"] is True
    records = [record for record in caplog.records if getattr(record, "generation_ok", False)]
    assert records and records[-1].has_reasoning is True and records[-1].streamed is True
    # Only reasoning, no answer: a concrete reason instead of a generic failure.
    state["content"] = None
    empty = generate()
    assert (empty.status_code, empty.json()["error"]["code"]) == (502, "UPSTREAM_INVALID_RESPONSE")
    assert empty.json()["error"]["details"]["reason"] == "empty_content"
    state["finish"] = "length"
    cut = generate()
    assert (cut.status_code, cut.json()["error"]["code"]) == (502, "UPSTREAM_OUTPUT_TRUNCATED")
    assert cut.json()["error"]["details"]["finish_reason"] == "length"
    assert "private thoughts" not in caplog.text
    # Listing models keeps the short budget.
    listed = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "models"})
    assert (listed.status_code, listed.json()["error"]["code"]) == (504, "UPSTREAM_TIMEOUT")
    # Past the generation budget it is still a timeout.
    state.update(delay=0.9, content='{"ok":true}', finish="stop")
    late = generate()
    assert (late.status_code, late.json()["error"]["code"]) == (504, "UPSTREAM_TIMEOUT")
    # A content that is neither text nor a list of text blocks is still an invalid response.
    state.update(delay=0, content={"unexpected": True})
    invalid = generate()
    assert (invalid.status_code, invalid.json()["error"]["code"]) == (502, "UPSTREAM_INVALID_RESPONSE")
    assert invalid.json()["error"]["details"]["reason"] == "content_type"


def test_provider_generation_rejects_oversized_upstream_response(client):
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="selected-model")).status_code == 201
    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, content=b"x" * 1_048_577)
    )

    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert response.json()["error"]["details"]["upstream_status"] == 200


@pytest.mark.parametrize(("failure", "status", "error_code"), [
    ("timeout", 504, "UPSTREAM_TIMEOUT"),
    ("unreachable", 502, "UPSTREAM_UNREACHABLE"),
])
def test_provider_generation_maps_transport_errors_without_echoing_exception(client, failure, status, error_code):
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="selected-model")).status_code == 201

    def respond(request):
        if failure == "timeout":
            raise httpx.ReadTimeout(SECRET, request=request)
        raise httpx.ConnectError(SECRET, request=request)

    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert response.status_code == status
    assert response.json()["error"]["code"] == error_code
    assert response.json()["error"]["details"]["reachable"] is False
    assert SECRET not in response.text


def test_provider_test_mode_rejects_unknown_mode(client):
    response = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "chat"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_INPUT"


def test_settings_provider_update_preserves_omitted_selected_model(client):
    created = client.post("/api/v1/settings/providers", json=provider(selected_model="model-a"))
    assert created.status_code == 201

    response = client.post("/api/v1/settings", json={"providers": [provider(name="Updated without model field")]})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["providers"][0]["selected_model"] == "model-a"

    cleared = client.post("/api/v1/settings", json={"providers": [provider(selected_model=None)]})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["data"]["providers"][0]["selected_model"] is None


def test_active_provider_activation_updates_runtime_and_guards_all_removal_paths(runtime, monkeypatch):
    class StartupProvider:
        timeout_seconds = 10
        retry_attempts = 0
        retry_backoff_seconds = 0

        def complete(self, _request):
            return "startup"

    class Service:
        def __init__(self):
            self.runtime = runtime
            self.provider = StartupProvider()
            self.model = "startup-model"

        def text_provider_snapshot(self):
            return SimpleNamespace(provider=self.provider)

        def set_active_text_provider(self, provider_value, model, provider_id):
            self.provider = provider_value
            self.model = model
            self.provider_id = provider_id

        def clear_active_text_provider(self):
            self.provider = StartupProvider()
            self.model = "startup-model"
            self.provider_id = None

    service = Service()
    client = client_for(create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY))

    created = client.post("/api/v1/settings/providers", json=provider(selected_model=None))
    assert created.status_code == 201 and created.json()["data"]["active"] is False
    disabled_provider = client.post("/api/v1/settings/providers", json=provider(
        id="provider-disabled", selected_model="model-disabled", enabled=False,
    ))
    assert disabled_provider.status_code == 201
    disabled_activation = client.put("/api/v1/settings/active-provider", json={"provider_id": "provider-disabled"})
    assert disabled_activation.status_code == 409
    assert disabled_activation.json()["error"]["code"] == "CONFLICT"
    rejected = client.put("/api/v1/settings/active-provider", json={"provider_id": "provider-1"})
    assert rejected.status_code == 422 and rejected.json()["error"]["code"] == "MODEL_NOT_SELECTED"
    assert client.app.state.desktop.settings()["active_provider_id"] is None

    updated = client.put("/api/v1/settings/providers/provider-1", json={"selected_model": "model-a"})
    assert updated.status_code == 200 and updated.json()["data"]["selected_model"] == "model-a"
    activated = client.put("/api/v1/settings/active-provider", json={"provider_id": "provider-1"})
    assert activated.status_code == 200
    assert activated.json()["data"] == {
        "provider_id": "provider-1", "model": "model-a", "applied": True, "requires_restart": False,
    }
    assert SECRET not in activated.text
    assert service.provider_id == "provider-1" and service.model == "model-a"
    assert service.provider.api_url == "https://models.invalid/v1/chat/completions"
    assert service.provider.api_key == SECRET
    assert client.get("/api/v1/settings").json()["data"]["providers"][0]["active"] is True
    assert client.get("/api/v1/settings/providers/provider-1").json()["data"]["active"] is True

    edited = client.put("/api/v1/settings/providers/provider-1", json={
        "endpoint": "https://updated.invalid/v2", "apiKey": "replacement-secret", "selected_model": "model-b",
    })
    assert edited.status_code == 200, edited.text
    assert service.provider.api_url == "https://updated.invalid/v2/chat/completions"
    assert service.provider.api_key == "replacement-secret" and service.model == "model-b"

    desktop = client.app.state.desktop
    saved_before_failure = desktop._save

    def fail_settings_save(*_args, **_kwargs):
        raise RuntimeError("simulated settings transaction failure")

    monkeypatch.setattr(desktop, "_save", fail_settings_save)
    from app.api.v1.routes.settings import apply_active_provider_config

    def apply_service_config(config):
        return apply_active_provider_config(service, desktop, config)

    with pytest.raises(RuntimeError, match="simulated settings transaction failure"):
        desktop.provider("provider-1", {"selected_model": "model-c"},
                         on_active_provider_change=apply_service_config)
    assert desktop.settings()["providers"][0]["selected_model"] == "model-b"
    assert service.provider.api_key == "replacement-secret" and service.model == "model-b"
    monkeypatch.setattr(desktop, "_save", saved_before_failure)

    disabled = client.put("/api/v1/settings/providers/provider-1", json={"enabled": False})
    assert disabled.status_code == 409 and disabled.json()["error"]["code"] == "PROVIDER_IN_USE"

    deleted = client.delete("/api/v1/settings/providers/provider-1")
    assert deleted.status_code == 409 and deleted.json()["error"]["code"] == "PROVIDER_IN_USE"
    batch_removed = client.post("/api/v1/settings", json={"providers": []})
    assert batch_removed.status_code == 409 and batch_removed.json()["error"]["code"] == "PROVIDER_IN_USE"
    batch_cleared = client.post("/api/v1/settings", json={"providers": [provider(selected_model=None)]})
    assert batch_cleared.status_code == 422 and batch_cleared.json()["error"]["code"] == "MODEL_NOT_SELECTED"
    assert client.app.state.desktop.settings()["active_provider_id"] == "provider-1"
    assert client.app.state.desktop.provider("provider-1")["selected_model"] == "model-b"

    service2 = Service()
    app2 = create_app(stella_service=service2, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    assert not hasattr(service2, "provider_id")
    with client_for(app2) as restarted:
        assert service2.provider_id == "provider-1" and service2.model == "model-b"
        assert restarted.get("/api/v1/settings").json()["data"]["active_provider_id"] == "provider-1"

    with runtime.store.transaction() as tx:
        row = tx.execute(
            "SELECT payload_json FROM desktop_documents WHERE kind='settings' AND scope_id='desktop' AND id='settings'"
        ).fetchone()
        settings = json.loads(row[0])
        settings["providers"][0]["apiKey"] = "fernet:damaged-ciphertext"
        settings["advanced"]["logLevel"] = "corrupt-level"
        tx.execute(
            "UPDATE desktop_documents SET payload_json=? WHERE kind='settings' AND scope_id='desktop' AND id='settings'",
            (json.dumps(settings),),
        )
    service3 = Service()
    app3 = create_app(stella_service=service3, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for(app3) as degraded:
        settings_response = degraded.get("/api/v1/settings")
        assert settings_response.status_code == 200
        assert settings_response.json()["data"]["applied"] is False


def test_active_provider_api_updates_real_core_binding(tmp_path):
    from stella.runtime import StellaConfig, StellaRuntime
    from stella.service import StellaService, StellaServiceConfig
    from stella.proactive import PollConfig, ProactiveMessageGenerator, ProactivePoller
    from stella.media import StickerCatalog

    core_runtime = core_runtime_for_test(tmp_path / "active-provider-core")

    class Provider:
        timeout_seconds = 10
        retry_attempts = 0
        retry_backoff_seconds = 0

        def complete(self, _request):
            return "startup"

    class Channel:
        def send_text(self, *_args):
            return "sent"

    startup_provider = Provider()
    channel = Channel()
    poller = ProactivePoller(
        PollConfig(enabled=False),
        generator=ProactiveMessageGenerator(startup_provider, model="startup-model", sticker_catalog=StickerCatalog()),
        channel=channel,
    )
    service = StellaService(
        core_runtime, startup_provider, channel,
        config=StellaServiceConfig(
            model="startup-model", memory_extraction_enabled=False, belief_extraction_enabled=False,
            consolidation_enabled=False, retention_enabled=False, promotion_enabled=False,
            embedding_index_enabled=False,
        ),
        poller=poller,
    )
    client = client_for(create_app(
        stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY,
    ))
    try:
        assert client.post("/api/v1/settings/providers", json=provider(selected_model="model-live")).status_code == 201
        response = client.put("/api/v1/settings/active-provider", json={"provider_id": "provider-1"})
        assert response.status_code == 200, response.text
        binding = service.text_provider_snapshot()
        assert binding.model == "model-live" and binding.provider_id == "provider-1"
        assert binding.provider.api_url == "https://models.invalid/v1/chat/completions"
        assert binding.provider.api_key == SECRET
        assert core_runtime.conversation_context.model == "model-live"
    finally:
        core_runtime.close()


def test_active_provider_compensation_failure_keeps_original_write_error(client, monkeypatch):
    store = client.app.state.desktop
    store.provider("provider-1", provider(selected_model="model-a"), create=True)

    def fail_save(*_args, **_kwargs):
        raise OSError("settings write failed")

    def fail_restore(config):
        if config is None:
            raise RuntimeError("runtime restore failed")

    monkeypatch.setattr(store, "_save", fail_save)
    with pytest.raises(OSError, match="settings write failed") as raised:
        store.set_active_provider("provider-1", on_active_provider_change=fail_restore)

    assert isinstance(raised.value.__cause__, RuntimeError)
    assert any("compensation failed" in note for note in getattr(raised.value, "__notes__", ()))
    assert store.settings()["active_provider_id"] is None


def test_advanced_setting_capabilities_are_reported_and_log_level_applies(client):
    import logging

    original_level = logging.getLogger().level
    try:
        saved = client.post("/api/v1/settings", json={"advanced": {"logLevel": "debug", "enableCache": False}})
        assert saved.status_code == 200
        status = saved.json()["data"]["advanced_status"]
        assert status["logLevel"] == {"applied": True, "requires_restart": False, "supported": True}
        for key in ("enableCache", "cacheTTL", "enableMetrics", "autoBackup"):
            assert status[key] == {"applied": False, "requires_restart": False, "supported": False}
        assert logging.getLogger().level == logging.DEBUG
        loaded = client.get("/api/v1/settings/advanced").json()["data"]
        assert loaded["status"] == status
        assert loaded["logLevel"] == "debug" and loaded["enableCache"] is False

        restarted_app = create_app(
            stella_service=SimpleNamespace(runtime=client.app.state.stella_runtime),
            api_key=KEY,
            desktop_encryption_key=CIPHER_KEY,
        )
        with client_for(restarted_app):
            assert logging.getLogger().level == logging.DEBUG
    finally:
        logging.getLogger().setLevel(original_level)


@pytest.mark.parametrize("mode,status,code,upstream_status", [
    ("redirect", 502, "UPSTREAM_INVALID_RESPONSE", 302),
    ("timeout", 504, "UPSTREAM_TIMEOUT", None),
    ("failure", 502, "UPSTREAM_UNAUTHORIZED", 401),
    ("forbidden", 502, "UPSTREAM_UNAUTHORIZED", 403),
    ("not_found", 502, "UPSTREAM_NOT_FOUND", 404),
    ("rate_limited", 502, "UPSTREAM_RATE_LIMITED", 429),
    ("server_error", 502, "UPSTREAM_SERVER_ERROR", 503),
    ("unreachable", 502, "UPSTREAM_UNREACHABLE", None),
    ("invalid", 502, "UPSTREAM_INVALID_RESPONSE", 200),
    ("invalid_structure", 502, "UPSTREAM_INVALID_RESPONSE", 200),
    ("large", 502, "UPSTREAM_INVALID_RESPONSE", 200),
])
def test_provider_probe_failures_are_bounded_and_redacted(client, caplog, mode, status, code, upstream_status):
    client.post("/api/v1/settings/providers", json=provider())
    seen = []
    def respond(request):
        seen.append(str(request.url))
        if mode == "timeout":
            raise httpx.ReadTimeout(SECRET, request=request)
        if mode == "redirect":
            return httpx.Response(302, headers={"Location": "https://exfil.invalid/"}, text=SECRET)
        if mode == "failure":
            return httpx.Response(401, text=SECRET)
        if mode == "forbidden":
            return httpx.Response(403, text=SECRET)
        if mode == "not_found":
            return httpx.Response(404, text=SECRET)
        if mode == "rate_limited":
            return httpx.Response(429, text=SECRET)
        if mode == "server_error":
            return httpx.Response(503, text=SECRET)
        if mode == "unreachable":
            raise httpx.ConnectError(SECRET, request=request)
        if mode == "large":
            return httpx.Response(200, content=b" " * 1_048_577)
        if mode == "invalid_structure":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(200, text=SECRET)
    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    response = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert response.status_code == status, response.text
    assert len(seen) == 1 and SECRET not in response.text and SECRET not in caplog.text
    failure = response.json()
    assert set(failure) == {"success", "error", "meta"}
    assert failure["success"] is False
    assert failure["error"]["code"] == code
    details = failure["error"]["details"]
    assert details["reachable"] is False and type(details["latency_ms"]) is int
    if upstream_status is None:
        assert "upstream_status" not in details
    else:
        assert details["upstream_status"] == upstream_status
    assert failure["meta"]["request_id"] == response.headers["X-Request-ID"]
    assert SECRET not in failure["error"]["message"]


def test_provider_probe_total_timeout_stops_continuous_trickle(client):
    client.post("/api/v1/settings/providers", json=provider())
    closed = []
    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.002)
                yield b" "
        async def aclose(self):
            closed.append(True)
    client.app.state.provider_test_transport = httpx.MockTransport(lambda _req: httpx.Response(200, stream=Trickle()))
    client.app.state.provider_test_timeout_seconds = 0.03
    response = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert response.status_code == 504 and closed


def test_memory_crud_preserves_core_fields_and_scope_isolation(client, runtime):
    item = memory(client, tags=["tag"], relatedMemories=["other"])
    record = runtime.store.get(item["id"])
    record = replace(record, source="core-original", access_count=4, origin_memory_id="origin",
                     provenance={"source_event_ids": ["event-1"]}, metadata={**record.metadata, "privateCoreField": 7})
    runtime.store.put(record)
    for method in ("GET", "PUT", "DELETE"):
        response = client.request(method, f"/api/v1/memory/{item['id']}?scope_id=scope-b", json={"content": "forbidden"} if method == "PUT" else None)
        assert response.status_code == 404
    assert runtime.store.get(item["id"]) == record
    response = client.put(f"/api/v1/memory/{item['id']}?scope_id=scope-a", json={"title": "Edited", "content": "Updated body"})
    assert response.status_code == 200, response.text
    updated = runtime.store.get(item["id"])
    assert updated.source == record.source and updated.provenance == record.provenance
    assert updated.access_count == 4 and updated.origin_memory_id == "origin"
    assert updated.metadata["privateCoreField"] == 7 and updated.metadata["tags"] == ["tag"]
    assert client.get(f"/api/v1/memory/{item['id']}?scope_id=scope-a").json()["data"]["title"] == "Edited"
    assert client.delete(f"/api/v1/memory/{item['id']}?scope_id=scope-a").json()["data"]["soft_deleted"] is True
    assert runtime.store.get(item["id"]).lifecycle is Lifecycle.TOMBSTONED
    assert client.get(f"/api/v1/memory/{item['id']}?scope_id=scope-a").status_code == 404
    assert client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["total"] == 0


def test_memory_pagination_search_static_route_tags_and_validation(client, runtime):
    memory(client, title="Zebra", content="cat record", tags=["a", "b"])
    memory(client, title="Alpha", content="cat record", tags=["a"])
    memory(client, scope_id="scope-b", title="Other", content="cat record")
    response = client.get("/api/v1/memory", params={"scope_id": "scope-a", "sortBy": "title", "sortOrder": "asc", "pageSize": 1})
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 2 and response.json()["data"]["items"][0]["title"] == "Alpha"
    search = client.get("/api/v1/memory/search?scope_id=scope-a&q=cat").json()["data"]
    assert search["total"] == 2
    tagged = client.get("/api/v1/memory", params=[("scope_id", "scope-a"), ("tags", "a"), ("tags", "b")])
    assert tagged.json()["data"]["total"] == 1
    assert all(r.access_count == 0 for r in runtime.store.list())
    # D24 §7.1: an omitted scope means wechatauto, which this test role is not bound to.
    assert client.get("/api/v1/memory/search?q=cat").json()["error"]["code"] == "ROLE_SCOPE_UNBOUND"
    assert client.get("/api/v1/memory?scope_id=%20%20").status_code == 422
    assert client.post("/api/v1/memory", json={"scope_id": "a", "title": "x", "content": " "}).status_code == 422


def test_memory_projection_tolerates_malformed_core_metadata(client, runtime):
    item = memory(client)
    original = runtime.store.get(item["id"])
    runtime.store.put(replace(original, metadata={**original.metadata, "title": 7, "tags": None, "relatedMemories": "bad"}))
    listing = client.get("/api/v1/memory?scope_id=scope-a")
    assert listing.status_code == 200
    projected = listing.json()["data"]["items"][0]
    assert projected["title"] == original.content[:80]
    assert projected["tags"] == [] and projected["relatedMemories"] == []
    assert client.get("/api/v1/memory/search?scope_id=scope-a&q=Body").status_code == 200
    detail = client.get(f"/api/v1/memory/{item['id']}?scope_id=scope-a")
    assert detail.status_code == 200 and detail.json()["data"]["tags"] == []


def test_contact_catalog_persists_profiles_are_projections_and_delete_retains_memory(client, runtime):
    response = client.post("/api/v1/contacts?scope_id=scope-a", json={"id": "entity-1", "name": "Alice", "tags": ["friend"]})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["profile"]["interaction_summary"]["relationship_evidence_count"] == 0
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"id": "entity-1", "name": "Alice"}).status_code == 409
    note = memory(client, entity_ids=["entity-1"])
    detail = client.get("/api/v1/contacts/entity-1?scope_id=scope-a").json()["data"]
    assert detail["profile"]["interaction_summary"]["memory_count"] == 1
    assert client.get("/api/v1/contacts/entity-1?scope_id=scope-b").status_code == 404
    assert client.put("/api/v1/contacts/entity-1?scope_id=scope-a", json={"name": "Alice updated"}).status_code == 200
    restarted_client = client_for(make_app(runtime))
    found = restarted_client.get("/api/v1/contacts?scope_id=scope-a&search=updated&pageSize=1").json()["data"]
    assert found["total"] == 1 and found["items"][0]["id"] == "entity-1"
    assert restarted_client.delete("/api/v1/contacts/entity-1?scope_id=scope-a").status_code == 200
    assert runtime.store.get(note["id"]).lifecycle is Lifecycle.ACTIVE
    assert restarted_client.get("/api/v1/contacts/entity-1?scope_id=scope-a").status_code == 404
    assert client.get("/api/v1/contacts").json()["error"]["code"] == "ROLE_SCOPE_UNBOUND"  # D24 §7.1


def test_contact_entity_id_links_management_contact_to_core_profile(client, runtime):
    response = client.post("/api/v1/contacts?scope_id=scope-a", json={
        "id": "catalog-contact", "entity_id": "core-entity", "name": "Linked contact",
    })
    assert response.status_code == 201, response.text
    assert response.json()["data"]["id"] == "catalog-contact"
    assert response.json()["data"]["entity_id"] == "core-entity"

    memory(client, entity_ids=["core-entity"])
    detail = client.get("/api/v1/contacts/catalog-contact?scope_id=scope-a").json()["data"]
    assert detail["profile"]["entity_id"] == "core-entity"
    assert detail["profile"]["interaction_summary"]["memory_count"] == 1
    contacts = client.get("/api/v1/contacts?scope_id=scope-a").json()["data"]["items"]
    managed = next(item for item in contacts if item["id"] == "catalog-contact")
    assert managed["entity_id"] == "core-entity"
    assert managed["profile"]["entity_id"] == "core-entity"

    listed = client.get("/api/v1/contacts/list?scope_id=scope-a").json()["data"]["contacts"]
    linked = next(item for item in listed if item["entity_id"] == "core-entity")
    assert linked["nickname"] == "Linked contact"

    updated = client.put("/api/v1/contacts/catalog-contact?scope_id=scope-a", json={"entity_id": "other-entity"})
    assert updated.status_code == 200
    assert updated.json()["data"]["entity_id"] == "other-entity"
    assert updated.json()["data"]["profile"]["entity_id"] == "other-entity"
    remapped = client.get("/api/v1/contacts/list?scope_id=scope-a").json()["data"]["contacts"]
    assert next(item for item in remapped if item["entity_id"] == "other-entity")["nickname"] == "Linked contact"
    # D25 §2.1: no name anywhere → the masked ID, never the raw entity ID.
    unlinked = next(item for item in remapped if item["entity_id"] == "core-entity")
    assert unlinked["nickname"] == unlinked["display_name"] == "微信用户 ··tity"
    assert unlinked["display_name_source"] == "masked_id" and unlinked["in_address_book"] is False


def test_contact_entity_id_is_unique_per_scope(client):
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={
        "id": "first", "entity_id": "shared-entity", "name": "First",
    }).status_code == 201
    duplicate = client.post("/api/v1/contacts?scope_id=scope-a", json={
        "id": "second", "entity_id": "shared-entity", "name": "Second",
    })
    assert duplicate.status_code == 409
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={
        "id": "second", "entity_id": "other-entity", "name": "Second",
    }).status_code == 201
    update = client.put("/api/v1/contacts/second?scope_id=scope-a", json={"entity_id": "shared-entity"})
    assert update.status_code == 409
    other_scope = client.post("/api/v1/contacts?scope_id=scope-b", json={
        "id": "second", "entity_id": "shared-entity", "name": "Second",
    })
    assert other_scope.status_code == 201


def test_contact_profile_defaults_legacy_entity_id_to_catalog_id(client):
    created = client.post("/api/v1/contacts?scope_id=scope-a", json={"id": "legacy-id", "name": "Legacy"})
    assert created.status_code == 201
    assert created.json()["data"]["entity_id"] == "legacy-id"
    detail = client.get("/api/v1/contacts/legacy-id?scope_id=scope-a").json()["data"]
    assert detail["profile"]["entity_id"] == "legacy-id"


def test_contact_entity_id_rejects_explicit_null_and_invalid_values(client):
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "x", "entity_id": None}).status_code == 422
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "x", "entity_id": "../private"}).status_code == 422
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "x", "entity_id": ".."}).status_code == 422
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "x", "entity_id": "."}).status_code == 422
    assert client.put("/api/v1/contacts/missing?scope_id=scope-a", json={"entity_id": None}).status_code == 422
    assert client.put("/api/v1/contacts/missing?scope_id=scope-a", json={"entity_id": ".."}).status_code == 422


def test_role_json_catalog_crud_restart_and_no_activation(client, runtime):
    before = runtime.config
    response = client.post("/api/v1/roles", json={"id": "catalog-1", "name": "Catalog", "characteristics": {"prompt": "__import__('os')"}})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["status"] == "draft"
    assert client.post("/api/v1/roles/catalog-1/activate").json()["error"]["code"] == "ROLE_DRAFT_CANNOT_ACTIVATE"
    assert client.post("/api/v1/roles", json={"id": "catalog-1", "name": "Duplicate"}).status_code == 409
    assert client.post("/api/v1/roles/import", json={"path": "D:/arbitrary.py"}).status_code == 422
    assert client.post("/api/v1/roles/import", content=b"print('never execute')", headers={"Content-Type": "application/octet-stream"}).status_code == 422
    assert client.put("/api/v1/roles/catalog-1", json={"name": "Changed"}).status_code == 200
    other = client_for(make_app(runtime))
    assert other.get("/api/v1/roles/catalog-1").json()["data"]["name"] == "Changed"
    assert other.get("/api/v1/roles?search=Changed&pageSize=1").json()["data"]["total"] == 1
    assert runtime.config is before
    assert other.delete("/api/v1/roles/catalog-1").status_code == 200
    assert other.get("/api/v1/roles/catalog-1").status_code == 404
    assert client.put("/api/v1/roles/missing", json={"name": "missing"}).status_code == 404


def test_persona_validation_and_world_strict_are_real_and_atomic(client, monkeypatch, tmp_path):
    import shutil
    import app.api.v1.routes.roles as roles
    source = roles.ROLE_ROOT
    isolated = tmp_path / "roles"
    shutil.copytree(source, isolated)
    monkeypatch.setattr(roles, "ROLE_ROOT", isolated)
    prompt = client.get("/api/v1/roles/shiroha/persona-prompt")
    assert prompt.status_code == 200 and "WeChatVoiceState" not in prompt.json()["data"]["text"]
    original = prompt.json()["data"]["text"]
    version = prompt.json()["data"]["version"]
    checked = client.post("/api/v1/roles/shiroha/persona-prompt/validate",
                          json={"content": "   ", "version": version})
    assert checked.status_code == 200 and checked.json()["data"]["valid"] is False
    invalid = client.post("/api/v1/roles/shiroha/persona-prompt/update",
                          json={"content": "   ", "version": version})
    assert invalid.status_code == 422
    assert not (isolated / "shiroha" / "wechat_persona_prompt.override.txt").exists()
    edited = "Persona test marker."
    updated = client.post("/api/v1/roles/shiroha/persona-prompt/update",
                          json={"content": edited, "version": version})
    assert updated.status_code == 200 and updated.json()["data"]["requires_restart"] is True
    returned_prompt = client.get("/api/v1/roles/shiroha/persona-prompt").json()["data"]
    assert returned_prompt["text"] == edited and "code" not in returned_prompt
    assert client.post("/api/v1/roles/shiroha/persona-prompt/update",
                       json={"content": "Stale edit", "version": version}).status_code == 409
    assert (isolated / "shiroha" / "wechat_persona_prompt.py").is_file()
    world = client.get("/api/v1/roles/shiroha/world/world").json()["data"]["content"]
    assert client.post("/api/v1/roles/shiroha/world/world/validate", json={"content": world}).json()["data"]["valid"]
    bad_yaml = client.post("/api/v1/roles/shiroha/world/world/validate", json={"content": "bad: ["}).json()["data"]
    assert bad_yaml["valid"] is False and bad_yaml["errors"][0]["line"] >= 1
    assert bad_yaml["errors"][0]["code"] == "WORLD_YAML_INVALID"
    assert set(bad_yaml["errors"][0]) == {"file", "line", "column", "severity", "code", "message"}
    assert client.post("/api/v1/roles/shiroha/world/world/update", json={"content": "bad: ["}).status_code == 422
    assert client.get("/api/v1/roles/shiroha/world/world").json()["data"]["content"] == world
    saved_world = client.post("/api/v1/roles/shiroha/world/world/update", json={"content": world})
    assert saved_world.status_code == 200 and saved_world.json()["data"]["requires_restart"] is True
    strict = client.post("/api/v1/roles/shiroha/world/validate-strict")
    assert strict.status_code == 200 and strict.json()["data"]["valid"] is True
    assert strict.json()["data"]["statistics"]["activities_count"] == 28


def test_role_zip_import_export_and_traversal_rejection(client, monkeypatch, tmp_path):
    import shutil
    import app.api.v1.routes.roles as roles
    source = roles.ROLE_ROOT
    isolated = tmp_path / "roles"
    shutil.copytree(source, isolated)
    monkeypatch.setattr(roles, "ROLE_ROOT", isolated)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in roles.ROLE_FILES:
            archive.writestr(name, (isolated / "shiroha" / name).read_bytes())
    imported = client.post("/api/v1/roles/import?on_conflict=new_role", content=buffer.getvalue(), headers={"Content-Type": "application/zip"})
    assert imported.status_code == 201, imported.text
    body = imported.json()["data"]
    assert body["source"] == "imported" and body["status"] == "inactive" and body["applied"] is False
    assert body["file_count"] == len(roles.ROLE_FILES) and body["role"]["role_id"] == body["role_id"]
    assert client.get("/api/v1/roles/list").json()["data"][0]["role_id"] == "shiroha"
    imported_export = client.get(f"/api/v1/roles/{body['role_id']}/export")
    assert imported_export.status_code == 200
    with zipfile.ZipFile(io.BytesIO(imported_export.content)) as package:
        assert json.loads(package.read("manifest.json"))["role_id"] == body["role_id"]
    exported = client.get("/api/v1/roles/shiroha/export")
    assert exported.status_code == 200 and exported.headers["content-type"] == "application/zip"
    assert exported.headers["content-disposition"].endswith('.sor"')
    marker = isolated / "shiroha" / "wechat_persona_prompt.override.txt"
    marker.write_text("Persona export marker.", encoding="utf-8")
    exported = client.get("/api/v1/roles/shiroha/export")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        assert set(archive.namelist()) == set(roles.STELLA_REQUIRED_FILES) | set(roles.LEGACY_WORLD_FILES) | {"assets/illustration.png"}
        for name in roles.LEGACY_WORLD_FILES:
            assert archive.read(name) == (isolated / 'shiroha' / name).read_bytes()
        assert "Persona export marker." in archive.read("persona/prompt.txt").decode("utf-8")
        from stella.roles.shiroha.wechat_persona_prompt import WECHAT_VOICE_RULES
        assert yaml.safe_load(archive.read("persona/rules.yaml"))["rules"] == WECHAT_VOICE_RULES
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["stella_spec_version"] == "1.0.0" and manifest["role_id"] == "shiroha"
        assert archive.read("assets/avatar.png").startswith(b"\x89PNG\r\n\x1a\n")
        from PIL import Image
        with Image.open(io.BytesIO(archive.read("assets/illustration.png"))) as illustration:
            assert illustration.format == "PNG"
            with Image.open(isolated / "shiroha/assets/illustration.webp") as source_illustration:
                assert illustration.size == source_illustration.size
                assert illustration.convert("RGBA").tobytes() == source_illustration.convert("RGBA").tobytes()
        schedule = yaml.safe_load(archive.read("world/schedule.yaml"))
        assert schedule["slot_definition"] and schedule["school"]["enabled"] is True
        assert "activities" not in schedule
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../escape.py", "raise RuntimeError(1)")
    assert client.post("/api/v1/roles/import", content=bad.getvalue(), headers={"Content-Type": "application/zip"}).status_code == 422
    monkeypatch.setattr(roles, "MAX_ROLE_ZIP_BYTES", 64)
    assert client.post("/api/v1/roles/import", content=b"x" * 65, headers={"Content-Type": "application/zip"}).status_code == 413


def test_stella_import_validation_catalog_only_and_export(client):
    package = stella_archive(manifest_patch={"role_id": "moon-role"})
    imported = client.post("/api/v1/roles/import", content=package, headers={"Content-Type": "application/zip"})
    assert imported.status_code == 201, imported.text
    data = imported.json()["data"]
    assert data["source"] == "imported" and data["status"] == "inactive" and data["applied"] is False
    assert data["package_available"] is True and data["file_count"] == 6
    exported = client.get("/api/v1/roles/moon-role/export")
    assert exported.status_code == 200 and exported.headers["content-disposition"].endswith(".sor\"")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as package_archive:
        assert json.loads(package_archive.read("manifest.json"))["role_id"] == "moon-role"

    bad_traversal = stella_archive(file_patch={"../escape.txt": b"never extract"})
    assert client.post("/api/v1/roles/import", content=bad_traversal,
                       headers={"Content-Type": "application/zip"}).status_code == 422
    bad_yaml = stella_archive(file_patch={"world/places.yaml": b"- not-a-mapping\n"})
    assert client.post("/api/v1/roles/import", content=bad_yaml,
                       headers={"Content-Type": "application/zip"}).status_code == 422
    bad_manifest = stella_archive(manifest_patch={"stella_spec_version": "9.9"})
    assert client.post("/api/v1/roles/import", content=bad_manifest,
                       headers={"Content-Type": "application/zip"}).status_code == 422
    extra_manifest_field = stella_archive(manifest_patch={"unexpected": "field"})
    assert client.post("/api/v1/roles/import", content=extra_manifest_field,
                       headers={"Content-Type": "application/zip"}).status_code == 422

    multipart = stella_archive(manifest_patch={"role_id": "sun-role"})
    uploaded = client.post("/api/v1/roles/import",
                           files={"file": ("sun-role.stella", multipart, "application/zip")})
    assert uploaded.status_code == 201, uploaded.text
    assert uploaded.json()["data"]["status"] == "inactive"

    directories = ["assets/" + "/" * index for index in range(27)]
    too_many_entries = stella_archive(manifest_patch={"role_id": "many-dirs"}, directory_entries=directories)
    assert len(too_many_entries) < 10 * 1024 * 1024
    assert client.post("/api/v1/roles/import", content=too_many_entries,
                       headers={"Content-Type": "application/zip"}).status_code == 413

    expanded_over_limit = stella_archive(
        manifest_patch={"role_id": "expanded-too-large"},
        file_patch={"world/places.yaml": b"x" * (20 * 1024 * 1024)},
    )
    assert len(expanded_over_limit) < 10 * 1024 * 1024
    assert client.post("/api/v1/roles/import", content=expanded_over_limit,
                       headers={"Content-Type": "application/zip"}).status_code == 413


@pytest.mark.parametrize("error_type", [EOFError, zlib.error])
def test_stella_corrupt_compressed_data_returns_422(client, monkeypatch, error_type):
    import app.api.v1.routes.roles as roles

    def fail_read(_archive, _item, pwd=None):
        raise error_type("corrupt compressed entry")

    monkeypatch.setattr(roles.zipfile.ZipFile, "read", fail_read)
    response = client.post("/api/v1/roles/import", content=stella_archive(),
                           headers={"Content-Type": "application/zip"})
    assert response.status_code == 422


def test_stella_deep_manifest_returns_422(client):
    nested = "[" * 2000 + "0" + "]" * 2000
    manifest = (
        '{"stella_spec_version":"1.0.0","role_id":"deep-role","name":' + nested
        + ',"version":"2.4.0","author":"Stella Core Team","description":"A role",'
        '"created_at":"2026-11-07T12:00:00Z"}'
    ).encode("utf-8")
    package = stella_archive(file_patch={"manifest.json": manifest})
    response = client.post("/api/v1/roles/import", content=package,
                           headers={"Content-Type": "application/zip"})
    assert response.status_code == 422


def test_stella_deep_yaml_returns_422(client):
    nested = "[" * 2000 + "0" + "]" * 2000
    package = stella_archive(file_patch={"world/places.yaml": ("nested: " + nested).encode("utf-8")})
    response = client.post("/api/v1/roles/import", content=package,
                           headers={"Content-Type": "application/zip"})
    assert response.status_code == 422


def test_stella_image_pixel_limit_is_enforced(client):
    import app.api.v1.routes.roles as roles
    from fastapi import HTTPException

    oversized = png_with_dimensions(7000, 7000)
    with pytest.raises(HTTPException) as error:
        roles._verify_image(oversized, "image/png")
    assert error.value.status_code == 413

    package = stella_archive(file_patch={"assets/avatar.png": oversized})
    response = client.post("/api/v1/roles/import", content=package,
                           headers={"Content-Type": "application/zip"})
    assert response.status_code == 413


def test_role_asset_upload_signature_limits_and_role_isolation(client, runtime, tmp_path):
    import app.api.v1.routes.roles as roles
    png = (roles.CORE_ROOT / "stella" / "roles" / "shiroha" / "assets" / "avatar.png").read_bytes()
    from PIL import Image
    replacement = io.BytesIO()
    Image.new("RGB", (2, 2), color="red").save(replacement, format="PNG")
    replacement_png = replacement.getvalue()
    package = stella_archive(manifest_patch={"role_id": "role-a"})
    assert client.post("/api/v1/roles/import", content=package,
                       headers={"Content-Type": "application/zip"}).status_code == 201
    assert client.post("/api/v1/roles/Role-A/assets/upload", data={"type": "avatar"},
                       files={"file": ("avatar.png", png, "image/png")}).status_code == 422
    response = client.post("/api/v1/roles/role-a/assets/upload", data={"type": "avatar"},
                           files={"file": ("avatar.png", replacement_png, "image/png")})
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    assert data["url"] == "/api/v1/roles/role-a/assets/avatar"
    assert data["updated_at"].endswith("+08:00")
    stored = tmp_path / "role_assets" / "role-a" / "avatar.png"
    assert stored.is_file() and stored.read_bytes() == replacement_png
    fetched = client.get(data["url"])
    assert fetched.status_code == 200 and fetched.headers["content-type"] == "image/png" and fetched.content == replacement_png
    etag = fetched.headers["etag"]
    assert fetched.headers.get("last-modified")
    assert client.get(data["url"], headers={"If-None-Match": etag}).status_code == 304
    role = client.get("/api/v1/roles/role-a").json()["data"]
    assert role["assets"]["avatar"]["updated_at"] == data["updated_at"]
    exported = client.get("/api/v1/roles/role-a/export")
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        with Image.open(io.BytesIO(archive.read("assets/avatar.png"))) as exported_image:
            assert exported_image.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
    deleted = client.delete("/api/v1/roles/role-a/assets/avatar")
    assert deleted.status_code == 200 and deleted.json()["data"]["restored_default"] is True
    assert deleted.json()["data"]["default_available"] is True
    assert not stored.exists()
    restored = client.get(data["url"])
    assert restored.status_code == 200 and restored.content == png
    assert restored.headers["etag"] != etag
    assert client.get("/api/v1/roles/role-b/assets/avatar").json()["error"]["code"] == "ROLE_NOT_FOUND"
    assert client.post("/api/v1/roles/role-a/assets/upload", data={"type": "avatar"},
                       files={"file": ("fake.jpg", png, "image/jpeg")}).status_code == 415
    oversized = png + (b"x" * (2 * 1024 * 1024))
    assert client.post("/api/v1/roles/role-a/assets/upload", data={"type": "avatar"},
                       files={"file": ("large.png", oversized, "image/png")}).status_code == 413
    for image_type, mime_type, image_format, extension in (
        ("avatar", "image/jpeg", "JPEG", "jpg"),
        ("illustration", "image/webp", "WEBP", "webp"),
    ):
        buffer = io.BytesIO()
        Image.new("RGB", (2, 2), color="red").save(buffer, format=image_format)
        response = client.post("/api/v1/roles/role-a/assets/upload", data={"type": image_type},
                               files={"file": (f"asset.{extension}", buffer.getvalue(), mime_type)})
        assert response.status_code == 201, response.text
        fetched = client.get(response.json()["data"]["url"])
        assert fetched.status_code == 200 and fetched.headers["content-type"] == mime_type
        assert (tmp_path / "role_assets" / "role-a" / f"{image_type}.{extension}").is_file()
    assert client.delete("/api/v1/roles/role-a/assets/illustration").json()["data"]["default_available"] is False
    assert client.get("/api/v1/roles/role-a/assets/illustration").status_code == 404
    backend_root = Path(__file__).resolve().parents[1]
    assert runtime.data_dir == tmp_path and not (backend_root / "app" / "roles" / "role-a").exists()


def test_ai_completion_uses_active_provider_without_saving(runtime):
    client = client_for(make_app(runtime))
    desktop = client.app.state.desktop
    desktop.provider("provider-1", provider(selected_model="active-model"), create=True)
    desktop.set_active_provider("provider-1")
    requests = []

    def generate(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "rules: 自然表达"}}]})

    client.app.state.role_ai_transport = httpx.MockTransport(generate)
    before = len(runtime.store.list_audit())
    response = client.post("/api/v1/roles/studio/ai-complete", json={
        "role_name": "星见", "brief_description": "天文台的学姐", "target_field": "speaking_style",
    })
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"candidate_text": "rules: 自然表达", "target_field": "speaking_style",
        "source": "llm", "saved": False, "provider_id": "provider-1", "model": "active-model"}
    assert requests[0]["model"] == "active-model"
    assert len(runtime.store.list_audit()) == before


def test_ai_completion_does_not_fall_back_to_core_startup_provider(runtime):
    service = SimpleNamespace(runtime=runtime, running=True, provider=SimpleNamespace(complete=lambda _: "stale"),
                              config=SimpleNamespace(model="startup-model"))
    client = client_for(create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY))
    response = client.post("/api/v1/roles/studio/ai-complete", json={
        "role_name": "星见", "brief_description": "天文台的学姐", "target_field": "persona_prompt",
    })
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "NO_ACTIVE_PROVIDER"


def test_backup_and_restore_api_fails_closed(client):
    created = client.post("/api/v1/config/backup/create")
    assert created.status_code == 200, created.text
    backup = created.json()["data"]
    assert backup["backup_size_bytes"] > 0
    listing = client.get("/api/v1/config/backup/list").json()["data"]["backups"]
    assert len(listing) == 1 and listing[0]["backup_id"] == backup["backup_id"]
    assert client.post(f"/api/v1/config/backup/{backup['backup_id']}/restore").status_code == 503
    assert client.delete(f"/api/v1/config/backup/{backup['backup_id']}").json()["data"]["deleted"] is True
    assert client.get("/api/v1/config/backup/list").json()["data"]["backups"] == []


def test_backup_restore_uses_maintenance_window_and_core_coordinator(client, monkeypatch):
    import app.api.v1.routes.backups as backups
    created = client.post("/api/v1/config/backup/create").json()["data"]
    async def restore_coordinator(_path):
        return {"rollback_backup_id": "stella-rollback"}
    monkeypatch.setattr(client.app.state, "restore_coordinator", restore_coordinator, raising=False)
    calls = []
    async def enter():
        calls.append("enter")
    async def leave():
        calls.append("leave")
    monkeypatch.setattr(client.app.state, "enter_database_maintenance", enter)
    monkeypatch.setattr(client.app.state, "exit_database_maintenance", leave)
    response = client.post(f"/api/v1/config/backup/{created['backup_id']}/restore")
    assert response.status_code == 200, response.text
    assert response.json()["data"]["restored"] is True
    assert calls == ["enter", "leave"]
    assert backups._verify_snapshot(__import__("pathlib").Path(created["backup_path"]))


def test_core_restore_coordinator_restores_same_runtime_database(tmp_path):
    import sqlite3

    from stella.runtime import StellaConfig, StellaRuntime
    from stella.service import StellaService, StellaServiceConfig
    from stella.proactive import PollConfig, ProactiveMessageGenerator, ProactivePoller
    from stella.media import StickerCatalog

    runtime = core_runtime_for_test(tmp_path / "core")
    class Provider:
        def complete(self, _request): return "ok"
    class Channel:
        def send_text(self, *_args): return "message"
    provider, channel = Provider(), Channel()
    poller = ProactivePoller(PollConfig(enabled=False), generator=ProactiveMessageGenerator(provider, model="test", sticker_catalog=StickerCatalog()), channel=channel)
    # The mood-expression worker legitimately plans today on its own thread after
    # the restore restarts the service; it is unrelated to the cache invalidation
    # under test, so it stays off to keep the assertion deterministic.
    service = StellaService(runtime, provider, channel, config=StellaServiceConfig(model="test", memory_extraction_enabled=False, belief_extraction_enabled=False, consolidation_enabled=False, embedding_index_enabled=False, mood_expression_enabled=False), poller=poller)
    original = MemoryRecord(memory_id="original", scope_id="scope", content="original", layer=MemoryLayer.EPISODIC)
    runtime.store.put(original)
    runtime._proactive_memory_cache[("scope", "entity")] = ("inbound", "query", 0.0, "stale")
    runtime.world._cache["2099-01-01"] = object()
    snapshot = tmp_path / "snapshot.sqlite3"
    runtime.store.backup(snapshot)
    incompatible_snapshot = tmp_path / "incompatible-snapshot.sqlite3"
    runtime.store.backup(incompatible_snapshot)
    with sqlite3.connect(incompatible_snapshot) as connection:
        connection.execute("ALTER TABLE memories ADD COLUMN incompatible_column TEXT")
    runtime.store.put(MemoryRecord(memory_id="later", scope_id="scope", content="later", layer=MemoryLayer.EPISODIC))
    async def run_restore():
        await service.start()
        with pytest.raises(ValueError, match="invalid_restore_snapshot"):
            await service.restore_database_backup(incompatible_snapshot)
        assert service.running is True
        assert runtime.store.get("later") is not None
        result = await service.restore_database_backup(snapshot)
        assert service.running is True
        assert runtime.store.get("original") is not None
        assert runtime.store.get("later") is None
        assert runtime._proactive_memory_cache == {}
        assert runtime.world._cache == {}
        assert (tmp_path / "core" / "backups" / f"{result['rollback_backup_id']}.sqlite3").is_file()
        await service.stop()
    try:
        asyncio.run(run_restore())
    finally:
        runtime.close()


def test_core_restore_coordinator_rolls_back_failed_restore(tmp_path, monkeypatch):
    from stella.runtime import StellaConfig, StellaRuntime
    from stella.service import StellaService, StellaServiceConfig
    from stella.proactive import PollConfig, ProactiveMessageGenerator, ProactivePoller
    from stella.media import StickerCatalog

    runtime = core_runtime_for_test(tmp_path / "rollback-core")
    class Provider:
        def complete(self, _request): return "ok"
    class Channel:
        def send_text(self, *_args): return "message"
    provider, channel = Provider(), Channel()
    poller = ProactivePoller(PollConfig(enabled=False), generator=ProactiveMessageGenerator(provider, model="test", sticker_catalog=StickerCatalog()), channel=channel)
    service = StellaService(runtime, provider, channel, config=StellaServiceConfig(model="test", memory_extraction_enabled=False, belief_extraction_enabled=False, consolidation_enabled=False, embedding_index_enabled=False, retention_enabled=True, promotion_enabled=True), poller=poller)
    runtime.store.put(MemoryRecord(memory_id="before", scope_id="scope", content="before", layer=MemoryLayer.EPISODIC))
    snapshot = tmp_path / "rollback-snapshot.sqlite3"
    runtime.store.backup(snapshot)
    runtime.store.put(MemoryRecord(memory_id="latest", scope_id="scope", content="latest", layer=MemoryLayer.EPISODIC))
    original_restore = runtime.store.restore
    attempts = 0
    def fail_once(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("restore interrupted")
        return original_restore(path)
    monkeypatch.setattr(runtime.store, "restore", fail_once)
    async def run_failed_restore():
        await service.start()
        try:
            with pytest.raises(RuntimeError, match="rolled_back"):
                await service.restore_database_backup(snapshot)
            status = service.status()
            assert status["running"] is True
            assert status["retention_worker_running"] is True
            assert status["promotion_worker_running"] is True
            assert runtime.store.get("before") is not None
            assert runtime.store.get("latest") is not None
        finally:
            await service.stop()
    try:
        asyncio.run(run_failed_restore())
    finally:
        runtime.close()


def test_core_restore_coordinator_rolls_back_cancellation(tmp_path, monkeypatch):
    from stella.runtime import StellaConfig, StellaRuntime
    from stella.service import StellaService, StellaServiceConfig
    from stella.proactive import PollConfig, ProactiveMessageGenerator, ProactivePoller
    from stella.media import StickerCatalog

    runtime = core_runtime_for_test(tmp_path / "cancel-core")
    class Provider:
        def complete(self, _request): return "ok"
    class Channel:
        def send_text(self, *_args): return "message"
    provider, channel = Provider(), Channel()
    poller = ProactivePoller(PollConfig(enabled=False), generator=ProactiveMessageGenerator(provider, model="test", sticker_catalog=StickerCatalog()), channel=channel)
    service = StellaService(runtime, provider, channel, config=StellaServiceConfig(model="test", memory_extraction_enabled=False, belief_extraction_enabled=False, consolidation_enabled=False, embedding_index_enabled=False, retention_enabled=True, promotion_enabled=True), poller=poller)
    runtime.store.put(MemoryRecord(memory_id="cancel-before", scope_id="scope", content="before", layer=MemoryLayer.EPISODIC))
    snapshot = tmp_path / "cancel-snapshot.sqlite3"
    runtime.store.backup(snapshot)
    runtime.store.put(MemoryRecord(memory_id="cancel-later", scope_id="scope", content="later", layer=MemoryLayer.EPISODIC))
    original_restore = runtime.store.restore
    attempts = 0
    def cancel_once(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise asyncio.CancelledError()
        return original_restore(path)
    monkeypatch.setattr(runtime.store, "restore", cancel_once)
    async def run_cancelled_restore():
        await service.start()
        try:
            with pytest.raises(asyncio.CancelledError):
                await service.restore_database_backup(snapshot)
            status = service.status()
            assert status["running"] is True
            assert status["retention_worker_running"] is True
            assert status["promotion_worker_running"] is True
            assert runtime.store.get("cancel-before") is not None
            assert runtime.store.get("cancel-later") is not None
        finally:
            await service.stop()
    try:
        asyncio.run(run_cancelled_restore())
    finally:
        runtime.close()


def test_restore_handler_cancellation_waits_for_coordinator_to_finish():
    from app.api.v1.routes.backups import _finish_restore_after_cancellation
    started = asyncio.Event()
    finish = asyncio.Event()
    completed = []
    async def coordinator(_path):
        started.set()
        await finish.wait()
        completed.append(True)
        return {"restored": True}
    async def exercise():
        caller = asyncio.create_task(_finish_restore_after_cancellation(coordinator, __import__("pathlib").Path("snapshot.sqlite3")))
        await started.wait()
        caller.cancel()
        await asyncio.sleep(0)
        assert completed == []
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert completed == [True]
    asyncio.run(exercise())


def test_relationship_routes_are_scope_isolated_and_read_only(client, runtime):
    from stella.memory.models import RelationshipEvidence, RelationshipState
    runtime.store.save_relationship(RelationshipState("shiroha", "entity-a", trust=0.6, affection=0.4, evidence_count=1), scope_id="scope-a")
    runtime.store.save_relationship_evidence(RelationshipEvidence(
        evidence_id="evidence-a", signal_id="signal-a", scope_id="scope-a", observer_role_id="shiroha",
        subject_entity_id="entity-a", valence=0.8, importance=0.5, occurred_at="2026-10-25T00:00:00Z", source_memory_ids=("memory-a",)))
    listed = client.get("/api/v1/contacts/list?scope_id=scope-a").json()["data"]
    assert listed["contacts"][0]["entity_id"] == "entity-a"
    missing_profile = client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "Catalog only"}).json()["data"]["id"]
    entries = client.get("/api/v1/contacts/list?scope_id=scope-a").json()["data"]["contacts"]
    catalog_entry = next(item for item in entries if item["entity_id"] == missing_profile)
    assert catalog_entry["profile_available"] is False and catalog_entry["tier"] is None
    assert catalog_entry["emotion_summary"] is None and catalog_entry["relationship_summary"] is None
    relation = client.get("/api/v1/contacts/entity-a/relationship?scope_id=scope-a")
    assert relation.status_code == 200 and relation.json()["data"]["dimensions"]["trust"] == 0.6
    assert client.get("/api/v1/contacts/entity-a/relationship?scope_id=scope-b").status_code == 404
    evidence = client.get("/api/v1/contacts/entity-a/relationship-evidence?scope_id=scope-a").json()["data"]
    assert evidence["count"] == 1 and evidence["evidence"][0]["source_memory_id"] == "memory-a"
    assert client.get("/api/v1/contacts/entity-a/relationship-evidence?scope_id=scope-b").status_code == 404
    assert client.get("/api/v1/contacts/entity-a/emotion?scope_id=scope-a").status_code == 404
    assert listed["contacts"][0]["emotion_summary"] is None
    assert client.get("/api/v1/contacts/entity-a/relationship").json()["error"]["code"] == "ROLE_SCOPE_UNBOUND"  # D24


def test_diagnostics_whitelist_pagination_export_and_local_checks(client, runtime):
    dangerous = {"content": "private message", "token": SECRET, "path": "D:/private/config.json", "reason": SECRET,
                 "duration_ms": 12.5, "candidate_count": 2, "route_mode": "structured_fallback", "fallback_used": True}
    runtime.store.audit("memory_search", "body-in-subject-" + SECRET, dangerous)
    runtime.store.audit("injected-" + SECRET, SECRET, {"count": SECRET, "status": SECRET})
    response = client.get("/api/v1/diagnostics/logs?source=audit&pageSize=1")
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 2
    assert response.json()["data"]["items"][0]["message"] == "redacted"
    second = client.get("/api/v1/diagnostics/logs?source=audit&page=2&pageSize=1").json()["data"]["items"][0]
    assert second["message"] == "memory_search"
    assert second["detail"] == {"duration_ms": 12.5, "candidate_count": 2, "route_mode": "structured_fallback", "fallback_used": True}
    exported = client.get("/api/v1/diagnostics/export?source=audit&format=json&limit=1&offset=1")
    assert exported.status_code == 200 and "attachment" in exported.headers["Content-Disposition"]
    assert exported.json()["data"]["items"] == [second]
    for text in (response.text, exported.text):
        assert SECRET not in text and "private message" not in text and "D:/private" not in text
    count = len(runtime.store.list_audit())
    checks = client.post("/api/v1/diagnostics/run", json={}).json()["data"]
    assert {item["key"]: item["status"] for item in checks["checks"]} == {"database": "ok", "runtime": "ok"}
    assert checks["local_only"] is True and checks["ran_at"].endswith("+08:00")
    assert len(runtime.store.list_audit()) == count
    assert client.post("/api/v1/diagnostics/run", json={"path": "D:/secret"}).status_code == 422
    assert client.get("/api/v1/diagnostics/export?format=zip").status_code == 422
    assert client.get("/api/v1/diagnostics/logs?page=0").status_code == 422


def test_runtime_logs_filter_redact_and_export_with_timezone_bounds(client, runtime):
    from datetime import datetime, timedelta
    import logging
    import app.api.v1.routes.diagnostics as diagnostics

    logger = logging.getLogger("stella_desktop_api.provider")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        logger.info("provider_models_probe_succeeded", extra={
            "provider_id": "n6-provider",
            "model": "n6-unique-model",
            "elapsed_ms": 42,
            "prompt_tokens": 7,
            "completion_tokens": 3,
            "api_key": SECRET,
            "content": SECRET,
        })
    finally:
        logger.setLevel(previous_level)

    core_logger = logging.getLogger("stella.providers")
    previous_core_level = core_logger.level
    core_logger.setLevel(logging.INFO)
    try:
        core_logger.info(
            "stella_llm_request_succeeded endpoint_host=%s model=%s elapsed_ms=%d prompt_tokens=%d completion_tokens=%d",
            "api.example.com", "n6-core-model", 18, 20, 6,
            extra={"endpoint_host": "api.example.com", "model": "n6-core-model", "elapsed_ms": 18,
                   "prompt_tokens": 20, "completion_tokens": 6},
        )
    finally:
        core_logger.setLevel(previous_core_level)

    response = client.get("/api/v1/diagnostics/logs", params=[
        ("source", "runtime"), ("level", "info"), ("level", "error"), ("q", "n6-unique-model"),
    ])
    assert response.status_code == 200
    items = response.json()["data"]["items"]
    assert len(items) == 1
    item = items[0]
    assert item["stream"] == "runtime" and item["source"] == "provider" and item["level"] == "info"
    assert item["message"] == "provider_models_probe_succeeded"
    assert item["detail"] == {
        "provider_id": "n6-provider", "model": "n6-unique-model", "elapsed_ms": 42,
        "prompt_tokens": 7, "completion_tokens": 3, "result": "success",
    }
    assert SECRET not in response.text
    assert client.get("/api/v1/diagnostics/logs", params={
        "source": "audit", "q": "n6-unique-model",
    }).json()["data"]["total"] == 0
    core_item = client.get("/api/v1/diagnostics/logs", params={
        "source": "runtime", "q": "n6-core-model",
    }).json()["data"]["items"][0]
    assert core_item["source"] == "provider"
    assert core_item["detail"] == {
        "endpoint_host": "api.example.com", "model": "n6-core-model", "elapsed_ms": 18,
        "prompt_tokens": 20, "completion_tokens": 6, "provider": "api.example.com", "result": "success",
    }
    runtime_logs = client.app.state.runtime_log_buffer.snapshot()
    info_logs = [entry for entry in runtime_logs if entry["level"] == "info"]
    info_page = client.get("/api/v1/diagnostics/logs", params={
        "source": "runtime", "level": "info", "pageSize": 100,
    }).json()["data"]
    assert info_page["total"] == len(info_logs)
    assert len(info_page["items"]) == min(100, len(info_logs))

    runtime.store.audit("memory_search", "n6-audit-subject", {"duration_ms": 5})
    mixed_page = client.get("/api/v1/diagnostics/logs", params={
        "level": "info", "q": "info", "pageSize": 100,
    }).json()["data"]
    assert {entry["stream"] for entry in mixed_page["items"]} == {"runtime"}
    mixed_ids = [entry["id"] for entry in mixed_page["items"]]
    assert mixed_ids == sorted(mixed_ids, reverse=True)
    page_one = client.get("/api/v1/diagnostics/logs", params={
        "level": "info", "q": "info", "page": 1, "pageSize": 1,
    }).json()["data"]["items"][0]
    page_two = client.get("/api/v1/diagnostics/logs", params={
        "level": "info", "q": "info", "page": 2, "pageSize": 1,
    }).json()["data"]["items"][0]
    assert page_one["id"] > page_two["id"]

    exported = client.get("/api/v1/diagnostics/export", params={
        "source": "runtime", "from": item["occurred_at"], "to": core_item["occurred_at"],
    })
    assert exported.status_code == 200
    exported_items = exported.json()["data"]["items"]
    assert item in exported_items and core_item in exported_items
    assert SECRET not in exported.text
    assert client.get("/api/v1/diagnostics/export", params={
        "source": "runtime", "from": "2026-11-08T12:00:00", "to": item["occurred_at"],
    }).status_code == 422
    assert client.get("/api/v1/diagnostics/export", params={
        "from": (datetime.fromisoformat(item["occurred_at"]) + timedelta(seconds=1)).isoformat(),
        "to": item["occurred_at"],
    }).status_code == 422

    request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
    cursor = item["id"] - 1
    event = asyncio.run(read_sse_events(
        diagnostics._log_stream(request, runtime, cursor, client.app.state.runtime_log_buffer,
                                source="runtime", q="n6-unique-model"),
        1,
    ))[0]
    event_data = json.loads(event.splitlines()[2].split(": ", 1)[1])
    assert event_data == item
    event_cursor = diagnostics.parse_event_cursor(event.splitlines()[0].split(": ", 1)[1])
    assert event_cursor == item["id"]


def test_runtime_log_request_id_is_searchable_and_bound_to_api_request(client, monkeypatch):
    request_id = "12345678-1234-4234-8234-123456789abc"

    def fail_active_provider_test():
        raise RuntimeError("private diagnostic detail")

    monkeypatch.setattr(client.app.state.desktop, "active_provider_test", fail_active_provider_test)
    response = client.get("/api/v1/status/health", headers={"X-Request-ID": request_id})
    assert response.status_code == 200
    logs = client.get("/api/v1/diagnostics/logs", params={
        "source": "runtime", "q": request_id,
    }).json()["data"]
    assert len(logs["items"]) == 1
    assert logs["items"][0]["message"] == "provider_health_read_failed"
    assert logs["items"][0]["request_id"] == request_id
    assert "private diagnostic detail" not in response.text + json.dumps(logs)


def test_sse_logs_are_redacted_ordered_resumable_and_authenticated(client, runtime, monkeypatch):
    import app.api.v1.routes.diagnostics as diagnostics

    for index in range(25):
        runtime.store.audit("memory_search", "private-subject-" + SECRET,
                            {"duration_ms": index, "token": SECRET, "route_mode": "structured_fallback"})
    listed = client.get("/api/v1/diagnostics/logs?source=audit&pageSize=100").json()["data"]["items"]
    expected_first = listed[19]["id"]

    async def consume(cursor, count):
        request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        return await read_sse_events(diagnostics._log_stream(request, runtime, cursor, source="audit"), count)

    initial_events = asyncio.run(consume(None, diagnostics.STREAM_INITIAL_SIZE))
    first_cursor = initial_events[0].splitlines()[0].split(": ", 1)[1]
    first_data = json.loads(initial_events[0].splitlines()[2].split(": ", 1)[1])
    assert diagnostics.parse_event_cursor(first_cursor) == expected_first
    assert first_data["stream"] == "audit" and first_data["id"] == expected_first
    assert first_data["detail"] == {"duration_ms": 5, "route_mode": "structured_fallback"}
    assert SECRET not in json.dumps(first_data)

    resumed = asyncio.run(consume(first_cursor, 1))
    resumed_data = json.loads(resumed[0].splitlines()[2].split(": ", 1)[1])
    assert resumed_data["id"] == expected_first + 1

    # Exercise HTTP auth, cursor parsing and headers with a naturally finite consumer.
    original_stream = diagnostics._log_stream

    async def bounded_route_stream(request, stream_runtime, cursor, *args, **kwargs):
        stream = original_stream(request, stream_runtime, cursor, *args, **kwargs)
        try:
            yield await asyncio.wait_for(stream.__anext__(), timeout=0.5)
        finally:
            await stream.aclose()

    monkeypatch.setattr(diagnostics, "_log_stream", bounded_route_stream)
    for kwargs in ({"headers": {"Last-Event-ID": first_cursor}}, {"params": {"after_id": expected_first}}):
        response = client.get("/api/v1/diagnostics/logs/stream?source=audit", **kwargs)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        event = next(line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: "))
        assert json.loads(event)["id"] == expected_first + 1

    unauthorized = _TestClient(client.app, base_url="http://127.0.0.1")
    assert unauthorized.get("/api/v1/diagnostics/logs/stream").status_code == 401


def test_sse_filters_unmatched_candidates_and_preserves_each_stream_id_order(runtime):
    import logging
    import app.api.v1.routes.diagnostics as diagnostics
    from app.runtime_logs import RuntimeLogBuffer

    logs = RuntimeLogBuffer(capacity=10)
    first = logging.LogRecord("stella.memory", logging.INFO, "ignored.py", 1,
                              "memory_search_failed", (), None)
    first.created = 1_800_000_000
    logs.append_record(first)
    match = logging.LogRecord("stella.memory", logging.INFO, "ignored.py", 1,
                              "memory_search_failed", (), None)
    match.created = 1_700_000_000
    logs.append_record(match)
    third = logging.LogRecord("stella.memory", logging.INFO, "ignored.py", 1,
                              "memory_search_failed", (), None)
    third.created = 1_600_000_000
    logs.append_record(third)
    buffer = list(reversed(diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"]))

    async def request_for_test():
        return SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))

    async def consume_initial():
        stream = diagnostics._log_stream(await request_for_test(), runtime, None, logs, source="runtime")
        return await read_sse_events(stream, 3)

    initial = asyncio.run(consume_initial())
    initial_data = [json.loads(event.splitlines()[2].removeprefix("data: ")) for event in initial]
    assert [item["id"] for item in initial_data] == [item["id"] for item in buffer]
    initial_cursors = [diagnostics.parse_event_cursor(event.splitlines()[0].removeprefix("id: "))
                       for event in initial]
    assert initial_cursors == sorted(initial_cursors)

    filtered_logs = RuntimeLogBuffer(capacity=10)
    for level, model in (
        (logging.INFO, "unrelated-model"),
        (logging.ERROR, "target-model"),
        (logging.INFO, "target-model"),
        (logging.INFO, "later-unrelated-model"),
    ):
        record = logging.LogRecord("stella.memory", level, "ignored.py", 1,
                                   "memory_search_failed", (), None)
        record.model = model
        filtered_logs.append_record(record)

    async def consume_filtered():
        request = await request_for_test()
        stream = diagnostics._log_stream(
            request, runtime, max(initial_cursors), filtered_logs,
            source="runtime", levels=["info"], q="target-model",
        )
        return await read_sse_events(stream, 1)

    filtered = asyncio.run(consume_filtered())
    filtered_item = json.loads(filtered[0].splitlines()[2].removeprefix("data: "))
    assert filtered_item["message"] == "memory_search_failed"
    assert filtered_item["detail"]["model"] == "target-model" and filtered_item["level"] == "info"


def test_sse_runtime_numeric_cursor_round_trips_through_http_route(client, monkeypatch):
    import logging
    import app.api.v1.routes.diagnostics as diagnostics

    runtime_logs = client.app.state.runtime_log_buffer
    previous = client.get("/api/v1/diagnostics/logs").json()["data"]["items"]
    previous_id = max((item["id"] for item in previous), default=0)
    import app.runtime_logs as runtime_logs_module
    runtime_logs_module.RuntimeLogHandler(client.app.state.runtime_log_buffer).emit(logging.LogRecord(
        "stella.memory", logging.INFO, "ignored.py", 1, "memory_search_failed", (), None,
    ))
    appended = client.get("/api/v1/diagnostics/logs?source=runtime").json()["data"]["items"][0]
    assert appended["id"] > previous_id

    original_stream = diagnostics._log_stream

    async def bounded_route_stream(request, runtime, cursor, buffer, **kwargs):
        stream = original_stream(request, runtime, cursor, buffer, **kwargs)
        try:
            yield await asyncio.wait_for(stream.__anext__(), timeout=0.5)
        finally:
            await stream.aclose()

    monkeypatch.setattr(diagnostics, "_log_stream", bounded_route_stream)
    response = client.get(
        "/api/v1/diagnostics/logs/stream?source=runtime",
        headers={"Last-Event-ID": str(previous_id)},
    )
    assert response.status_code == 200
    data = next(line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: "))
    assert json.loads(data)["id"] == appended["id"]
    cursor = next(line.removeprefix("id: ") for line in response.text.splitlines() if line.startswith("id: "))
    assert diagnostics.parse_event_cursor(cursor) == appended["id"]


def test_sse_heartbeat_and_cancel_stop_polling(client, runtime, monkeypatch):
    import app.api.v1.routes.diagnostics as diagnostics
    monkeypatch.setattr(diagnostics, "STREAM_HEARTBEAT_SECONDS", 0.0)
    monkeypatch.setattr(diagnostics, "STREAM_POLL_SECONDS", 0.01)

    async def read_heartbeat():
        request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        stream = diagnostics._log_stream(request, runtime, None, source="audit")
        try:
            return await asyncio.wait_for(stream.__anext__(), timeout=0.5)
        finally:
            await stream.aclose()

    assert asyncio.run(read_heartbeat()) == ": heartbeat\n\n"

    runtime.store.audit("memory_search", "private", {"duration_ms": 1})
    original = diagnostics._stream_batch
    reads = []
    def count_reads(*args, **kwargs):
        reads.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(diagnostics, "_stream_batch", count_reads)

    async def close_after_first_event():
        request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
        stream = diagnostics._log_stream(request, runtime, None, source="audit")
        assert (await asyncio.wait_for(stream.__anext__(), timeout=0.5)).startswith("id: ")
        await stream.aclose()
        await asyncio.sleep(0)
    asyncio.run(close_after_first_event())
    assert reads == []


def test_sse_heartbeat_uses_fifteen_second_threshold(runtime, monkeypatch):
    import app.api.v1.routes.diagnostics as diagnostics

    moments = iter((100.0, 114.999, 115.0))
    observed = []

    def monotonic():
        value = next(moments)
        observed.append(value)
        return value

    async def immediate_sleep(_seconds):
        return None

    async def connected():
        return False

    monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(diagnostics, "asyncio", SimpleNamespace(sleep=immediate_sleep))
    monkeypatch.setattr(diagnostics, "_stream_batch", lambda *_args: [])

    async def first_heartbeat():
        stream = diagnostics._log_stream(SimpleNamespace(is_disconnected=connected), runtime, 0, source="audit")
        try:
            return await stream.__anext__()
        finally:
            await stream.aclose()

    assert asyncio.run(first_heartbeat()) == ": heartbeat\n\n"
    assert observed == [100.0, 114.999, 115.0]


def test_sse_empty_poll_does_not_rescan_audit(runtime, monkeypatch):
    import app.api.v1.routes.diagnostics as diagnostics

    logs = diagnostics.RuntimeLogBuffer()
    diagnostics.diagnostic_logs(runtime, logs, 1, 0)
    queries = []
    connection = runtime.store._ensure_open()
    connection.set_trace_callback(queries.append)

    async def stop_after_poll(seconds):
        raise asyncio.CancelledError()

    async def connected():
        return False

    monkeypatch.setattr(diagnostics.asyncio, "sleep", stop_after_poll)

    async def poll_once():
        stream = diagnostics._log_stream(
            SimpleNamespace(is_disconnected=connected),
            runtime, 17, logs, source="audit",
        )
        with pytest.raises(asyncio.CancelledError):
            await stream.__anext__()
        await stream.aclose()

    try:
        asyncio.run(poll_once())
    finally:
        connection.set_trace_callback(None)
    audit_reads = [query for query in queries if "FROM audit_log" in query]
    assert audit_reads == []


def test_sse_runtime_overrun_emits_gap_before_retained_logs(runtime, monkeypatch):
    import logging
    import app.api.v1.routes.diagnostics as diagnostics
    from app.runtime_logs import RuntimeLogBuffer

    logs = RuntimeLogBuffer(capacity=2)
    for _ in range(3):
        logs.append_record(logging.LogRecord(
            "stella.memory", logging.INFO, "ignored.py", 1,
            "memory_search_failed", (), None,
        ))
    first_retained = diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"][-1]
    request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
    stream = diagnostics._log_stream(
        request, runtime, 0, logs,
        source="runtime",
    )

    async def consume():
        return await read_sse_events(stream, 3)

    events = asyncio.run(consume())
    assert [event.splitlines()[1] for event in events] == ["event: gap", "event: log", "event: log"]
    gap_cursor = diagnostics.parse_event_cursor(events[0].splitlines()[0].removeprefix("id: "))
    gap_data = json.loads(events[0].splitlines()[2].removeprefix("data: "))
    assert gap_data == {"stream": "runtime", "reason": "buffer_overrun", "from_id": 1, "through_id": first_retained["id"] - 1}
    assert gap_cursor == first_retained["id"] - 1
    assert json.loads(events[1].splitlines()[2].removeprefix("data: "))["id"] == first_retained["id"]


def test_sse_zero_numeric_cursor_reports_loss_and_rejects_composite_cursor(runtime):
    import logging
    import app.api.v1.routes.diagnostics as diagnostics
    from app.runtime_logs import RuntimeLogBuffer

    logs = RuntimeLogBuffer(capacity=2)
    for _ in range(3):
        logs.append_record(logging.LogRecord(
            "stella.memory", logging.INFO, "ignored.py", 1,
            "memory_search_failed", (), None,
        ))
    retained = list(reversed(diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"]))
    request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
    assert diagnostics.parse_event_cursor("0") == 0
    events = asyncio.run(read_sse_events(
        diagnostics._log_stream(request, runtime, 0, logs, source="runtime"), 3,
    ))
    assert events[0].splitlines()[1] == "event: gap"
    assert [json.loads(event.splitlines()[2].removeprefix("data: "))["id"] for event in events[1:]] == [
        item["id"] for item in retained
    ]
    with pytest.raises(ValueError, match="invalid_cursor"):
        diagnostics.parse_event_cursor("audit=0;runtime=0")


def test_sse_cursor_above_sqlite_integer_range_is_rejected(client):
    too_large = str(1 << 63)
    query = client.get("/api/v1/diagnostics/logs/stream", params={"after_id": too_large})
    assert query.status_code == 422
    header = client.get("/api/v1/diagnostics/logs/stream", headers={"Last-Event-ID": too_large})
    assert header.status_code == 422


def test_diagnostics_filtered_scan_accepts_maximum_sqlite_audit_id(runtime):
    import app.api.v1.routes.diagnostics as diagnostics

    maximum = diagnostics.MAX_SQLITE_INTEGER
    with runtime.store.transaction() as tx:
        tx.execute(
            "INSERT INTO audit_log(audit_id,occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?,?)",
            (maximum, "2026-11-08T12:00:00Z", "memory_search", "private", json.dumps({"count": 1})),
        )

    result = diagnostics.diagnostic_logs(
        runtime, client_logs := diagnostics.RuntimeLogBuffer(), 10, 0,
        source="audit", q="memory_search",
    )
    assert result["total"] == 1 and 1 <= result["items"][0]["id"] <= diagnostics.MAX_PUBLIC_ID
    initial, _cursors = diagnostics._initial_stream_items(
        runtime, client_logs, "audit", 20, q="memory_search",
    )
    assert initial == list(reversed(result["items"]))


def test_sse_live_poll_waits_between_bounded_batches(runtime, monkeypatch):
    import app.api.v1.routes.diagnostics as diagnostics
    for index in range(55):
        runtime.store.audit("memory_search", f"subject-{index}", {"duration_ms": index})
    sleeps = []

    async def stop_after_poll_delay(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError()

    async def connected():
        return False

    monkeypatch.setattr(diagnostics.asyncio, "sleep", stop_after_poll_delay)

    async def consume_first_batch():
        stream = diagnostics._log_stream(SimpleNamespace(is_disconnected=connected), runtime, 0, diagnostics.RuntimeLogBuffer(), source="audit")
        events = [await stream.__anext__() for _ in range(diagnostics.STREAM_BATCH_SIZE)]
        with pytest.raises(asyncio.CancelledError):
            await stream.__anext__()
        await stream.aclose()
        return events

    events = asyncio.run(consume_first_batch())
    assert len(events) == diagnostics.STREAM_BATCH_SIZE
    assert sleeps == [diagnostics.STREAM_POLL_SECONDS]


def test_health_stats_use_real_data_and_registry_role_count(client, runtime):
    memory(client)
    client.post("/api/v1/contacts?scope_id=scope-a", json={"name": "Contact"})
    client.post("/api/v1/roles", json={"name": "Role"})
    health = client.get("/api/v1/status/health").json()["data"]
    assert set(health) == {"api", "database", "llm"}
    assert "cache" not in health and "network" not in health
    for item in health.values():
        assert set(item) == {"status", "message", "checked_at"}
        assert isinstance(item["message"], str) and item["message"]
    assert health["api"]["status"] == "ok"
    assert health["api"]["checked_at"].endswith("+08:00")
    assert health["database"]["status"] == "ok"
    assert health["database"]["checked_at"].endswith("+08:00")
    assert health["llm"]["status"] == "unknown"
    assert health["llm"]["checked_at"] is None
    data = client.get("/api/v1/status/stats").json()["data"]
    assert (data["memories"], data["contacts"], data["roles"]) == (1, 1, 2)
    assert "calls" not in data and data["uptime"] >= 0
    assert client.get("/api/v1/status/system-info").json()["data"]["roleId"] == "shiroha"
    runtime.store.close()
    health = client.get("/api/v1/status/health").json()["data"]
    assert health["database"]["status"] == "error"
    assert health["database"]["checked_at"].endswith("+08:00")
    assert health["llm"]["status"] == "unknown"
    assert health["llm"]["checked_at"] is None


def test_health_returns_standard_unavailable_error_without_runtime():
    response = client_for(make_app()).get("/api/v1/status/health")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_health_llm_uses_only_the_active_providers_latest_matching_test(client):
    requests = []
    desktop = client.app.state.desktop

    initial = client.get("/api/v1/status/health").json()["data"]["llm"]
    assert initial["status"] == "unknown"
    assert initial["checked_at"] is None
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="model-a")).status_code == 201

    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(200, json={"data": [{"id": "model-a"}]})
    )
    tested = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert tested.status_code == 200
    assert len(requests) == 1
    desktop.set_active_provider("provider-1")

    health = client.get("/api/v1/status/health").json()["data"]["llm"]
    assert health["status"] == "ok"
    assert health["checked_at"]
    client.get("/api/v1/status/health")
    assert len(requests) == 1

    client.app.state.provider_test_transport = httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(401, text=SECRET)
    )
    failed = client.post("/api/v1/settings/providers/provider-1/test", json={})
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "UPSTREAM_UNAUTHORIZED"
    assert SECRET not in failed.text
    health = client.get("/api/v1/status/health").json()["data"]["llm"]
    assert health["status"] == "error"
    assert "UPSTREAM_UNAUTHORIZED" in health["message"]
    assert len(requests) == 2

    desktop.provider("provider-1", {"endpoint": "https://changed.invalid/v1"})
    health = client.get("/api/v1/status/health").json()["data"]["llm"]
    assert health["status"] == "unknown"
    assert health["checked_at"] is None


def test_internal_exception_logs_only_error_type(client, caplog):
    @client.app.get("/api/v1/raise-secret")
    def raise_secret():
        raise RuntimeError(SECRET)
    quiet = _TestClient(client.app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}, raise_server_exceptions=False)
    response = quiet.get("/api/v1/raise-secret")
    assert response.status_code == 500
    assert SECRET not in response.text and SECRET not in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI is platform-specific")
def test_windows_default_secret_protection_roundtrip():
    cipher = SecretCipher()
    encrypted = cipher.encrypt(SECRET)
    assert encrypted.startswith("dpapi:") and SECRET not in encrypted
    assert SecretCipher().decrypt(encrypted) == SECRET


def test_catalogs_survive_closed_and_reopened_core_store(client, runtime):
    assert client.post("/api/v1/contacts?scope_id=scope-a", json={"id": "saved-contact", "name": "Persisted"}).status_code == 201
    assert client.post("/api/v1/roles", json={"id": "saved-role", "name": "Persisted"}).status_code == 201
    path = runtime.store.path
    runtime.store.close()
    reopened = Runtime(path)
    try:
        other = client_for(make_app(reopened))
        assert other.get("/api/v1/contacts/saved-contact?scope_id=scope-a").json()["data"]["name"] == "Persisted"
        assert other.get("/api/v1/roles/saved-role").json()["data"]["name"] == "Persisted"
    finally:
        reopened.store.close()


def test_memory_details_cannot_bypass_active_role_filter(client, runtime):
    item = memory(client)
    original = runtime.store.get(item["id"])
    runtime.store.register_role_scope(role_id="another-role", scope_id="scope-a")
    with runtime.store.transaction() as tx:
        tx.execute("UPDATE memories SET role_id='another-role' WHERE memory_id=?", (original.memory_id,))
    assert client.get(f"/api/v1/memory/{item['id']}?scope_id=scope-a").status_code == 403
    assert client.put(f"/api/v1/memory/{item['id']}?scope_id=scope-a", json={"title": "cannot write"}).status_code == 403
    assert client.delete(f"/api/v1/memory/{item['id']}?scope_id=scope-a").status_code == 403
    assert client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["total"] == 0


@pytest.mark.parametrize("hidden_field", ["expires_at", "invalid_at"])
def test_memory_crud_hides_expired_and_invalidated_records(client, runtime, hidden_field):
    item = memory(client)
    original = runtime.store.get(item["id"])
    hidden = replace(original, **{hidden_field: "2000-01-01T00:00:00Z"})
    runtime.store.put(hidden)
    path = f"/api/v1/memory/{item['id']}?scope_id=scope-a"
    assert client.get(path).status_code == 404
    assert client.put(path, json={"title": "cannot edit hidden record"}).status_code == 404
    assert client.delete(path).status_code == 404
    assert runtime.store.get(item["id"]) == hidden
    assert client.get("/api/v1/memory?scope_id=scope-a").json()["data"]["total"] == 0


@pytest.mark.parametrize("operation", ["update", "delete"])
@pytest.mark.parametrize("core_change", ["metadata", "tombstone"])
def test_memory_mutations_serialize_with_core_writers(client, runtime, monkeypatch, operation, core_change):
    item = memory(client)
    memory_id = item["id"]
    original_get = runtime.store.get
    api_read = threading.Event()
    release_api = threading.Event()
    core_attempted = threading.Event()
    core_acquired = threading.Event()

    def pause_after_api_read(item_id):
        if threading.current_thread().name.startswith("desktop-api"):
            record = original_get(item_id)
            if not api_read.is_set():
                api_read.set()
                assert release_api.wait(5), "Test did not release API read"
            return record
        return original_get(item_id)

    monkeypatch.setattr(runtime.store, "get", pause_after_api_read)

    def core_write():
        core_attempted.set()
        with runtime.store.transaction():
            core_acquired.set()
            if core_change == "metadata":
                current = runtime.store.get(memory_id)
                runtime.store.put(replace(current, access_count=17,
                                          metadata={**current.metadata, "core_update": "preserved"}))
            else:
                runtime.store.tombstone(memory_id, reason="concurrent_core_delete", actor="core_worker")

    def api_write():
        if operation == "update":
            return update_frontend_memory(client.app.state.desktop, memory_id, "scope-a", MemoryPatch(title="API edit"), "shiroha")
        return delete_frontend_memory(client.app.state.desktop, memory_id, "scope-a", "shiroha")

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-api") as api_pool, \
            ThreadPoolExecutor(max_workers=1, thread_name_prefix="core-worker") as core_pool:
        api_future = api_pool.submit(api_write)
        try:
            assert api_read.wait(5), "API did not reach its scoped read"
            core_future = core_pool.submit(core_write)
            assert core_attempted.wait(5), "Core did not attempt to acquire its store lock"
            # API 暂停在已读未写处；Core 必须等完整 API 临界区结束。
            assert not core_acquired.wait(0.1), "Core interleaved with API read/modify/write"
        finally:
            release_api.set()
        api_future.result(timeout=5)
        core_future.result(timeout=5)

    current = original_get(memory_id)
    assert core_acquired.is_set()
    if core_change == "metadata":
        assert current.access_count == 17
        assert current.metadata["core_update"] == "preserved"
    if operation == "update":
        assert current.metadata["title"] == "API edit"
    if operation == "delete" or core_change == "tombstone":
        assert current.lifecycle is Lifecycle.TOMBSTONED
