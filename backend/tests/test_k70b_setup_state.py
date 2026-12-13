"""K70b（N13 §2.1）：发布版没有任何角色时进入待设置，导入并激活后换成真角色。"""
from __future__ import annotations

import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from app import build_flavor, setup_state
from app import sidecar_runtime
from app.api.v1.routes import roles as role_routes
from app.main import API_PREFIX, create_app
from app.sidecar_runtime import RuntimeStartupError, _saved_role, build_service
from test_role_switch_coordinator import _package

KEY = "k70b-setup-" + "x" * 40


@pytest.fixture
def release(tmp_path, monkeypatch):
    """发布版：flavor 是 release，内置角色目录是空的（打包时不带任何角色）。"""
    bundled = tmp_path / "bundled-empty"
    bundled.mkdir()
    monkeypatch.setattr(build_flavor, "FLAVOR", "release")
    monkeypatch.setattr(role_routes, "ROLE_ROOT", bundled)
    loads = []
    original = sidecar_runtime.load_role_package

    def load(role_id, *, override_path=None):
        loads.append((role_id, override_path))
        return original(role_id, override_path=override_path)

    monkeypatch.setattr(sidecar_runtime, "load_role_package", load)
    return tmp_path / "data", loads


def _open(data):
    service = build_service(data)
    app = create_app(stella_service=service, api_key=KEY)
    client = TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": KEY})
    client.__enter__()
    client.portal.call(service.start)
    return service, app, client


def _close(service, client):
    client.portal.call(service.stop)
    client.__exit__(None, None, None)
    service.runtime.close()


def _wait(client, job_id):
    # A loaded xdist run can take seconds to start a real runtime; wait on a deadline, not a count.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        job = client.get(f"/api/v1/system/jobs/{job_id}").json()["data"]
        if job["status"] in {"succeeded", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError("activation job did not finish")


def _import(client, role_id="star"):
    return client.post("/api/v1/roles/import", content=_package(role_id), headers={"Content-Type": "application/zip"})


def test_saved_role_fallback_depends_on_flavor(tmp_path, monkeypatch):
    assert _saved_role(tmp_path) == "shiroha"  # personal: unchanged
    monkeypatch.setattr(build_flavor, "FLAVOR", "release")
    assert _saved_role(tmp_path) is None
    with sqlite3.connect(tmp_path / "stella.sqlite3") as connection:
        connection.execute("CREATE TABLE role_registry(role_id TEXT PRIMARY KEY,status TEXT,source TEXT,payload_json TEXT)")
    assert _saved_role(tmp_path) is None
    with sqlite3.connect(tmp_path / "stella.sqlite3") as connection:
        connection.execute("INSERT INTO role_registry VALUES('star','inactive','user','{}')")
    with pytest.raises(RuntimeStartupError, match="ACTIVE_ROLE_INVALID"):
        _saved_role(tmp_path)


def test_release_starts_in_setup_imports_activates_and_restarts_as_that_role(release):
    data, loads = release
    service, app, client = _open(data)
    try:
        assert service.runtime.config.role_id == setup_state.SETUP_ROLE_ID
        state = client.get("/api/v1/system/state").json()["data"]
        assert state["setup_required"] is True and state["active_role_id"] is None
        assert client.get("/api/v1/roles").json()["data"]["items"] == []
        assert client.get("/api/v1/roles/list").status_code == 200
        assert client.get("/api/v1/settings").status_code == 200
        assert client.get("/api/v1/status/health").status_code == 200
        blocked = client.get("/api/v1/memory")
        assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "SETUP_REQUIRED"
        # The API key is still checked first.
        assert client.get("/api/v1/memory", headers={"X-API-Key": "wrong"}).status_code == 401
        # The scheduler never works on the placeholder.
        from app import model_schedule
        assert client.portal.call(model_schedule.schedule_tick, app) == []

        assert _import(client).status_code == 201
        job = client.post("/api/v1/roles/star/activate")
        assert job.status_code == 202, job.text
        assert _wait(client, job.json()["data"]["job_id"])["status"] == "succeeded"
        state = client.get("/api/v1/system/state").json()["data"]
        assert state["setup_required"] is False and state["active_role_id"] == "star"
        assert client.get("/api/v1/memory").status_code != 409  # past the gate; 422 = missing query
        contexts = [item for item in service.runtime.store.list_role_contexts() if item["role_id"] == "star"]
        assert "wechatauto" in contexts[0]["scope_ids"]
    finally:
        _close(service, client)

    service, app, client = _open(data)
    try:
        assert service.runtime.config.role_id == "star"
        assert client.get("/api/v1/system/state").json()["data"]["setup_required"] is False
        assert not (data / setup_state.SETUP_DIRECTORY).exists()
    finally:
        _close(service, client)
    # No load ever fell back to a bundled role package.
    assert loads and all(path is not None for _role, path in loads)


def test_failed_first_activation_returns_to_setup(release):
    data, _loads = release
    service, app, client = _open(data)
    try:
        assert _import(client).status_code == 201
        (data / "roles" / "star" / "persona" / "prompt.txt").unlink()
        job = client.post("/api/v1/roles/star/activate")
        if job.status_code == 202:
            assert _wait(client, job.json()["data"]["job_id"])["status"] == "failed"
        else:
            assert job.status_code in {409, 422}, job.text
        assert service.runtime.config.role_id == setup_state.SETUP_ROLE_ID
        assert client.get("/api/v1/system/state").json()["data"]["setup_required"] is True
    finally:
        _close(service, client)


def test_placeholder_can_never_be_registered(release):
    data, _loads = release
    service, app, client = _open(data)
    try:
        response = _import(client, setup_state.SETUP_ROLE_ID)
        assert response.status_code == 422, response.text
        assert client.get("/api/v1/roles").json()["data"]["items"] == []
    finally:
        _close(service, client)


def _concrete(path):
    values = {"role_id": "star", "scope_id": "wechatauto"}
    parts = []
    for part in path.split("/"):
        if part.startswith("{") and part.endswith("}"):
            parts.append(values.get(part[1:-1], "x1"))
        else:
            parts.append(part)
    return "/".join(parts)


def test_every_route_outside_the_allowlist_answers_setup_required(release):
    data, _loads = release
    service, app, client = _open(data)
    try:
        checked = 0
        for route in app.routes:
            path = getattr(route, "path", "")
            if not path.startswith(API_PREFIX + "/"):
                continue
            for method in sorted((route.methods or set()) - {"HEAD"}):
                concrete = _concrete(path)
                if setup_state.allowed(method, concrete[len(API_PREFIX):]):
                    continue
                response = client.request(method, concrete)
                assert response.status_code == 409, (method, concrete, response.text)
                assert response.json()["error"]["code"] == "SETUP_REQUIRED"
                checked += 1
        assert checked > 80
    finally:
        _close(service, client)


@pytest.mark.parametrize(("method", "path", "expected"), [
    ("GET", "/settings/providers/p1", True), ("POST", "/roles/import", True), ("POST", "/roles", True),
    ("POST", "/roles/star/activate", True), ("POST", "/roles/star/generation/steps/persona/generate", True),
    ("PUT", "/roles/star/notebook", True), ("GET", "/roles/star/assets/avatar", True),
    ("POST", f"/roles/{setup_state.SETUP_ROLE_ID}/activate", False),
    ("GET", "/roles/star/stickers", False), ("GET", "/roles/star/surfing", False),
    ("GET", "/roles/star/scope/wechatauto/world-state", False), ("GET", "/memory", False),
    ("GET", "/channels/wechatauto/status", False), ("POST", "/data-imports/preview", False),
    ("POST", "/config/backup/create", False), ("GET", "/contacts", False),
])
def test_allowlist(method, path, expected):
    assert setup_state.allowed(method, path) is expected
