from __future__ import annotations

import base64
import asyncio
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.main import create_app

from client_support import RoleAwareTestClient
from stella.memory.store import MemoryStore


KEY = "system-test-" + "x" * 40
CIPHER_KEY = base64.urlsafe_b64encode(b"S" * 32)


class Runtime:
    def __init__(self, path: Path):
        self.data_dir = path.parent
        self.store = MemoryStore(path, default_role_id="shiroha").open()
        self.config = SimpleNamespace(role_id="shiroha")


@pytest.fixture
def runtime_factory(migrated_memory_database):
    """模拟服务测试只复用空 schema/catalog，任务与设置仍逐例创建。"""
    def create(path):
        shutil.copyfile(migrated_memory_database("shiroha"), path)
        return Runtime(path)
    return create


class Service:
    def __init__(self, runtime, *, fail=False, wait_for_release=False):
        self.runtime = runtime
        self.role_package = SimpleNamespace(role_id="shiroha")
        self.running = True
        self.fail = fail
        self.wait_for_release = wait_for_release
        self.reload_started = threading.Event()
        self.release_reload = threading.Event()
        if not wait_for_release:
            self.release_reload.set()
        self.reloads = 0

    async def reload(self):
        self.reloads += 1
        self.reload_started.set()
        if self.wait_for_release:
            await asyncio.to_thread(self.release_reload.wait, 2)
        if self.fail:
            raise RuntimeError("reload failed")


def client_for_app(app):
    return RoleAwareTestClient(app, base_url="http://127.0.0.1",
                               headers={"X-API-Key": KEY},
                               default_query_params={"role_id": "shiroha"})


def seed_generation_ready(app):
    store = app.state.desktop
    provider = {
        "id": "provider-1", "name": "Test", "type": "openai",
        "endpoint": "https://models.invalid/v1", "apiKey": "secret",
        "selected_model": "model-a", "enabled": True,
    }
    store.provider("provider-1", provider, create=True)
    store.set_active_provider("provider-1")
    stored_provider = store.provider("provider-1")
    fingerprint = store.provider_test_fingerprint(stored_provider)
    assert store.record_provider_test("provider-1", fingerprint, {
        "reachable": True, "tested": "generation", "generation_ok": True,
        "model": "model-a", "checked_at": "2026-11-08T12:00:00+08:00", "latency_ms": 2,
    })
    app.state.active_provider_applied = True


def wait_for_job(client, job_id):
    for _ in range(100):
        response = client.get(f"/api/v1/system/jobs/{job_id}")
        if response.json()["data"]["status"] in {"succeeded", "failed"}:
            return response
        time.sleep(0.01)
    raise AssertionError("restart job did not finish within test timeout")


def test_system_state_reports_onboarding_and_pending_restart(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "system.sqlite3")
    service = Service(runtime)
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(app) as client:
        seed_generation_ready(app)
        app.state.desktop.mark_pending_restart("persona", "shiroha", "人设已修改")
        response = client.get("/api/v1/system/state")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["active_role_id"] == "shiroha"
        assert data["onboarding"] == {
            "backend_ok": True, "provider_ready": True, "role_ready": True,
            "companion_active": True, "complete": True,
        }
        assert data["pending_restart"][0]["kind"] == "persona"
        assert data["pending_restart"][0]["since"].endswith("+08:00")
        assert data["last_backup_at"] is None
    runtime.store.close()


def test_restart_job_keeps_role_pending_when_reload_does_not_apply_package(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "restart.sqlite3")
    service = Service(runtime)
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(app) as client:
        app.state.desktop.mark_pending_restart("world", "shiroha", "世界设定已修改")
        response = client.post("/api/v1/system/restart")
        assert response.status_code == 202, response.text
        job_id = response.json()["data"]["job_id"]
        assert response.json()["data"]["estimated_seconds"] > 0
        result = wait_for_job(client, job_id)
        assert result.json()["data"]["status"] == "succeeded"
        assert result.json()["data"]["stage_label"] == "服务已重启，角色文件仍待应用"
        assert result.json()["data"]["applied_pending_restart"] == []
        assert result.json()["data"]["pending_restart_remaining"][0]["kind"] == "world"
        assert client.get("/api/v1/system/state").json()["data"]["pending_restart"][0]["kind"] == "world"
        assert service.reloads == 1
    runtime.store.close()


def test_system_state_exposes_current_restart_for_refresh(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "current-job.sqlite3")
    service = Service(runtime, wait_for_release=True)
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(app) as client:
        response = client.post("/api/v1/system/restart")
        assert response.status_code == 202, response.text
        job_id = response.json()["data"]["job_id"]
        assert service.reload_started.wait(1)
        current = client.get("/api/v1/system/state").json()["data"]["current_task"]
        assert current["job_id"] == job_id
        assert current["kind"] == "restart"
        assert current["status"] in {"pending", "running"}
        service.release_reload.set()
        assert wait_for_job(client, job_id).json()["data"]["status"] == "succeeded"
        assert client.get("/api/v1/system/state").json()["data"]["current_task"] is None
    runtime.store.close()


def test_restart_failure_keeps_pending_restart_and_is_visible(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "restart-failure.sqlite3")
    service = Service(runtime, fail=True)
    app = create_app(stella_service=service, api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(app) as client:
        app.state.desktop.mark_pending_restart("persona", "shiroha", "人设已修改")
        response = client.post("/api/v1/system/restart")
        assert response.status_code == 202
        result = wait_for_job(client, response.json()["data"]["job_id"])
        assert result.json()["data"]["status"] == "failed"
        assert result.json()["data"]["error"]["code"] == "RESTART_FAILED"
        assert client.get("/api/v1/system/state").json()["data"]["pending_restart"][0]["kind"] == "persona"
    runtime.store.close()


def test_system_job_unknown_id_is_not_found(tmp_path, runtime_factory):
    runtime = runtime_factory(tmp_path / "missing-job.sqlite3")
    app = create_app(stella_service=Service(runtime), api_key=KEY, desktop_encryption_key=CIPHER_KEY)
    with client_for_app(app) as client:
        response = client.get("/api/v1/system/jobs/does-not-exist")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "JOB_NOT_FOUND"
    runtime.store.close()
