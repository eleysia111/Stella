from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import asyncio
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient as _TestClient
from fastapi import HTTPException
import pytest

from app.main import create_app
from app.sidecar_runtime import build_service
from app.errors import normalize_error_details
from app.companion_context import stable_runtime_request
from app.api.v1.routes import companion as companion_routes
from stella.proactive import ShareEvent
from stella.runtime import StellaConfig, StellaRuntime
from test_role_switch_coordinator import _package, _wait_job


@pytest.fixture
def desktop_data_dir(tmp_path):
    # Lifecycle and cold-start tests in this module still begin with no DB.
    return tmp_path / "data"


@pytest.fixture
def desktop(desktop_data_dir):
    service = build_service(desktop_data_dir)
    key = "companion-boundaries-" + "x" * 40
    app = create_app(stella_service=service, api_key=key)
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": key}) as client:
        client.portal.call(service.start)
        try:
            yield client, service
        finally:
            client.portal.call(service.stop)
            service.runtime.close()


class Provider:
    def __init__(self, *, blocked=False, fail=False):
        self.requests = []
        self.blocked, self.fail = blocked, fail
        self.entered, self.release = threading.Event(), threading.Event()

    def complete(self, request):
        self.requests.append(request)
        self.entered.set()
        if self.blocked:
            assert self.release.wait(5)
        if self.fail:
            raise RuntimeError("private provider credential must never escape")
        return "我记得她总会认真分享自己喜欢的事，也会把那些细节告诉我。" * 7


def fact(runtime, role="shiroha", scope="wechatauto"):  # D24: Core writes the person scope only
    runtime.pipeline.remember_fact("她分享了喜欢的细节", scope_id=scope,
        role_id=role, entity_ids=("contact",), subject="contact", predicate="shares",
        object_value="喜欢的细节", valid_from="2026-11-13T08:00:00+08:00")


def test_five_routes_auth_pair_empty_state_and_zero_get_writes(desktop):
    client, service = desktop
    runtime = service.runtime
    assert service._mood_expression_worker is None
    assert service.config.mood_expression_enabled is False
    provider = Provider()
    service.set_active_text_provider(provider, "model-a", "provider-a")
    before = runtime.store._ensure_open().total_changes
    paths = [f"/api/v1/roles/shiroha/scope/desktop/{suffix}" for suffix in
             ("world-state", "companion-mood", "companion-bonding")]
    for path in paths:
        assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(path.replace("/desktop/", "/unbound/")).json()["error"]["code"] == "ROLE_SCOPE_UNBOUND"
    assert client.get(paths[0]).status_code == 200
    assert client.get(paths[1]).status_code == 200
    bonding = client.get(paths[2])
    assert bonding.status_code == 404 and bonding.json()["error"]["code"] == "BONDING_NOT_AVAILABLE"
    params = {"role_id": "shiroha", "scope_id": "desktop"}
    for method, path in [("GET", "/api/v1/contacts/none/impression"),
                         ("POST", "/api/v1/contacts/none/impression/refresh")]:
        assert client.request(method, path, params=params, headers={"X-API-Key": "wrong"}).status_code == 401
        response = client.request(method, path, params=params)
        assert response.status_code == 200
        assert response.json()["data"]["reason"] == "insufficient_facts"
    assert runtime.store._ensure_open().total_changes == before
    assert provider.requests == []


def test_desktop_reads_valid_expression_cache_without_creating_a_worker(desktop, monkeypatch):
    client, service = desktop
    runtime = service.runtime
    now = datetime(2026, 11, 13, 15, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)

    class ExpressionProvider(Provider):
        def complete(self, request):
            self.requests.append(request)
            return "今天沿着海边走了一段，我觉得很平静。"

    monkeypatch.setattr(companion_routes, "datetime", FrozenDateTime)
    events = (ShareEvent(title="walk", details="沿着海边走了一段", event_id="today-walk",
        share_value=0.6, mood_delta=0.12, entry_id="today-walk-entry"),)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)
    assert runtime._mood_expression_profile["provider_configured"] is False
    provider = ExpressionProvider()
    service.set_active_text_provider(provider, "cached-model", "cached-provider")
    # A separate normal Core runtime produces the cache. The desktop runtime
    # never creates a worker, including when the provider binding changes.
    with StellaRuntime(StellaConfig(data_dir=runtime.data_dir, role_id="shiroha",
            world_role_id="shiroha", role_package=service.role_package)) as generator:
        monkeypatch.setattr(generator.life_event_source, "matured_events", lambda **kwargs: events)
        worker = generator.create_role_mood_expression_worker(service.provider,
            model="cached-model", role_package=service.role_package)
        assert worker.process_once(now=now)["status"] == "ready"
    assert len(provider.requests) == 1
    before = runtime.store._ensure_open().total_changes
    path = "/api/v1/roles/shiroha/scope/desktop/companion-mood"
    cached = client.get(path).json()["data"]
    assert cached["expression_status"] == "ready"
    assert cached["expression"]["source_event_ids"] == ["today-walk"]
    service.set_active_text_provider(provider, "changed-model", "cached-provider")
    changed = client.get(path).json()["data"]
    assert changed["expression_status"] == "not_generated" and changed["expression"] is None
    service.set_active_text_provider(provider, "cached-model", "cached-provider")
    assert client.get(path).json()["data"]["expression"] == cached["expression"]
    service.clear_active_text_provider()
    assert client.get(path).json()["data"]["expression_status"] == "not_generated"
    assert service._mood_expression_worker is None
    assert len(provider.requests) == 1
    assert runtime.store._ensure_open().total_changes == before


def test_impression_pins_provider_and_runtime_across_actual_role_switch(desktop):
    client, service = desktop
    old_runtime = service.runtime
    fact(old_runtime)
    old_runtime.store.register_role_scope(role_id="shiroha", scope_id="other")
    imported = client.post("/api/v1/roles/import", content=_package("star"),
                           headers={"Content-Type": "application/zip"})
    assert imported.status_code == 201, imported.text
    first, second = Provider(blocked=True), Provider()
    service.set_active_text_provider(first, "first-model", "first-provider")
    params = {"role_id": "shiroha", "scope_id": "desktop"}
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.post, "/api/v1/contacts/contact/impression/refresh", params=params)
        assert first.entered.wait(3)
        service.set_active_text_provider(second, "second-model", "second-provider")
        blocked = client.post("/api/v1/roles/star/activate")
        assert blocked.status_code == 409
        assert blocked.json()["error"]["code"] == "RESTART_IN_PROGRESS"
        assert client.get("/healthz").status_code == 200
        # A long refresh pins the runtime but must not block normal parallel
        # page reads from joining its read lease.
        paths = ["/api/v1/roles/shiroha/scope/desktop/world-state",
                 "/api/v1/roles/shiroha/scope/desktop/companion-mood",
                 "/api/v1/contacts/contact/impression?role_id=shiroha&scope_id=desktop"]
        readers = [pool.submit(client.get, path) for path in paths]
        for reader in readers:
            assert reader.result(timeout=3).status_code == 200
        assert service._lifecycle_lock.locked()
        first.release.set()
        response = pending.result(timeout=5)
    assert response.status_code == 200, response.text
    cached = response.json()["data"]
    assert cached["model"] == first.requests[0].model == "first-model"
    assert "白羽" in first.requests[0].messages[0]["content"]
    assert cached["generated_at"].endswith("+08:00")
    assert second.requests == []
    assert client.get("/api/v1/contacts/contact/impression", params={**params, "scope_id": "other"}).json()["data"]["impression"] is None
    service.set_active_text_provider(Provider(fail=True), "broken-model", "broken-provider")
    failed = client.post("/api/v1/contacts/contact/impression/refresh", params=params)
    assert failed.status_code == 502 and failed.json()["error"]["code"] == "UPSTREAM_UNREACHABLE"
    assert "credential" not in failed.text
    assert client.get("/api/v1/contacts/contact/impression", params=params).json()["data"]["impression"] == cached["impression"]
    service.set_active_text_provider(second, "second-model", "second-provider")
    activated = client.post("/api/v1/roles/star/activate")
    assert activated.status_code == 202, activated.text
    assert _wait_job(client, activated.json()["data"]["job_id"])["status"] == "succeeded"
    assert service.runtime is not old_runtime
    assert service.runtime.config.role_id == "star"
    assert service._mood_expression_worker is None
    profile = service.runtime._mood_expression_profile
    assert profile["role_package"].role_id == "star"
    assert profile["model"] == "second-model"
    assert profile["provider_id"] == "second-provider"
    assert client.get("/api/v1/roles/shiroha/scope/desktop/world-state").json()["error"]["code"] == "WORLD_NOT_CONFIGURED"
    assert client.get("/api/v1/roles/star/scope/desktop/world-state").json()["error"]["code"] == "WORLD_NOT_CONFIGURED"
    fact(service.runtime, role="star")
    refreshed = client.post("/api/v1/contacts/contact/impression/refresh", params={**params, "role_id": "star"})
    assert refreshed.status_code == 200, refreshed.text
    assert second.requests[0].model == "second-model"
    assert "我是星见" in second.requests[0].messages[0]["content"]
    assert "白羽" not in second.requests[0].messages[0]["content"]
    assert set(refreshed.json()["data"]["source_fact_ids"]).isdisjoint(cached["source_fact_ids"])
    assert client.get("/api/v1/contacts/contact/impression", params=params).json()["data"]["impression"] == cached["impression"]


@pytest.mark.parametrize("value", ["2026-02-30", "secret/2026-11-13", "20261113", "2026-11-13T10:00:00", 20261113, True, None, []])
def test_day_mismatch_details_only_expose_canonical_dates(value):
    assert normalize_error_details({"current_day_key": value}) == {}
    assert normalize_error_details({"current_day_key": "2026-11-13"}) == {"current_day_key": "2026-11-13"}


def test_companion_request_does_not_join_reload_drain_while_waiting_for_its_lock(desktop):
    client, service = desktop
    client.portal.call(service._lifecycle_lock.acquire)
    try:
        response = client.get("/api/v1/roles/shiroha/scope/desktop/companion-mood")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert client.get("/healthz").status_code == 200
    finally:
        client.portal.call(service._lifecycle_lock.release)


def test_repeated_cancellation_does_not_release_runtime_before_request_finishes():
    async def scenario():
        lock, entered, release = asyncio.Lock(), asyncio.Event(), asyncio.Event()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            stella_service=SimpleNamespace(_lifecycle_lock=lock))))

        @stable_runtime_request
        async def handler(request):
            entered.set()
            await release.wait()

        task = asyncio.create_task(handler(request=request))
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert lock.locked() and not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not lock.locked()

    asyncio.run(scenario())


def test_queued_writer_handoff_does_not_put_new_reader_in_maintenance_deadlock():
    async def scenario():
        lock, drained = asyncio.Lock(), asyncio.Event()
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            stella_service=SimpleNamespace(_lifecycle_lock=lock))))

        @stable_runtime_request
        async def handler(request):
            raise AssertionError("reader must not enter a writer's drain window")

        await lock.acquire()

        async def writer():
            async with lock:
                await drained.wait()

        writing = asyncio.create_task(writer())
        await asyncio.sleep(0)  # Writer is now queued on the held lock.
        lock.release()
        assert not lock.locked()  # Writer's wakeup has not run yet.
        try:
            with pytest.raises(HTTPException) as error:
                await asyncio.wait_for(handler(request=request), timeout=0.3)
            assert error.value.status_code == 503
        finally:
            drained.set()
            await writing
        assert not lock.locked()

    asyncio.run(scenario())
