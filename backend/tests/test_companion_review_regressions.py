from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import shutil
import threading
from urllib.error import HTTPError, URLError

import pytest

from app.api.v1.routes import companion
from stella.proactive import ShareEvent
from stella.providers import OpenAICompatibleProvider
from stella.roles import load_role_package
from test_companion_restoration_boundaries import desktop, fact, Provider


PARAMS = {"role_id": "shiroha", "scope_id": "desktop"}
IMPRESSION = "/api/v1/contacts/contact/impression"
MOOD = "/api/v1/roles/shiroha/scope/desktop/companion-mood"


@pytest.fixture
def desktop_data_dir(tmp_path, migrated_memory_database):
    # These cases exercise projections/provider errors, not first migration.
    # Copy only the empty schema/catalog; service and business state stay local.
    directory = tmp_path / "data"
    directory.mkdir()
    shutil.copyfile(migrated_memory_database("shiroha"), directory / "stella.sqlite3")
    return directory


def freeze(monkeypatch, now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz is None else now.astimezone(tz)
    monkeypatch.setattr(companion, "datetime", Clock)


def mature(monkeypatch, runtime):
    events = (ShareEvent(title="walk", details="沿海边走了一段", event_id="mature-walk",
        entry_id="walk-entry", share_value=0.6, mood_delta=0.1),)
    monkeypatch.setattr(runtime.life_event_source, "matured_events", lambda **kwargs: events)


def test_festival_world_and_mood_get_do_not_write_historical_plans(desktop, monkeypatch):
    client, service = desktop
    freeze(monkeypatch, datetime.fromisoformat("2026-10-09T15:00:00+08:00"))
    connection = service.runtime.store._ensure_open()
    before = connection.total_changes
    for path in ("/api/v1/roles/shiroha/scope/desktop/world-state", MOOD):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["day_key"] == "2026-10-09"
    assert connection.total_changes == before
    with service.runtime.store.transaction() as tx:
        assert tx.execute("SELECT COUNT(*) FROM world_day_plan").fetchone()[0] == 0


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_prior_mood_returns_safe_503_without_writes(desktop, monkeypatch, value):
    client, service = desktop
    runtime = service.runtime
    freeze(monkeypatch, datetime.fromisoformat("2026-11-13T08:00:00+08:00"))
    runtime.store.save_role_mood_daily(role_id="shiroha", day_key="2026-11-12", mood=0.2, components={})
    with runtime.store.transaction() as tx:
        tx.execute("UPDATE mood_role_daily SET mood=? WHERE role_id='shiroha'", (value,))
    before = runtime.store._ensure_open().total_changes
    response = client.get(MOOD)
    assert (response.status_code, response.json()["error"]["code"]) == (503, "SERVICE_UNAVAILABLE")
    assert runtime.store._ensure_open().total_changes == before


def test_large_optional_component_with_real_desktop_identity_remains_available(desktop, monkeypatch):
    client, service = desktop
    runtime = service.runtime
    freeze(monkeypatch, datetime.fromisoformat("2026-11-13T08:00:00+08:00"))
    mature(monkeypatch, runtime)
    provider = Provider()
    service.set_active_text_provider(provider, "configured", "fixture-provider")
    runtime.store.save_role_mood_daily(role_id="shiroha", day_key="2026-11-13", mood=0.2,
        components={"safe": 0.1, "too_large": 10 ** 400})
    before = runtime.store._ensure_open().total_changes
    response = client.get(MOOD)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["components"] == {"safe": 0.1}
    assert data["expression_status"] == "not_generated"
    assert runtime.store._ensure_open().total_changes == before
    assert provider.requests == []


@pytest.mark.parametrize("age,status", [(1, "pending"), (30, "pending"), (31, "pending"), (31.001, "failed"),
    (-1, "failed"), ("invalid", "failed"), ("naive", "failed")])
def test_pending_cache_lease_is_projected_without_writes(desktop, monkeypatch, age, status):
    client, service = desktop
    runtime = service.runtime
    now = datetime.fromisoformat("2026-11-13T08:00:00+08:00")
    freeze(monkeypatch, now)
    mature(monkeypatch, runtime)
    service.config = replace(service.config, mood_expression_timeout_seconds=1.5)
    provider = Provider()
    service.set_active_text_provider(provider, "configured", "fixture-provider")
    day = runtime.world.day_key_of(now)
    material, events = runtime.role_mood_inputs(now=now)
    projection = runtime.mood.role_daily_projection(day_key=day, material=material, world_events=events)
    identity = runtime.current_role_mood_expression_input(day_key=day, projection=projection, world_events=events)
    assert runtime.store.claim_role_mood_expression(identity)
    stamp = (now - timedelta(seconds=age)).isoformat() if isinstance(age, (int, float)) else (
        now.replace(tzinfo=None).isoformat() if age == "naive" else "invalid")
    with runtime.store.transaction() as tx:
        tx.execute("UPDATE mood_role_expressions SET updated_at=?", (stamp,))
    before = runtime.store._ensure_open().total_changes
    response = client.get(MOOD)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["expression_status"] == status
    assert response.json()["data"]["expression"] is None
    assert runtime.store._ensure_open().total_changes == before
    row = runtime.store.get_role_mood_expression(role_id="shiroha", day_key=day,
        fingerprint=identity.fingerprint, prompt_version=identity.prompt_version)
    assert row["status"] == "pending"
    assert provider.requests == [] and service._mood_expression_worker is None


class Response(BytesIO):
    status = 200


@pytest.mark.parametrize("failure,status,code", [
    ("timeout", 504, "UPSTREAM_TIMEOUT"), ("wrapped_timeout", 504, "UPSTREAM_TIMEOUT"),
    (401, 502, "UPSTREAM_UNAUTHORIZED"), (403, 502, "UPSTREAM_UNAUTHORIZED"),
    (429, 502, "UPSTREAM_RATE_LIMITED"), (500, 502, "UPSTREAM_SERVER_ERROR"),
    ("json", 502, "UPSTREAM_INVALID_RESPONSE"), ("choices", 502, "UPSTREAM_INVALID_RESPONSE"),
    ("empty", 502, "UPSTREAM_INVALID_RESPONSE"), ("truncated", 502, "UPSTREAM_INVALID_RESPONSE"),
    ("network", 502, "UPSTREAM_UNREACHABLE"),
])
def test_real_impression_adapter_errors_are_safe_and_preserve_cache(desktop, monkeypatch, failure, status, code):
    client, service = desktop
    fact(service.runtime)
    service.set_active_text_provider(Provider(), "working", "working")
    saved = client.post(IMPRESSION + "/refresh", params=PARAMS).json()["data"]
    before = service.runtime.store._ensure_open().total_changes
    def transport(request, *, timeout):
        if isinstance(failure, int):
            raise HTTPError(request.full_url, failure, "private-credential", {}, BytesIO(b"private-credential"))
        if failure == "timeout":
            raise TimeoutError("private-credential")
        if failure == "wrapped_timeout":
            raise URLError(TimeoutError("private-credential"))
        if failure == "network":
            raise URLError("private-credential")
        raw = {"json": b"private-credential", "choices": b"{}", "empty": b'{"choices":[{"message":{"content":""}}]}',
            "truncated": b'{"choices":[{"finish_reason":"length","message":{"content":"private-credential"}}]}' }[failure]
        return Response(raw)
    monkeypatch.setattr("stella.providers.urlopen", transport)
    provider = OpenAICompatibleProvider("https://fixture.invalid/v1", "private-credential", retry_attempts=0)
    service.set_active_text_provider(provider, "failing", "failing")
    response = client.post(IMPRESSION + "/refresh", params=PARAMS)
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert "private-credential" not in response.text
    cached = client.get(IMPRESSION, params=PARAMS).json()["data"]
    assert cached["impression"] == saved["impression"]
    assert cached["generated_at"] == saved["generated_at"]
    assert service.runtime.store._ensure_open().total_changes == before


def test_serialized_refresh_cannot_overwrite_new_evidence_with_old_output(desktop):
    client, service = desktop
    fact(service.runtime)
    old_entered, release_old, new_entered = threading.Event(), threading.Event(), threading.Event()
    class InterleavedProvider(Provider):
        def complete(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                old_entered.set()
                assert release_old.wait(5)
            else:
                new_entered.set()
            return "我记得她总会认真分享自己喜欢的事，也会把那些细节告诉我。" * 7
    provider = InterleavedProvider()
    service.set_active_text_provider(provider, "fixture", "fixture")
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(client.post, IMPRESSION + "/refresh", params=PARAMS)
        assert old_entered.wait(3)
        service.runtime.pipeline.remember_fact("她今天分享新的旅行细节", role_id="shiroha", scope_id="wechatauto",
            entity_ids=("contact",), subject="contact", predicate="new", object_value="旅行细节",
            valid_from="2026-11-13T09:00:00+08:00")
        new = pool.submit(client.post, IMPRESSION + "/refresh", params=PARAMS)
        try:
            assert not new_entered.wait(0.1)
        finally:
            release_old.set()
        old_response, new_response = old.result(timeout=5), new.result(timeout=5)
    assert old_response.status_code == new_response.status_code == 200
    old_data, new_data = old_response.json()["data"], new_response.json()["data"]
    assert old_data["stale"] is True and new_data["stale"] is False
    assert set(new_data["source_fact_ids"]) > set(old_data["source_fact_ids"])
    assert client.get(IMPRESSION, params=PARAMS).json()["data"] == new_data
    assert client.app.state._impression_refresh_locks == {}


def test_reloaded_same_id_persona_and_legacy_cache_are_stale_without_get_writes(desktop, tmp_path):
    client, service = desktop
    fact(service.runtime)
    provider = Provider()
    service.set_active_text_provider(provider, "fixture", "fixture")
    saved = client.post(IMPRESSION + "/refresh", params=PARAMS).json()["data"]
    assert saved["stale"] is False
    prompt = tmp_path / "new-prompt.txt"
    prompt.write_text("我是重新加载后的人格。", encoding="utf-8")
    changed = load_role_package("shiroha", override_path=prompt)
    assert changed.version == service.role_package.version
    service.role_package = changed
    service.config = replace(service.config, role_package=changed)
    service._refresh_mood_expression_binding()
    before = service.runtime.store._ensure_open().total_changes
    response = client.get(IMPRESSION, params=PARAMS).json()["data"]
    assert response["stale"] is True and response["impression"] == saved["impression"]
    assert service.runtime.store._ensure_open().total_changes == before and len(provider.requests) == 1
    refreshed = client.post(IMPRESSION + "/refresh", params=PARAMS).json()["data"]
    assert refreshed["stale"] is False
    assert "我是重新加载后的人格" in provider.requests[-1].messages[0]["content"]
    with service.runtime.store.transaction() as tx:
        row = tx.execute("SELECT payload_json FROM desktop_documents WHERE kind='contact_impression'").fetchone()
        legacy = json.loads(row[0])
        del legacy["persona_fingerprint"]
        tx.execute("UPDATE desktop_documents SET payload_json=? WHERE kind='contact_impression'", (json.dumps(legacy),))
    before = service.runtime.store._ensure_open().total_changes
    assert client.get(IMPRESSION, params=PARAMS).json()["data"]["stale"] is True
    assert service.runtime.store._ensure_open().total_changes == before and len(provider.requests) == 2
