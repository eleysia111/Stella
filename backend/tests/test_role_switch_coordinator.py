from __future__ import annotations

import base64
import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient
from PIL import Image

from app.api.v1.routes import roles
from app.main import create_app
from app.role_registry import RoleRegistryStore
from stella.memory.store import MemoryStore


API_KEY = "role-switch-tests-" + "x" * 40


def _package(role_id: str) -> bytes:
    avatar = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(avatar, format="PNG")
    files = {
        "manifest.json": json.dumps({"stella_spec_version": "1.0.0", "role_id": role_id,
            "name": "星见", "version": "1.0.0", "author": "test", "description": "test",
            "created_at": "2026-11-09T12:00:00+08:00"}).encode(),
        "persona/prompt.txt": "我是星见。".encode(),
        "persona/rules.yaml": b"rules: []\n",
        "world/schedule.yaml": b"schedule: []\n",
        "world/places.yaml": b"places: []\n",
        "assets/avatar.png": avatar.getvalue(),
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return output.getvalue()


class FakeService:
    def __init__(self, runtime, *, supported=True):
        self.runtime = runtime
        self.config = SimpleNamespace(role_switch_drain_seconds=1)
        self.role_package = SimpleNamespace(role_id=runtime.config.role_id)
        self._proactive_targets = (SimpleNamespace(scope_id="shared"),)
        self._lifecycle_lock = __import__("asyncio").Lock()
        self.running = True
        self.supported = supported

    def role_switch_capability(self):
        if self.supported:
            return {"supported": True, "blocked_channels": []}
        return {"supported": False, "blocked_channels": [{
            "channel_id": "wechat-1", "channel_kind": "wechatpadpro",
            "reason_code": "INBOUND_REPLAY_UNAVAILABLE", "message": "渠道无法补拉",
        }]}

    async def switch_role(self, role_id, package_path, *, job_id, commit, rollback=None, progress=None):
        await progress("validating")
        self.runtime.config.role_id = role_id
        self.role_package = SimpleNamespace(role_id=role_id)
        await progress("starting")
        await commit(self)

    async def reload(self):
        return {}


@pytest.fixture
def client(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    original = bundled / "original"
    avatar = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(avatar, format="PNG")
    for name, content in {
        "manifest.json": json.dumps({"stella_spec_version": "1.0.0", "role_id": "original",
            "name": "Original", "version": "1.0.0", "author": "test", "description": "original",
            "created_at": "2026-11-09T12:00:00+08:00"}).encode(),
        "persona/prompt.txt": b"original",
        "persona/rules.yaml": b"rules: []\n",
        "world/schedule.yaml": b"schedule: []\n",
        "world/places.yaml": b"places: []\n",
        "assets/avatar.png": avatar.getvalue(),
    }.items():
        path = original / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    monkeypatch.setattr(roles, "ROLE_ROOT", bundled)
    runtime = SimpleNamespace(data_dir=tmp_path / "data", config=SimpleNamespace(role_id="original"))
    runtime.data_dir.mkdir()
    runtime.store = MemoryStore(runtime.data_dir / "registry.sqlite3", default_role_id="original").open()
    runtime.store.register_role_scope(role_id="original", scope_id="shared")
    service = FakeService(runtime)
    app = create_app(stella_service=service, api_key=API_KEY,
                     desktop_encryption_key=base64.urlsafe_b64encode(b"R" * 32))
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as value:
        yield runtime, service, app, value
    runtime.store.close()


def _import(client, role_id="star"):
    return client.post("/api/v1/roles/import", content=_package(role_id),
                       headers={"Content-Type": "application/zip"})


def _wait_job(client, job_id):
    for _ in range(100):
        response = client.get(f"/api/v1/system/jobs/{job_id}")
        assert response.status_code == 200, response.text
        job = response.json()["data"]
        if job["status"] in {"succeeded", "failed"}:
            return job
        time.sleep(0.01)
    raise AssertionError("role activation job did not finish")


def test_switch_capability_blocks_before_persisting_a_job(client):
    runtime, service, app, http = client
    assert _import(http).status_code == 201
    service.supported = False

    state = http.get("/api/v1/system/state").json()["data"]
    assert state["role_switch_capability"]["supported"] is False
    assert state["role_switch_capability"]["blocked_channels"][0]["channel_id"] == "wechat-1"
    response = http.post("/api/v1/roles/star/activate")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "ROLE_SWITCH_UNSUPPORTED"
    assert response.json()["error"]["details"]["blocked_channels"][0]["reason_code"] == "INBOUND_REPLAY_UNAVAILABLE"
    with runtime.store.transaction() as tx:
        assert tx.execute("SELECT COUNT(*) FROM desktop_lifecycle_jobs").fetchone()[0] == 0


def test_ready_switch_commits_active_role_and_only_empty_scope_bindings(client):
    runtime, service, _app, http = client
    imported = _import(http)
    assert imported.status_code == 201, imported.text
    assert imported.json()["data"]["file_count"] == 6
    assert imported.json()["data"]["role"]["role_id"] == "star"

    response = http.post("/api/v1/roles/star/activate")
    assert response.status_code == 202, response.text
    job = _wait_job(http, response.json()["data"]["job_id"])
    assert job["status"] == "succeeded"
    assert service.runtime.config.role_id == "star"
    assert RoleRegistryStore(runtime).active_role_id() == "star"
    contexts = {item["role_id"]: item["scope_ids"] for item in RoleRegistryStore(runtime).list_contexts()}
    assert contexts["original"] == ["shared", "wechatauto"]  # D24: every role is bound to the person scope
    assert contexts["star"] == ["shared", "wechatauto"]  # D24: every role is bound to the person scope
    assert http.get("/api/v1/system/state").json()["data"]["active_role_id"] == "star"


def test_same_active_role_creates_an_immediate_noop_even_when_listener_blocks_switch(client):
    _runtime, service, _app, http = client
    service.supported = False
    response = http.post("/api/v1/roles/original/activate")
    assert response.status_code == 202, response.text
    job = _wait_job(http, response.json()["data"]["job_id"])
    assert job["status"] == "succeeded"
    assert job["stage_label"] == "已是当前伴侣"
    assert response.json()["data"]["estimated_seconds"] == 0


def test_dual_rollback_failure_clears_active_registry_and_reports_unavailable(client):
    from stella.role_lifecycle import RoleSwitchError

    runtime, service, _app, http = client
    assert _import(http).status_code == 201

    async def fail_switch(*_args, **_kwargs):
        service.running = False
        service._role_unavailable = True
        raise RoleSwitchError("ROLE_SWITCH_ROLLBACK_FAILED")

    service.switch_role = fail_switch
    response = http.post("/api/v1/roles/star/activate")
    assert response.status_code == 202, response.text
    job = _wait_job(http, response.json()["data"]["job_id"])
    assert job["status"] == "failed"
    assert job["error"]["code"] == "ROLE_SWITCH_ROLLBACK_FAILED"
    assert job["rolled_back"] is False
    assert RoleRegistryStore(runtime).active_role_id() is None
    assert http.get("/api/v1/system/state").json()["data"]["onboarding"]["role_ready"] is False
