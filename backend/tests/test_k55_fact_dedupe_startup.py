"""K55 through the API: the old English twins of user facts are folded once at startup.

Real API and Core on a temporary data directory; no model, no channel."""
from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from app import person_scope
from app.main import create_app
from app.sidecar_runtime import build_service
from stella import fact_dedupe_migration
from stella.memory.models import FactRecord, MemoryLayer, MemoryRecord, MemoryTier
from test_wechat_channel import API_KEY, _KEY

AT = "2026-11-30T08:00:00Z"


def _client(app):
    return TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY})


def _log_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def _started(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    return data, service


def _old_fact(runtime, memory_id, subject, predicate, obj, at=AT):
    role = runtime.config.role_id
    record = MemoryRecord(memory_id=memory_id, scope_id="wechatauto", content=f"{subject}{predicate}{obj}",
                          layer=MemoryLayer.SEMANTIC, tier=MemoryTier.WARM, source="test", entity_ids=("user",),
                          created_at=at, updated_at=at, valid_at=at, confidence=0.8, role_id=role,
                          provenance={"source_event_ids": [f"ev-{memory_id}"]})
    runtime.store.save_memory_with_fact(record, FactRecord(
        fact_id=f"fact_{memory_id}", memory_id=memory_id, subject=subject, predicate=predicate, object_value=obj,
        valid_from=at, confidence=0.8, provenance={"memory_id": memory_id}))


def _seed(runtime):
    _old_fact(runtime, "promoted_chicken", "用户", "喜欢", "烤鸡腿")
    _old_fact(runtime, "mem_chicken", "user", "likes", "烤鸡腿", at="2026-11-30T08:00:11Z")
    _old_fact(runtime, "promoted_rice", "用户", "想吃", "Stella 做的炒饭")
    _old_fact(runtime, "mem_rice", "user", "likes", "Stella 做的炒饭", at="2026-11-30T08:00:11Z")
    _old_fact(runtime, "promoted_city", "用户", "住在", "杭州")


def _facts(client):
    response = client.get("/api/v1/contacts/user/facts", params={"scope_id": "wechatauto", "role_id": "shiroha",
                                                                 "pageSize": 100})
    assert response.status_code == 200, response.text
    return response.json()["data"]["items"]


def test_startup_folds_the_english_twins_once_with_a_backup(tmp_path):
    data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        _seed(runtime)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            assert client.get("/api/v1/system/state").json()["data"]["data_upgrade"]["state"] == "ok"
            done = _log_items(app, "fact_dedupe_completed")
            assert done and done[-1]["detail"] == {"merged": 2, "relabeled": 0}
            assert "烤鸡腿" not in json.dumps(done, ensure_ascii=False)  # counts only
            items = _facts(client)
            assert len(items) == 3 and {item["subject"] for item in items} == {"用户"}
            assert not any(item["predicate"] == "likes" for item in items)
        assert (data / person_scope.UPGRADE_BACKUP_DIR / fact_dedupe_migration.BACKUP_NAME).is_file()
        count = len(_log_items(app, "fact_dedupe_completed"))
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app):
            assert len(_log_items(app, "fact_dedupe_completed")) == count  # done: nothing again
    finally:
        runtime.close()


def test_a_failed_dedupe_stops_like_d24(tmp_path, monkeypatch):
    _data, service = _started(tmp_path)
    runtime = service.runtime
    try:
        _seed(runtime)

        def broken(conn, **_kwargs):
            raise RuntimeError("injected")
        monkeypatch.setattr(fact_dedupe_migration, "dedupe", broken)
        app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=_KEY, channel_autostart=False)
        with _client(app) as client:
            state = client.get("/api/v1/system/state").json()["data"]["data_upgrade"]
            assert state["state"] == "failed" and state["migration"] == fact_dedupe_migration.VERSION
            failed = _log_items(app, "fact_dedupe_failed")
            assert failed and failed[-1]["detail"]["step"] == "transaction"
        # Nothing changed: the transaction never ran.
        assert len(runtime.store.list_facts()) == 5
    finally:
        runtime.close()
