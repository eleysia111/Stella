"""F13 G1–G7：全部使用临时 SQLite、角色包和 fake provider。"""
from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient as _TestClient

from app.main import create_app
from app.role_registry import RoleRegistryStore
from app.api.v1.routes import backups, roles, status, system
from stella.memory.store import MemoryStore


KEY = "f13-test-" + "x" * 40
CIPHER_KEY = base64.urlsafe_b64encode(b"F" * 32)
SECRET = "fake-key-never-public"
STAMP = "2026-11-11T12:00:00+08:00"


@pytest.fixture
def environment(tmp_path, monkeypatch, empty_memory_database):
    def reject_network(*_args, **_kwargs):
        pytest.fail("real network access is forbidden in F13 tests")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reject_network)
    root = tmp_path / "bundled"
    root.mkdir()
    monkeypatch.setattr(roles, "ROLE_ROOT", root)
    database = empty_memory_database(tmp_path / "core.sqlite3", "test-role")
    runtime = SimpleNamespace(data_dir=tmp_path, config=SimpleNamespace(role_id="test-role"),
                              store=MemoryStore(database, default_role_id="test-role").open())
    service = SimpleNamespace(runtime=runtime, running=True, role_package=SimpleNamespace(role_id="test-role"))
    service.set_active_text_provider = lambda **_kwargs: None
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    app.state.provider_test_transport = httpx.MockTransport(lambda _request: pytest.fail("unexpected provider access"))
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as client:
        yield app, runtime, service, client
    runtime.store.close()


def add_provider(store, provider_id="provider-1", **patch):
    store.provider(provider_id, {"id": provider_id, "name": "测试", "type": "openai",
                                 "endpoint": "https://fake.invalid/v1", "apiKey": SECRET,
                                 "selected_model": "fake-model", "enabled": True, **patch}, create=True)


def record(store, provider_id="provider-1", **patch):
    fingerprint = store.provider_test_fingerprint(store.provider(provider_id))
    assert store.record_provider_test(provider_id, fingerprint, {
        "tested": "generation", "reachable": True, "generation_ok": True,
        "latency_ms": 5, "checked_at": STAMP, **patch,
    })
    return fingerprint


@pytest.mark.parametrize("operation", ["models", "test-models", "test-generation"])
@pytest.mark.parametrize("failed", [False, True])
def test_last_test_all_read_surfaces_and_health(environment, operation, failed):
    app, _runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    add_provider(store, "provider-2")
    store.set_active_provider("provider-1")
    assert client.get("/api/v1/settings/providers/provider-1").json()["data"]["last_test"] is None
    seen = []
    def respond(request):
        seen.append(request)
        return httpx.Response(401, text=SECRET) if failed else httpx.Response(200, json={
            "data": [{"id": "fake-model"}], "choices": [{"message": {"content": "{\"ok\":true,\"note\":\"private reply\"}"}}],
        })
    app.state.provider_test_transport = httpx.MockTransport(respond)
    url = "/api/v1/settings/providers/provider-1/"
    response = (client.get(url + "models") if operation == "models" else
                client.post(url + "test", json={"mode": operation.removeprefix("test-")}))
    assert response.status_code == (502 if failed else 200)
    listing = client.get("/api/v1/settings/providers").json()["data"]
    settings = client.get("/api/v1/settings").json()["data"]
    detail = client.get(url[:-1]).json()["data"]
    health = client.get("/api/v1/status/health").json()["data"]["llm"]
    result = listing[0]["last_test"]
    assert result == settings["providers"][0]["last_test"] == detail["last_test"]
    assert result["mode"] == ("generation" if operation == "test-generation" else "models")
    assert result["ok"] is not failed
    assert result["latency_ms"] >= 0 and result["tested_at"].endswith("+08:00")
    assert set(result) == {"mode", "ok", "latency_ms", "tested_at"} | ({"error_code"} if failed else set())
    if failed:
        assert result["error_code"] == "UPSTREAM_UNAUTHORIZED"
    assert health["status"] == ("error" if failed else "ok")
    assert health["checked_at"] == result["tested_at"]
    assert listing[1]["last_test"] is None
    assert detail["apiKeyConfigured"] is True and detail["apiKey"] == ""
    public = json.dumps([listing, settings, detail, health, response.json()])
    assert all(secret not in public for secret in (SECRET, "private reply", "config_fingerprint", "fernet:"))
    assert len(seen) == 1
    assert "last_test" not in store.settings()["providers"][0]
    assert "last_test" not in store.provider("provider-1")


@pytest.mark.parametrize("patch", [{"endpoint": "https://next.invalid/v1"}, {"apiKey": "new-secret"},
                                   {"selected_model": "next-model"}, {"enabled": False}, {"type": "custom"}])
def test_test_invalidation_and_late_results(environment, patch):
    app, _runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    fingerprint = record(store)
    store.provider("provider-1", patch)
    assert not store.record_provider_test("provider-1", fingerprint, {"tested": "models", "reachable": True})
    assert client.get("/api/v1/settings/providers").json()["data"][0]["last_test"] is None
    record(store)
    store.provider("provider-1", delete=True)
    assert not store.record_provider_test("provider-1", fingerprint, {"reachable": True})
    assert client.get("/api/v1/settings/providers").json()["data"] == []


def test_probe_race_and_public_projection_never_rebinds_core(environment):
    app, _runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    def respond(_request):
        # 模拟另一个请求在探测途中改配置；放到独立线程，不在事件循环上同步访问 store（conftest 锁守卫）
        editor = threading.Thread(target=store.provider, args=("provider-1", {"selected_model": "changed-during-probe"}))
        editor.start()
        editor.join()
        return httpx.Response(200, json={"data": []})
    app.state.provider_test_transport = httpx.MockTransport(respond)
    assert client.get("/api/v1/settings/providers/provider-1/models").status_code == 200
    assert store.public_settings()["providers"][0]["last_test"] is None
    store.set_active_provider("provider-1")
    record(store, generation_ok=False)
    assert store.public_settings()["providers"][0]["last_test"]["ok"] is False
    assert status.llm_health(store)["status"] == "error"
    record(store, reachable=False, code="UPSTREAM_" + SECRET)
    assert "error_code" not in store.public_settings()["providers"][0]["last_test"]
    assert SECRET not in json.dumps(status.llm_health(store))
    callback_calls = []
    store.update_settings({"advanced": {"logLevel": "info"}}, on_active_provider_change=callback_calls.append)
    assert callback_calls == []


def test_onboarding_latches_globally_across_regression_and_reconstruction(environment):
    app, runtime, service, client = environment
    store = app.state.desktop
    url = "/api/v1/system/state"
    assert client.get(url).json()["data"]["onboarding"]["complete"] is False
    add_provider(store)
    store.set_active_provider("provider-1")
    record(store)
    app.state.active_provider_applied = True
    assert client.get(url).json()["data"]["onboarding"]["complete"] is True
    record(store, reachable=False, generation_ok=False, code="UPSTREAM_TIMEOUT")
    service.running = False
    runtime.config.role_id = "other-role"
    store.update_settings({"advanced": {"logLevel": "warn"}})
    state = client.get(url).json()["data"]["onboarding"]
    assert state == {"backend_ok": True, "provider_ready": False, "role_ready": False,
                     "companion_active": False, "complete": True}
    database_path = runtime.store.path
    runtime.store.close()
    runtime.store = MemoryStore(database_path, default_role_id="other-role").open()
    rebuilt = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with _TestClient(rebuilt, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as other:
        assert other.get(url).json()["data"]["onboarding"]["complete"] is True
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(store.onboarding_complete, [True, False] * 8))
    with runtime.store.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM desktop_documents WHERE kind='onboarding'").fetchone()[0] == 1


def test_onboarding_does_not_latch_individually_passing_checks(environment):
    app, _runtime, service, client = environment
    store = app.state.desktop
    service.running = False
    add_provider(store)
    store.set_active_provider("provider-1")
    record(store)
    app.state.active_provider_applied = True
    assert client.get("/api/v1/system/state").json()["data"]["onboarding"]["complete"] is False
    service.running = True
    record(store, reachable=False, generation_ok=False, code="UPSTREAM_TIMEOUT")
    assert client.get("/api/v1/system/state").json()["data"]["onboarding"]["complete"] is False


def test_first_onboarding_completion_is_concurrently_idempotent(environment):
    app, runtime, _service, _client = environment
    store = app.state.desktop
    assert store.onboarding_complete(False) is False
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(store.onboarding_complete, [True] * 16))
    assert store.onboarding_complete(False) is True
    with runtime.store.transaction() as tx:
        assert tx.execute("SELECT count(*) FROM desktop_documents WHERE kind='onboarding'").fetchone()[0] == 1


@pytest.mark.parametrize("saved,expected", [("2026-11-11T04:00:00Z", STAMP),
                                          ("2026-11-10T20:00:00-08:00", STAMP),
                                          ("2026-11-11T04:00:00", None), (SECRET, None),
                                          ("0001-01-01T00:00:00+14:00", None)])
def test_provider_historical_timestamps_are_normalized_or_rejected(environment, saved, expected):
    app, _runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    store.set_active_provider("provider-1")
    record(store, checked_at=saved)
    last = client.get("/api/v1/settings/providers/provider-1").json()["data"]["last_test"]
    health = client.get("/api/v1/status/health").json()["data"]["llm"]
    if expected is None:
        assert last is None and health["status"] == "unknown" and health["checked_at"] is None
    else:
        assert last["tested_at"] == health["checked_at"] == expected


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("receipt,running,expected", [
    ("service_reload_failed", True, True), ("service_reload_failed", False, False),
    ("service_reload_and_recovery_failed", True, False), ("ordinary-secret-error", True, False),
    ("service_reload_failed extra", True, False), ("cancel", True, False),
])
def test_restart_failure_receipts_and_recovery(environment, recover, receipt, running, expected):
    app, _runtime, service, _client = environment
    app.state.desktop.mark_pending_restart("persona", "test-role", "人设待应用")
    async def reload():
        service.running = running
        if receipt == "cancel":
            raise asyncio.CancelledError()
        raise RuntimeError(receipt)
    service.reload = reload
    manager = app.state.restart_jobs
    job_id = manager.create_external(kind="restart")["job_id"]
    coroutine = manager.recover_interrupted() if recover else manager._run(job_id)
    if receipt == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(coroutine)
    else:
        asyncio.run(coroutine)
    job = manager.snapshot(job_id)
    assert job["status"] == "failed" and job["error"]["code"] == "RESTART_FAILED"
    assert job["rolled_back"] is (expected and not recover)
    assert receipt not in json.dumps(job, ensure_ascii=False)
    assert app.state.desktop.pending_restarts()[0]["kind"] == "persona"
    assert manager.current_task() is None


@pytest.mark.parametrize("checks", [None, ["database"], ["runtime"]])
def test_local_diagnostics_are_structured_and_side_effect_free(environment, checks):
    _app, runtime, _service, client = environment
    before = len(runtime.store.list_audit())
    response = client.post("/api/v1/diagnostics/run", json={} if checks is None else {"checks": checks})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["local_only"] is True and data["ran_at"].endswith("+08:00")
    assert [item["key"] for item in data["checks"]] == (checks or ["database", "runtime"])
    for item in data["checks"]:
        assert set(item) == {"key", "label", "status", "message", "suggestion"}
        assert item["status"] == "ok" and item["suggestion"] is None
        assert any("\u4e00" <= char <= "\u9fff" for char in item["label"] + item["message"])
        assert "写" not in item["message"]
    assert len(runtime.store.list_audit()) == before
    invalid = client.post("/api/v1/diagnostics/run", json={"checks": ["network"]})
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "INVALID_INPUT"


def test_local_diagnostics_fail_without_leaking(environment, monkeypatch):
    app, runtime, _service, client = environment
    @contextmanager
    def broken():
        raise RuntimeError(SECRET)
        yield
    with monkeypatch.context() as patch:
        patch.setattr(runtime.store, "transaction", broken)
        response = client.post("/api/v1/diagnostics/run", json={"checks": ["database"]})
    item = response.json()["data"]["checks"][0]
    assert item["status"] == "error" and item["suggestion"]
    assert SECRET not in response.text
    app.state.stella_runtime = None
    response = client.post("/api/v1/diagnostics/run", json={})
    assert response.status_code == 503 and response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_system_info_uses_store_and_real_metadata(environment, monkeypatch, tmp_path):
    _app, runtime, _service, client = environment
    import stella
    package = tmp_path / "loaded" / "stella"
    package.mkdir(parents=True)
    loaded = package / "__init__.py"
    monkeypatch.setattr(stella, "__file__", str(loaded))
    installed = SimpleNamespace(version="2.3.4", locate_file=lambda _name: loaded)
    monkeypatch.setattr(status.metadata, "distribution", lambda _name: installed)
    data = client.get("/api/v1/status/system-info").json()["data"]
    assert data["coreVersion"] == "2.3.4" and data["databasePath"] == str(runtime.store.path)
    source = package.parent / "pyproject.toml"
    source.write_text('[project]\nname = "stella-core"\nversion = "7.8.9"\n', encoding="utf-8")
    assert status.core_version() == "7.8.9"
    def unavailable(_name):
        raise status.metadata.PackageNotFoundError()
    monkeypatch.setattr(status.metadata, "distribution", unavailable)
    assert status.core_version() == "7.8.9"
    source.unlink()
    assert status.core_version() is None
    persistent_store = runtime.store
    runtime.store = MemoryStore(":memory:", default_role_id="test-role").open()
    try:
        assert client.get("/api/v1/status/system-info").json()["data"]["databasePath"] == ":memory:"
    finally:
        runtime.store.close()
        runtime.store = persistent_store


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel"])
def test_backup_sources_survive_restore_failure_and_cancellation(environment, outcome):
    app, runtime, _service, client = environment
    created = client.post("/api/v1/config/backup/create").json()["data"]
    assert created["kind"] == "manual" and created["timestamp"].endswith("+08:00")
    root = backups._backup_directory(runtime)
    rollback_id = "stella-20261111-120000-aabbccdd"
    async def coordinator(target):
        runtime.store.backup(root / f"{rollback_id}.sqlite3")
        if outcome == "cancel":
            raise asyncio.CancelledError()
        if outcome == "failure":
            raise RuntimeError(SECRET)
        runtime.store.restore(target)
        return {"rollback_backup_id": rollback_id}
    app.state.restore_coordinator = coordinator
    request = Request({"type": "http", "app": app, "headers": []})
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(backups.restore_backup(created["backup_id"], request))
    elif outcome == "failure":
        with pytest.raises(HTTPException) as failure:
            asyncio.run(backups.restore_backup(created["backup_id"], request))
        assert failure.value.status_code == 500 and SECRET not in str(failure.value.detail)
    else:
        assert asyncio.run(backups.restore_backup(created["backup_id"], request))["data"]["restored"] is True
    listing = client.get("/api/v1/config/backup/list").json()["data"]["backups"]
    assert {item["backup_id"]: item["kind"] for item in listing} == {created["backup_id"]: "manual", rollback_id: "rollback"}
    assert all(item["timestamp"].endswith("+08:00") and item["notes"] is None for item in listing)
    rebuilt = create_app(stella_service=app.state.stella_service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    assert {item["backup_id"]: item["kind"] for item in backups._list(rebuilt.state.stella_runtime)}[rollback_id] == "rollback"
    assert client.delete(f"/api/v1/config/backup/{rollback_id}").status_code == 200
    assert not backups._source_path(root, rollback_id).exists()


def test_restore_barrier_prevents_manual_backup_misclassification(environment):
    app, runtime, _service, client = environment
    created = client.post("/api/v1/config/backup/create").json()["data"]
    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()
        async def coordinator(_target):
            started.set()
            await release.wait()
            runtime.store.backup(backups._backup_directory(runtime) / "stella-20261111-120001-11223344.sqlite3")
            return {}
        app.state.restore_coordinator = coordinator
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
                                     headers={"X-API-Key": KEY}) as async_client:
            task = asyncio.create_task(async_client.post(f"/api/v1/config/backup/{created['backup_id']}/restore"))
            await asyncio.wait_for(started.wait(), 2)
            blocked = await async_client.post("/api/v1/config/backup/create")
            release.set()
            assert blocked.status_code == 503
            assert (await asyncio.wait_for(task, 2)).status_code == 200
    asyncio.run(exercise())
    assert sorted(item["kind"] for item in backups._list(runtime)) == ["manual", "rollback"]


def test_backup_legacy_corrupt_and_reserved_auto_metadata(environment):
    _app, runtime, _service, client = environment
    created = client.post("/api/v1/config/backup/create").json()["data"]
    root = backups._backup_directory(runtime)
    source = backups._source_path(root, created["backup_id"])
    source.unlink()
    legacy = backups._list(runtime)[0]
    assert legacy["kind"] == "manual" and "来源未记录" in legacy["notes"]
    source.write_text(json.dumps({"version": 1, "kind": [SECRET], "path": "../../secret"}), encoding="utf-8")
    corrupt = backups._list(runtime)[0]
    assert corrupt["kind"] == "manual" and "元数据无效" in corrupt["notes"]
    assert SECRET not in json.dumps(corrupt, ensure_ascii=False)
    backups._write_kind(root, created["backup_id"], "auto")
    assert backups._list(runtime)[0]["kind"] == "auto"


def test_restore_outer_cancellation_keeps_barrier_until_snapshot_is_recorded(environment):
    app, runtime, _service, client = environment
    created = client.post("/api/v1/config/backup/create").json()["data"]
    rollback_id = "stella-20261111-120002-99887766"
    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()
        async def coordinator(_target):
            started.set()
            await release.wait()
            runtime.store.backup(backups._backup_directory(runtime) / f"{rollback_id}.sqlite3")
            return {"rollback_backup_id": rollback_id}
        app.state.restore_coordinator = coordinator
        request = Request({"type": "http", "app": app, "headers": []})
        task = asyncio.create_task(backups.restore_backup(created["backup_id"], request))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(RuntimeError, match="database_maintenance_already_active"):
            await app.state.enter_database_maintenance()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        await app.state.enter_database_maintenance()
        await app.state.exit_database_maintenance()
    asyncio.run(exercise())
    assert next(item for item in backups._list(runtime) if item["backup_id"] == rollback_id)["kind"] == "rollback"


def test_backup_metadata_link_is_not_read_and_directory_link_is_rejected(environment, monkeypatch):
    _app, runtime, _service, client = environment
    created = client.post("/api/v1/config/backup/create").json()["data"]
    root = backups._backup_directory(runtime)
    source = backups._source_path(root, created["backup_id"])
    original_is_symlink = Path.is_symlink
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda path: path == source or original_is_symlink(path))
        item = backups._list(runtime)[0]
        assert item["kind"] == "manual" and "元数据无效" in item["notes"]
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda path: path == root or original_is_symlink(path))
        response = client.get("/api/v1/config/backup/list")
        assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_INPUT"


def test_world_files_dynamic_sorted_and_never_materialize(environment):
    _app, runtime, _service, client = environment
    registry = RoleRegistryStore(runtime, bundled_root=roles.ROLE_ROOT)
    # Register a minimal existing legacy package without executing its Python.
    package = roles.ROLE_ROOT / "legacy"
    (package / "world").mkdir(parents=True)
    (package / "__init__.py").write_text("raise RuntimeError('must not execute')", encoding="utf-8")
    for name in ("world", "activities", "mates"):
        (package / "world" / f"{name}.yaml").write_text("{}", encoding="utf-8")
    (package / "world" / "not_editable.yaml").write_text("{}", encoding="utf-8")
    with runtime.store.transaction() as tx:
        registry._schema(tx)
        registry._save(tx, registry._value({"role_id": "legacy"}, "bundled", "inactive", package))
        registry._save(tx, registry._value({"role_id": "unmaterialized"}, "created", "draft", None, package_available=False))
        registry._save(tx, registry._value({"role_id": "retained"}, "created", "retained", None, package_available=False))
    url = "/api/v1/roles/legacy"
    assert client.get(url).json()["data"]["world_files"] == ["activities", "mates", "world"]
    (package / "world" / "mates.yaml").unlink()
    assert client.get(url).json()["data"]["world_files"] == ["activities", "world"]
    assert client.get("/api/v1/roles/unmaterialized").json()["data"]["world_files"] == []
    assert not (runtime.data_dir / "roles" / "unmaterialized").exists()
    assert client.get("/api/v1/roles/retained").json()["data"]["world_files"] == []
    created = client.post("/api/v1/roles", json={"name": "新草稿", "role_id": "new-draft"})
    assert created.status_code == 201
    assert client.get("/api/v1/roles/new-draft").json()["data"]["world_files"] == ["places", "schedule"]


def test_world_file_link_escape_is_rejected(environment, monkeypatch):
    _app, runtime, _service, client = environment
    registry = RoleRegistryStore(runtime, bundled_root=roles.ROLE_ROOT)
    package = roles.ROLE_ROOT / "linked"
    (package / "world").mkdir(parents=True)
    target = package / "world" / "world.yaml"
    target.write_text("{}", encoding="utf-8")
    with runtime.store.transaction() as tx:
        registry._schema(tx)
        registry._save(tx, registry._value({"role_id": "linked"}, "bundled", "inactive", package))
    import app.role_registry as role_registry
    original = role_registry._is_link
    monkeypatch.setattr(role_registry, "_is_link", lambda path: path == target or original(path))
    response = client.get("/api/v1/roles/linked")
    assert response.status_code == 422 and response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"


@pytest.mark.parametrize("url", ["/api/v1/settings", "/api/v1/settings/providers",
                                 "/api/v1/settings/providers/provider-1"])
def test_provider_reads_keep_one_sqlite_snapshot_during_external_commit(environment, monkeypatch, url):
    app, runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    record(store)
    original_settings = store.settings()
    updated_settings = json.loads(json.dumps(original_settings))
    updated_provider = updated_settings["providers"][0]
    updated_provider.update(endpoint="https://new.invalid/v1", selected_model="new-model")
    new_record = {"tested": "models", "reachable": True, "latency_ms": 19, "checked_at": STAMP,
                  "config_fingerprint": store.provider_test_fingerprint(updated_provider)}
    settings_loaded, committed = threading.Event(), threading.Event()
    original_load = store._load
    interrupted = False
    def controlled_load(tx, kind, scope, item_id, **kwargs):
        nonlocal interrupted
        value = original_load(tx, kind, scope, item_id, **kwargs)
        if kind == "settings" and not interrupted:
            interrupted = True
            settings_loaded.set()
            assert committed.wait(2), "independent SQLite writer did not commit"
        return value
    def commit_new_snapshot():
        assert settings_loaded.wait(2)
        with sqlite3.connect(runtime.store.path, timeout=2) as connection:
            connection.execute("UPDATE desktop_documents SET payload_json=? WHERE kind='settings'",
                               (json.dumps(updated_settings),))
            connection.execute("UPDATE desktop_documents SET payload_json=? WHERE kind='provider_test'",
                               (json.dumps(new_record),))
        committed.set()
    def provider_data(response):
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        return data["providers"][0] if url.endswith("/settings") else data[0] if isinstance(data, list) else data
    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        patch.setattr(store, "_load", controlled_load)
        future = pool.submit(commit_new_snapshot)
        old = provider_data(client.get(url))
        future.result(timeout=2)
    assert old["endpoint"] == "https://fake.invalid/v1"
    assert old["selected_model"] == "fake-model" and old["last_test"]["mode"] == "generation"
    new = provider_data(client.get(url))
    assert new["endpoint"] == "https://new.invalid/v1"
    assert new["selected_model"] == "new-model" and new["last_test"]["mode"] == "models"


def test_models_and_generation_tests_are_kept_apart(environment):
    """D10 (supersedes F13's "latest must be generation"): each mode keeps its own entry,
    so a later models test neither hides nor rewrites a passed generation test."""
    app, _runtime, _service, client = environment
    add_provider(app.state.desktop)
    app.state.desktop.set_active_provider("provider-1")
    app.state.active_provider_applied = True
    app.state.provider_test_transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={
        "data": [{"id": "fake-model"}], "choices": [{"message": {"content": "{\"ok\":true}"}}],
    }))
    seen = []
    for mode, ready, complete in [("models", False, False), ("generation", True, True), ("models", True, True)]:
        response = (client.get("/api/v1/settings/providers/provider-1/models") if mode == "models" else
                    client.post("/api/v1/settings/providers/provider-1/test", json={"mode": mode}))
        assert response.status_code == 200
        onboarding = client.get("/api/v1/system/state").json()["data"]["onboarding"]
        assert onboarding["provider_ready"] is ready and onboarding["complete"] is complete
        provider = client.get("/api/v1/settings/providers/provider-1").json()["data"]
        seen.append(provider["last_tests"])
        assert provider["last_test"] == max(provider["last_tests"].values(), key=lambda item: item["tested_at"])
    assert set(seen[0]) == {"models"} and set(seen[1]) == {"models", "generation"}
    assert seen[2]["generation"] == seen[1]["generation"]  # untouched by the later models test
    assert seen[2]["models"]["tested_at"] >= seen[1]["models"]["tested_at"]
    # Changing the endpoint, model or key invalidates both entries together.
    app.state.desktop.provider("provider-1", {"selected_model": "other-model"})
    provider = client.get("/api/v1/settings/providers/provider-1").json()["data"]
    assert provider["last_tests"] == {} and provider["last_test"] is None


def test_onboarding_never_combines_running_before_stop_with_later_generation(environment):
    app, _runtime, service, client = environment
    store = app.state.desktop
    add_provider(store)
    store.set_active_provider("provider-1")
    app.state.active_provider_applied = True
    class InterleavedService:
        runtime = service.runtime
        role_package = service.role_package
        stopped = False
        @property
        def running(self):
            if not self.stopped:
                # Return the sampled running value after an intervening stop and
                # generation commit. At no point were both conditions true.
                self.stopped = True
                record(store)
                return True
            return False
    app.state.stella_service = InterleavedService()
    first = client.get("/api/v1/system/state").json()["data"]["onboarding"]
    second = client.get("/api/v1/system/state").json()["data"]["onboarding"]
    assert first["complete"] is False
    assert second["provider_ready"] is True and second["companion_active"] is False and second["complete"] is False
    assert not store._onboarding_marker_path().exists()


def test_onboarding_rechecks_lifecycle_at_latch_and_does_not_wait_for_busy_lock(environment, monkeypatch):
    app, _runtime, service, client = environment
    store = app.state.desktop
    add_provider(store)
    store.set_active_provider("provider-1")
    record(store)
    app.state.active_provider_applied = True
    original = store._onboarding_marker_complete
    def stop_at_latch(marker):
        service.running = False
        return original(marker)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_onboarding_marker_complete", stop_at_latch)
        assert client.get("/api/v1/system/state").json()["data"]["onboarding"]["complete"] is False
    service.running = True
    async def exercise():
        service._lifecycle_lock = asyncio.Lock()
        await service._lifecycle_lock.acquire()
        try:
            state = await asyncio.wait_for(system._controlled_onboarding_state(
                Request({"type": "http", "app": app, "headers": []})), 0.5)
            assert state["provider_ready"] is True and state["complete"] is False
        finally:
            service._lifecycle_lock.release()
    asyncio.run(exercise())


@pytest.mark.parametrize("legacy", [False, True])
def test_onboarding_survives_restoring_old_business_snapshot_and_reopen(environment, legacy):
    app, runtime, service, client = environment
    old = client.post("/api/v1/config/backup/create").json()["data"]
    if legacy:
        with runtime.store.transaction() as tx:
            app.state.desktop._save(tx, "onboarding", "desktop", "completion", {"complete": True})
    else:
        assert app.state.desktop.onboarding_complete(True) is True
    async def restore(target):
        runtime.store.backup(backups._backup_directory(runtime) / "stella-20261111-120003-55667788.sqlite3")
        runtime.store.restore(target)
        return {}
    app.state.restore_coordinator = restore
    assert client.post(f"/api/v1/config/backup/{old['backup_id']}/restore").status_code == 200
    with runtime.store.transaction() as tx:
        assert tx.execute("SELECT 1 FROM desktop_documents WHERE kind='onboarding'").fetchone() is None
    marker = app.state.desktop._onboarding_marker_path()
    assert json.loads(marker.read_text(encoding="utf-8")) == {"version": 1, "complete": True}
    path = runtime.store.path
    runtime.store.close()
    runtime.store = MemoryStore(path, default_role_id="test-role").open()
    rebuilt = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with _TestClient(rebuilt, base_url="http://127.0.0.1", headers={"X-API-Key": KEY}) as other:
        state = other.get("/api/v1/system/state").json()["data"]["onboarding"]
        assert state["provider_ready"] is False and state["complete"] is True


def test_onboarding_marker_is_atomic_bounded_and_not_used_for_memory_store(environment, monkeypatch):
    app, runtime, _service, _client = environment
    store = app.state.desktop
    marker = store._onboarding_marker_path()
    for content in ('{"version":1,"complete":true,"extra":"secret"}', 'x' * 129, '{"version":true,"complete":true}'):
        marker.write_text(content, encoding="utf-8")
        assert store.onboarding_complete(False) is False
    marker.unlink()
    import app.desktop as desktop_module
    original_replace = desktop_module.os.replace
    def fail_replace(source, destination):
        if Path(destination) == marker:
            raise PermissionError("synthetic marker write failure")
        return original_replace(source, destination)
    with monkeypatch.context() as patch:
        patch.setattr(desktop_module.os, "replace", fail_replace)
        with pytest.raises(PermissionError):
            store.onboarding_complete(True)
    assert not marker.exists() and not list(marker.parent.glob(".onboarding-completion-*"))
    assert store.onboarding_complete(False) is False
    assert store.onboarding_complete(True) is True
    original_link = Path.is_symlink
    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda path: path == marker or original_link(path))
        with pytest.raises(HTTPException) as failure:
            store.onboarding_complete(False)
        assert failure.value.status_code == 503
    persistent = runtime.store
    try:
        runtime.store = MemoryStore(":memory:", default_role_id="test-role").open()
        assert store.onboarding_complete(False) is False
        assert store.onboarding_complete(True) is True
        runtime.store.close()
        runtime.store = MemoryStore(":memory:", default_role_id="test-role").open()
        assert store.onboarding_complete(False) is False
    finally:
        runtime.store.close()
        runtime.store = persistent


@pytest.mark.parametrize("kind", ["restart", "role_activation"])
def test_historical_restart_failure_code_normalizes_only_at_read(environment, kind):
    app, runtime, _service, client = environment
    manager = app.state.restart_jobs
    job_id = manager.create_external(kind=kind)["job_id"]
    manager.update_job(job_id, status="failed", stage="failed", stage_label="任务失败",
                       error={"code": "CORE_RELOAD_FAILED", "message": "旧任务失败"})
    response = client.get(f"/api/v1/system/jobs/{job_id}")
    assert response.status_code == 200
    expected = "RESTART_FAILED" if kind == "restart" else "CORE_RELOAD_FAILED"
    assert response.json()["data"]["error"]["code"] == expected
    with runtime.store.transaction() as tx:
        assert json.loads(tx.execute("SELECT error_json FROM desktop_lifecycle_jobs WHERE job_id=?", (job_id,)).fetchone()[0])["code"] == "CORE_RELOAD_FAILED"


def test_core_version_rejects_unrelated_or_malformed_source_and_distribution(environment, monkeypatch, tmp_path):
    _app, _runtime, _service, client = environment
    import stella
    loaded = tmp_path / "source" / "stella" / "__init__.py"
    loaded.parent.mkdir(parents=True)
    monkeypatch.setattr(stella, "__file__", str(loaded))
    distribution = SimpleNamespace(version="8.8.8", locate_file=lambda _name: tmp_path / "unrelated" / "stella" / "__init__.py")
    monkeypatch.setattr(status.metadata, "distribution", lambda _name: distribution)
    assert status.core_version() is None
    source = loaded.parent.parent / "pyproject.toml"
    for invalid in ('project = "scalar"', '[project]\nname = "other"\nversion = "9.9.9"', '[broken'):
        source.write_text(invalid, encoding="utf-8")
        response = client.get("/api/v1/status/system-info")
        assert response.status_code == 200 and response.json()["data"]["coreVersion"] is None
    source.unlink()
    distribution.locate_file = lambda _name: loaded
    distribution.version = None
    assert status.core_version() is None
    def malformed(_name):
        raise ValueError("invalid distribution metadata")
    monkeypatch.setattr(status.metadata, "distribution", malformed)
    assert status.core_version() is None


def test_damaged_world_package_does_not_block_isolated_data_reads_or_safe_delete(environment, monkeypatch):
    app, runtime, _service, client = environment
    for role_id in ("damaged", "other"):
        assert client.post("/api/v1/roles", json={"name": role_id, "role_id": role_id}).status_code == 201
        runtime.store.register_role_scope(role_id=role_id, scope_id="shared")
        assert client.post("/api/v1/contacts", params={"role_id": role_id, "scope_id": "shared"},
                           json={"name": role_id}).status_code == 201
        assert client.post("/api/v1/memory", params={"role_id": role_id},
                           json={"scope_id": "shared", "title": role_id, "content": role_id}).status_code == 201
    target = runtime.data_dir / "roles" / "damaged" / "world" / "places.yaml"
    import app.role_registry as registry_module
    original = registry_module._is_link
    monkeypatch.setattr(registry_module, "_is_link", lambda path: path == target or original(path))
    assert client.get("/api/v1/roles/damaged").status_code == 422
    assert "world_files" not in app.state.role_registry.require_role("damaged")
    params = {"role_id": "damaged", "scope_id": "shared"}
    for endpoint, field in (("contacts", "name"), ("memory", "title")):
        response = client.get(f"/api/v1/{endpoint}", params=params)
        assert response.status_code == 200, response.text
        assert [item[field] for item in response.json()["data"]["items"]] == ["damaged"]
    response = client.delete("/api/v1/roles/damaged")
    assert response.status_code == 200 and response.json()["data"]["package_deleted"] is True
    assert (runtime.data_dir / "roles" / "other").is_dir()


def test_cancel_during_source_registration_waits_for_worker_before_releasing_barrier(environment, monkeypatch):
    app, runtime, _service, client = environment
    original = client.post("/api/v1/config/backup/create").json()["data"]
    root = backups._backup_directory(runtime)
    rollback_id = "stella-20261111-120004-a1b2c3d4"
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    write_kind = backups._write_kind
    def blocked_registration(directory, backup_id, kind):
        if kind == "rollback":
            entered.set()
            assert release.wait(2), "registration worker was not released"
        write_kind(directory, backup_id, kind)
        finished.set()
    monkeypatch.setattr(backups, "_write_kind", blocked_registration)
    async def restore(_target):
        runtime.store.backup(root / f"{rollback_id}.sqlite3")
        runtime.store.restore(_target)
        return {"rollback_backup_id": rollback_id}
    app.state.restore_coordinator = restore
    async def exercise():
        task = asyncio.create_task(backups.restore_backup(original["backup_id"], Request({"type": "http", "app": app, "headers": []})))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
            with pytest.raises(RuntimeError, match="database_maintenance_already_active"):
                await app.state.enter_database_maintenance()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert finished.is_set()
        await app.state.enter_database_maintenance()
        await app.state.exit_database_maintenance()
    asyncio.run(exercise())
    assert backups._read_kind(root, rollback_id) == ("rollback", None)


@pytest.mark.parametrize("failure_point", ["write", "replace"])
def test_restore_intent_failure_stops_before_core_and_can_retry(environment, monkeypatch, failure_point):
    app, runtime, _service, client = environment
    original = client.post("/api/v1/config/backup/create").json()["data"]
    root = backups._backup_directory(runtime)
    called = []
    async def restore(_target):
        called.append(True)
        return {}
    app.state.restore_coordinator = restore
    with monkeypatch.context() as patch:
        if failure_point == "write":
            original_write = backups._atomic_source_json
            def fail_write(directory, destination, value):
                if Path(destination).name == backups.RESTORE_INTENT:
                    raise PermissionError("synthetic intent write failure")
                return original_write(directory, destination, value)
            patch.setattr(backups, "_atomic_source_json", fail_write)
        else:
            original_replace = backups.os.replace
            def fail_replace(source, destination):
                if Path(destination).name == backups.RESTORE_INTENT:
                    raise PermissionError("synthetic intent replace failure")
                return original_replace(source, destination)
            patch.setattr(backups.os, "replace", fail_replace)
        response = client.post(f"/api/v1/config/backup/{original['backup_id']}/restore")
        assert response.status_code == 500 and not called
    assert not (root / backups.RESTORE_INTENT).exists()
    assert not list(root.glob(".backup-source-*"))
    assert client.post(f"/api/v1/config/backup/{original['backup_id']}/restore").status_code == 200
    assert len(called) == 1


@pytest.mark.parametrize("failure_point", ["write", "replace"])
def test_restore_success_keeps_retry_evidence_when_source_metadata_fails(environment, monkeypatch, failure_point):
    app, runtime, _service, client = environment
    original = client.post("/api/v1/config/backup/create").json()["data"]
    app.state.desktop.write("test-record", "desktop", {"id": "post-backup"}, create=True)
    root = backups._backup_directory(runtime)
    rollback_id = "stella-20261111-120005-1122aabb"
    async def restore(target):
        runtime.store.backup(root / f"{rollback_id}.sqlite3")
        runtime.store.restore(target)
        return {"rollback_backup_id": rollback_id}
    app.state.restore_coordinator = restore
    with monkeypatch.context() as patch:
        if failure_point == "write":
            original_write = backups._write_kind
            def fail_write(directory, backup_id, kind):
                if kind == "rollback":
                    raise PermissionError("synthetic source write failure")
                return original_write(directory, backup_id, kind)
            patch.setattr(backups, "_write_kind", fail_write)
        else:
            original_replace = backups.os.replace
            def fail_replace(source, destination):
                if Path(destination) == backups._source_path(root, rollback_id):
                    raise PermissionError("synthetic source replace failure")
                return original_replace(source, destination)
            patch.setattr(backups.os, "replace", fail_replace)
        response = client.post(f"/api/v1/config/backup/{original['backup_id']}/restore")
        assert response.status_code == 200 and response.json()["data"]["restored"] is True
        assert app.state.desktop.list("test-record", "desktop") == []
        assert (root / backups.RESTORE_INTENT).is_file()
        listing = client.get("/api/v1/config/backup/list").json()["data"]["backups"]
        assert next(item for item in listing if item["backup_id"] == rollback_id)["kind"] == "rollback"
        assert client.post("/api/v1/config/backup/create").status_code == 503
    listing = client.get("/api/v1/config/backup/list").json()["data"]["backups"]
    assert next(item for item in listing if item["backup_id"] == rollback_id)["kind"] == "rollback"
    assert not (root / backups.RESTORE_INTENT).exists()
    assert backups._read_kind(root, rollback_id) == ("rollback", None)
    assert client.post("/api/v1/config/backup/create").status_code == 200


@pytest.mark.parametrize("failure_point", ["directory", "permission"])
def test_backup_metadata_cleanup_remains_retryable_after_sqlite_deletion(environment, monkeypatch, failure_point):
    _app, runtime, _service, client = environment
    original = client.post("/api/v1/config/backup/create").json()["data"]
    root = backups._backup_directory(runtime)
    source = backups._source_path(root, original["backup_id"])
    url = f"/api/v1/config/backup/{original['backup_id']}"
    with monkeypatch.context() as patch:
        if failure_point == "directory":
            source.unlink()
            source.mkdir()
            (source / "do-not-delete.txt").write_text("keep", encoding="utf-8")
        else:
            original_unlink = Path.unlink
            def fail_unlink(path, *args, **kwargs):
                if path == source:
                    raise PermissionError("synthetic cleanup failure")
                return original_unlink(path, *args, **kwargs)
            patch.setattr(Path, "unlink", fail_unlink)
        response = client.delete(url)
        assert response.status_code == 200 and response.json()["data"]["metadata_cleanup_pending"] is True
        assert not (root / f"{original['backup_id']}.sqlite3").exists()
        assert client.delete(url).json()["data"]["metadata_cleanup_pending"] is True
    if failure_point == "directory":
        assert (source / "do-not-delete.txt").read_text(encoding="utf-8") == "keep"
        (source / "do-not-delete.txt").unlink()
        source.rmdir()
        source.write_text('{"version":1,"kind":"manual"}', encoding="utf-8")
    response = client.delete(url)
    assert response.status_code == 200 and response.json()["data"]["metadata_cleanup_pending"] is False
    assert not source.exists()


def test_pre_d10_single_record_is_read_as_its_own_mode(environment):
    """A stored pre-D10 record keeps showing until that mode is tested again; the next
    test of the other mode is stored beside it instead of replacing it."""
    app, runtime, _service, client = environment
    store = app.state.desktop
    add_provider(store)
    fingerprint = store.provider_test_fingerprint(store.provider("provider-1"))
    legacy = {"tested": "generation", "reachable": True, "generation_ok": True, "latency_ms": 5,
              "checked_at": STAMP, "config_fingerprint": fingerprint}
    with store.lock, runtime.store.transaction() as tx:
        store._schema(tx)
        store._save(tx, "provider_test", "desktop", "provider-1", legacy)
    provider = client.get("/api/v1/settings/providers/provider-1").json()["data"]
    assert set(provider["last_tests"]) == {"generation"} and provider["last_test"]["mode"] == "generation"
    assert store.record_provider_test("provider-1", fingerprint, {
        "tested": "models", "reachable": True, "model_count": 1, "latency_ms": 3, "checked_at": STAMP})
    provider = client.get("/api/v1/settings/providers/provider-1").json()["data"]
    assert set(provider["last_tests"]) == {"models", "generation"}
