"""K43 through the API: old duplicate episodes rewritten at startup; turn events hidden by default.

Real API and Core on a temporary data directory; no model, no channel."""
from __future__ import annotations

import asyncio
import time
import json
import sqlite3

from fastapi.testclient import TestClient

from app import person_scope
from app.data_import import stage_person_scope
from app.main import create_app
from app.sidecar_runtime import build_service
from stella import episode_rebuild
from stella.memory.consolidation import ConsolidationConfig, ConsolidationWorker
from stella.memory.models import MemoryLayer
from test_wechat_channel import API_KEY, FRIEND, _KEY

COLD = "我这里快冷成北极了"


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def _old_episode(runtime):
    """What v1.1.8 left behind: per-message events, the whole-turn event and one episode of all of them."""
    role = runtime.config.role_id
    for second, (key, text) in enumerate((("m1", COLD), ("m2", "[对方发来一个表情]"), ("m3", "你那边呢"),
                      ("turn:k43", f"{COLD}\n[对方发来一个表情]\n你那边呢"))):
        runtime.pipeline.ingest_event(text, scope_id="wechatauto", entity_ids=(FRIEND,), role_id=role,
                                      source="user_message", event_id=key, idempotency_key=f"source-event:{key}",
                                      occurred_at=f"2026-12-03T09:31:0{second}+00:00")
        time.sleep(0.005)  # created_at orders an episode's sources
    ConsolidationWorker(runtime.pipeline, config=ConsolidationConfig(min_age_seconds=0)).process_once(
        now="2099-01-01T00:00:00Z")
    episode = next(item for item in runtime.store.list(scope_id="wechatauto", role_id=role)
                   if item.layer is MemoryLayer.EPISODIC)
    assert episode.content.count(COLD) == 2
    return episode


def _started(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    return data, service


def test_startup_rewrites_old_episodes_once_with_a_backup(tmp_path):
    data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        episode = _old_episode(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            done = _log_items(app, "episode_rebuild_completed")
            assert done and done[-1]["detail"] == {"rebuilt": 1, "skipped": 0, "unchanged": 0}
            assert COLD not in json.dumps(done, ensure_ascii=False)  # counts only
            episodes = client.get("/api/v1/memory/episodes", params={"scope_id": "wechatauto",
                                                                     "role_id": "shiroha"}).json()["data"]["items"]
            assert [item["summary"] for item in episodes] == [f"{COLD}；你那边呢"]
        assert (data / person_scope.UPGRADE_BACKUP_DIR / episode_rebuild.BACKUP_NAME).is_file()
        assert runtime.store.get(episode.memory_id).metadata["consolidation"]["narrative_status"] == "pending"
        count = len(_log_items(app, "episode_rebuild_completed"))
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app):
            assert len(_log_items(app, "episode_rebuild_completed")) == count  # done: nothing again
    finally:
        runtime.close()


def test_a_failed_rebuild_stops_like_d24(tmp_path, monkeypatch):
    _data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        _old_episode(runtime)

        def broken(conn, **_kwargs):
            raise RuntimeError("injected")
        monkeypatch.setattr(episode_rebuild, "rebuild", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == episode_rebuild.VERSION
            assert client.get("/api/v1/memory?role_id=shiroha").status_code == 503
            failed = _log_items(app, "episode_rebuild_failed")
            assert failed and failed[-1]["detail"]["step"] == "transaction"
    finally:
        runtime.close()


def test_memory_list_hides_retired_turn_events_unless_the_event_layer_is_asked_for(tmp_path):
    _data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        _old_episode(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            def page(**params):
                response = client.get("/api/v1/memory", params={"scope_id": "wechatauto", "role_id": "shiroha",
                                                                "pageSize": 100, **params})
                assert response.status_code == 200, response.text
                data = response.json()["data"]
                assert data["total"] == len(data["items"])
                return [item["content"] for item in data["items"]]
            default = page()
            assert f"{COLD}\n[对方发来一个表情]\n你那边呢" not in default
            events = page(layers=["event"])
            assert f"{COLD}\n[对方发来一个表情]\n你那边呢" in events and len(events) == 4
            assert page(layers=["episodic"]) == [f"{COLD}；你那边呢"]
            assert len(page(layers=["event", "episodic"])) == 5
            assert client.get("/api/v1/memory", params={"scope_id": "wechatauto", "role_id": "shiroha",
                                                        "layers": "nope"}).status_code == 422
    finally:
        runtime.close()


def test_import_staging_rewrites_old_episodes_like_the_startup_migration(tmp_path):
    _data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        episode = _old_episode(runtime)
        source = sqlite3.connect(str(runtime.store.path))
        staged, _mapping = stage_person_scope(source, {"wechatauto": "wechatauto"})
        content = staged.execute("SELECT content FROM memories WHERE memory_id=?", (episode.memory_id,)).fetchone()[0]
        assert content == f"{COLD}；你那边呢"
        staged.close()
        source.close()
    finally:
        runtime.close()
