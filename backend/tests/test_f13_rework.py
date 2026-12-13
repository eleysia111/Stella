"""F13 E1–E8: temporary stores, finite streams, no external transports."""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as _TestClient

from app.api.v1.routes import diagnostics
from app.diagnostic_index import MAX_PUBLIC_ID, index_for
from app.role_registry import RoleRegistryStore
from app.runtime_logs import RuntimeLogBuffer, _SAFE_EVENT_NAMES
from test_desktop_api import Runtime, baseline_runtime_database, runtime, make_app, read_sse_events
from test_role_registry_api import setup
from test_role_drafts import create, persona, avatar


@pytest.fixture
def client(runtime):
    app = make_app(runtime)
    app.state.runtime_log_buffer = RuntimeLogBuffer()
    with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": app.state.api_key}) as value:
        yield value


def append(buffer, *, level=logging.INFO, created=1_800_000_000, message="memory_search_failed", **detail):
    record = logging.LogRecord("stella.memory", level, "secret.py", 1, message, (), None)
    record.created = created
    record.__dict__.update(detail)
    buffer.append_record(record)


def page(client, **params):
    response = client.get("/api/v1/diagnostics/logs", params={"pageSize": 100, **params})
    assert response.status_code == 200, response.text
    return response.json()["data"]


def stream_events(runtime, buffer, cursor, count, **filters):
    request = SimpleNamespace(is_disconnected=lambda: asyncio.sleep(0, result=False))
    stream = diagnostics._log_stream(request, runtime, cursor, buffer, **filters)
    return asyncio.run(read_sse_events(stream, count, timeout=2))


def event_payload(event):
    return json.loads(next(line[6:] for line in event.splitlines() if line.startswith("data: ")))


def test_dense_mixed_ids_are_js_safe_stable_across_filters_export_and_api_rebuild(client, runtime):
    logs = client.app.state.runtime_log_buffer
    for number in range(65):
        append(logs, count=number, content="PRIVATE_BODY")
    for number in range(33):
        runtime.store.audit("memory_search", "PRIVATE_SUBJECT", {"count": number, "token": "PRIVATE_TOKEN"})
    items = page(client)["items"]
    ids = [item["id"] for item in items]
    assert len(items) == len(set(ids)) == len(set(float(value) for value in ids)) == 98
    assert all(type(value) is int and 1 <= value <= MAX_PUBLIC_ID for value in ids)
    assert ids == sorted(ids, reverse=True)
    assert "PRIVATE" not in json.dumps(items)
    for source in ("audit", "runtime"):
        assert page(client, source=source)["items"] == [item for item in items if item["stream"] == source]
    for source in (None, "all", "audit", "runtime"):
        exported = client.get("/api/v1/diagnostics/export", params={} if source is None else {"source": source})
        assert exported.status_code == 200 and "stella-diagnostics.json" in exported.headers["content-disposition"]
        assert exported.json()["data"]["items"] == [item for item in items if source in (None, "all", item["stream"])]
    rebuilt = make_app(runtime)
    rebuilt.state.runtime_log_buffer = logs
    with _TestClient(rebuilt, base_url="http://127.0.0.1", headers={"X-API-Key": rebuilt.state.api_key}) as other:
        assert page(other)["items"] == items
    append(logs, created=1_000_000_000)
    latest = page(client)["items"][0]
    assert latest["id"] > ids[0]
    assert latest["occurred_at"] == datetime.fromtimestamp(1_000_000_000, diagnostics.SHANGHAI_TZ).isoformat(timespec="milliseconds")


def test_combined_initial_twenty_then_numeric_resume_over_fifty_and_concurrent_history(client, runtime, monkeypatch):
    monkeypatch.setattr(diagnostics, "STREAM_POLL_SECONDS", 0.001)
    logs = client.app.state.runtime_log_buffer
    for number in range(40):
        append(logs, count=number)
        runtime.store.audit("memory_upsert", "private", {"count": number})
    history = page(client)["items"]
    initial = stream_events(runtime, logs, None, 20)
    assert [event_payload(event) for event in initial] == list(reversed(history[:20]))
    assert all("retry:" not in event for event in initial)
    cursor = history[0]["id"]
    for number in range(45):
        append(logs, count=100 + number)
        runtime.store.audit("memory_upsert", "private", {"count": 100 + number})
    resumed = stream_events(runtime, logs, str(cursor), 90)
    resumed_ids = [event_payload(event)["id"] for event in resumed]
    assert resumed_ids == sorted(set(resumed_ids)) and min(resumed_ids) > cursor
    assert all(event.startswith(f"id: {event_payload(event)['id']}\n") for event in resumed)
    anchor = history[19]["id"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(lambda: [append(logs) for _ in range(20)])
        older = page(client, before_id=anchor)["items"]
        pending.result(timeout=5)
    assert older == history[20:]
    assert page(client, before_id=anchor)["items"] == older


def test_filtered_sse_advances_past_unmatched_batches(client, runtime, monkeypatch):
    monkeypatch.setattr(diagnostics, "STREAM_POLL_SECONDS", 0.001)
    logs = client.app.state.runtime_log_buffer
    for _ in range(70):
        append(logs, level=logging.WARNING)
    append(logs, level=logging.ERROR, message="stella_inbound_failed")
    runtime.store.audit("memory_search", "private", {})
    event = stream_events(runtime, logs, 0, 1, levels=["error"], q="inbound")[0]
    assert event_payload(event)["message"] == "stella_inbound_failed"
    info = page(client, level="info")["items"]
    assert info == []  # The info audit row is excluded whenever a level is set.
    multi = page(client, level="warn,error")["items"]
    assert len(multi) == 71 and {item["level"] for item in multi} == {"warn", "error"}


def test_audit_timezone_action_invalid_time_and_redaction_match_every_reader(client, runtime):
    sources = ["2026-01-02T00:00:00Z", "2026-01-01T17:00:00-07:00", "2026-01-02T05:30:00+05:30"]
    with runtime.store.transaction() as tx:
        for value in sources:
            tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                       (value, "PRIVATE_ACTION", "PRIVATE_SUBJECT", '{"count":2,"body":"PRIVATE_BODY"}'))
        tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                   ("bad-time", "memory_search", "private", '{}'))
    items = page(client, source="audit")["items"]
    assert len(items) == 3
    assert all(item["occurred_at"] == "2026-01-02T08:00:00+08:00" for item in items)
    assert all(item["action"] == item["message"] == "redacted" and item["detail"] == {"count": 2} for item in items)
    assert "PRIVATE" not in json.dumps(items)
    export = client.get("/api/v1/diagnostics/export", params={"source": "all", "from": sources[0], "to": sources[1]})
    assert export.json()["data"]["items"] == items
    initial = stream_events(runtime, client.app.state.runtime_log_buffer, None, 3, source="audit")
    assert [event_payload(event) for event in initial] == list(reversed(items))
    assert page(client, q="redacted")["items"] == items
    assert page(client, q="audit")["items"] == items


INVALID_PARAMETERS = [
    ("logs", {"page": 0}, "page"), ("logs", {"pageSize": 101}, "pageSize"),
    ("logs", {"page": "invalid"}, "page"), ("logs", {"source": "all"}, "source"),
    ("logs", {"q": "x" * 201}, "q"), ("logs", {"level": "info,bad"}, "level"),
    ("logs", {"level": "warn,"}, "level"), ("logs", {"source": "audit", "level": "info"}, "level"),
    ("logs/stream", {"source": "audit", "level": "warn,error"}, "level"),
    ("logs/stream", {"source": "unknown"}, "source"),
    ("logs/stream", {"q": "x" * 201}, "q"),
    ("logs/stream", {"after_id": "audit=0;runtime=0"}, "after_id"),
    ("logs/stream", {"after_id": str(MAX_PUBLIC_ID + 1)}, "after_id"),
    ("logs/stream", {"after_id": "-1"}, "after_id"),
    ("logs/stream", {"after_id": "1.5"}, "after_id"),
    ("logs", {"before_id": str(MAX_PUBLIC_ID + 1)}, "before_id"),
    ("logs", {"before_id": "x" * 65}, "before_id"),
    ("logs", {"before_id": "-1"}, "before_id"),
    ("export", {"source": "unknown"}, "source"), ("export", {"format": "zip"}, "format"),
    ("export", {"limit": 0}, "limit"), ("export", {"offset": -1}, "offset"),
    ("export", {"from": "2026-01-02"}, "from"), ("export", {"to": "bad"}, "to"),
    ("export", {"from": "x" * 65}, "from"),
    ("export", {"from": "0001-01-01T00:00:00+08:00"}, "from"),
    ("export", {"to": "9999-12-31T23:59:59-08:00"}, "to"),
    ("export", {"from": "2026-01-03T00:00:00Z", "to": "2026-01-02T00:00:00Z"}, "from"),
    ("export", {"from": "2026-01-02x00:00:00+08:00"}, "from"),
    ("export", {"to": "2026-01-02T00:00:00+08:00:01"}, "to"),
    ("export", {"from": "2026-01-02T00:00:00+08:60"}, "from"),
    ("export", {"to": "2026-01-02T00:00:00+08:60"}, "to"),
    ("export", {"from": "2026-01-02T00:00:00+08:99"}, "from"),
    ("export", {"to": "2026-01-02T00:00:00+08:99"}, "to"),
    ("export", {"from": "2026-01-02T00:00:00+24:00"}, "from"),
    ("export", {"to": "2026-01-02T00:00:00-24:00"}, "to"),
]


def test_invalid_diagnostic_parameters_name_exact_field(client):
    # All rows are read-only invalid requests; reuse one temporary app/database.
    for endpoint, params, field in INVALID_PARAMETERS:
        response = client.get("/api/v1/diagnostics/" + endpoint, params=params)
        assert response.status_code == 422, (endpoint, params, response.text)
        error = response.json()["error"]
        assert error["code"] == "INVALID_INPUT" and error["details"]["field"] == field
        assert response.json()["meta"]["timestamp"].endswith("+08:00")


def test_last_event_id_validation_preserves_header_name(client):
    for value in ["audit=0;runtime=0", "-1", "1.1", str(MAX_PUBLIC_ID + 1), "", "9" * 100]:
        response = client.get("/api/v1/diagnostics/logs/stream", headers={"Last-Event-ID": value})
        assert response.status_code == 422, (value, response.text)
        assert response.json()["error"]["details"]["field"] == "Last-Event-ID"


def test_last_event_id_cors_preflight(client):
    response = client.options("/api/v1/diagnostics/logs/stream", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Last-Event-ID,X-API-Key",
    })
    assert response.status_code == 200
    assert "last-event-id" in response.headers["access-control-allow-headers"].lower()


def test_persistent_sequence_survives_business_restore_and_runtime_restart(runtime, tmp_path):
    logs = RuntimeLogBuffer()
    runtime.store.audit("memory_search", "original", {"count": 1})
    first = diagnostics.diagnostic_logs(runtime, logs, 100, 0)["items"][0]
    backup = tmp_path / "business-backup.sqlite3"
    with sqlite3.connect(backup) as snapshot:
        runtime.store._ensure_open().backup(snapshot)
    append(logs)
    runtime.store.audit("memory_upsert", "will-rollback", {"count": 2})
    previous = diagnostics.diagnostic_logs(runtime, logs, 100, 0)["items"]
    watermark = previous[0]["id"]
    index = index_for(runtime)
    assert index.connection is None  # No Windows file handle survives a read.
    assert index._runtime_items == {}  # The index does not retain a second ring of bodies.
    sidecar = Path(index.path)
    renamed = sidecar.with_suffix(".renamed")
    sidecar.rename(renamed)
    renamed.rename(sidecar)
    runtime.store.close()
    shutil.copyfile(backup, runtime.store.path)
    replacement = Runtime(runtime.store.path)
    try:
        fresh_logs = RuntimeLogBuffer()
        assert diagnostics.diagnostic_logs(replacement, fresh_logs, 100, 0)["items"] == [first]
        replacement.store.audit("event_commit", "reused-raw-id", {"count": 3})
        append(fresh_logs)
        current = diagnostics.diagnostic_logs(replacement, fresh_logs, 100, 0)["items"]
        assert min(item["id"] for item in current if item != first) > watermark
        assert first in current and not any(item.get("action") == "memory_upsert" for item in current)
        events = stream_events(replacement, fresh_logs, first["id"], 4)
        gaps = [event_payload(event) for event in events if "event: gap" in event]
        assert {gap["reason"] for gap in gaps} == {"audit_reset", "runtime_restart"}
        index = index_for(replacement)
        with index.session():
            assert index.connection.execute("SELECT COUNT(*) FROM diagnostic_entries WHERE stream='runtime' AND payload IS NOT NULL").fetchone()[0] == 0
        assert index.connection is None
    finally:
        replacement.store.close()


def test_mutations_are_detected_but_idle_and_unrelated_writes_do_not_scan_history(runtime):
    logs = RuntimeLogBuffer()
    for number in range(2001):
        runtime.store.audit("memory_search", "private", {"count": number})
    initial = diagnostics.diagnostic_logs(runtime, logs, 3000, 0)["items"]
    queries = []
    runtime.store._ensure_open().set_trace_callback(queries.append)
    try:
        diagnostics._stream_batch(runtime, logs, initial[0]["id"])
        with runtime.store.transaction() as tx:
            tx.execute("CREATE TABLE unrelated (value INTEGER)")
            tx.execute("INSERT INTO unrelated VALUES (1)")
        diagnostics._stream_batch(runtime, logs, initial[0]["id"])
        with sqlite3.connect(runtime.store.path) as external:
            external.execute("INSERT INTO unrelated VALUES (2)")
        diagnostics._stream_batch(runtime, logs, initial[0]["id"])
        assert not any("FROM audit_log" in query for query in queries)
        queries.clear()
        runtime.store.audit("memory_upsert", "new", {})
        latest = diagnostics.diagnostic_logs(runtime, logs, 1, 0)["items"][0]
        reads = [query for query in queries if "FROM audit_log" in query]
        assert len(reads) == 1 and "WHERE audit_id>2001" in reads[0] and "LIMIT 500" in reads[0]
        with runtime.store.transaction() as tx:
            tx.execute("DELETE FROM audit_log WHERE audit_id=1")
            tx.execute("UPDATE audit_log SET action='event_commit' WHERE audit_id=2")
        changed = diagnostics.diagnostic_logs(runtime, logs, 3000, 0)["items"]
        assert len(changed) == 2001 and changed[0]["id"] > latest["id"]
        assert not {initial[-1]["id"], initial[-2]["id"]} & {item["id"] for item in changed}
        # Persistent API triggers also observe another connection's audit edits.
        with sqlite3.connect(runtime.store.path) as external:
            external.execute("UPDATE audit_log SET action='memory_invalidate' WHERE audit_id=3")
        external_items = diagnostics.diagnostic_logs(runtime, logs, 3000, 0)["items"]
        assert external_items[0]["action"] == "memory_invalidate"
        assert external_items[0]["id"] > changed[0]["id"]
    finally:
        runtime.store._ensure_open().set_trace_callback(None)


def test_memory_store_has_no_disk_index_and_public_sequence_exhaustion_is_explicit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    value = Runtime(":memory:")
    try:
        logs = RuntimeLogBuffer(capacity=2)
        append(logs)
        assert diagnostics.diagnostic_logs(value, logs, 10, 0)["items"][0]["id"] == 1
        assert list(tmp_path.iterdir()) == []
        index = index_for(value)
        with index.session(), index.connection:
            assert index.connection.execute("PRAGMA temp_store").fetchone()[0] == 2
            index._set_meta("highwater", MAX_PUBLIC_ID)
        append(logs)
        with pytest.raises(diagnostics.HTTPException) as error:
            diagnostics.diagnostic_logs(value, logs, 10, 0)
        assert error.value.status_code == 503
    finally:
        value.store.close()


def test_index_unavailable_returns_503_before_stream_headers(client, runtime):
    path = Path(runtime.store.path)
    (path.parent / f".{path.name}.diagnostic-index.sqlite3").mkdir()
    for route in ["logs", "export", "logs/stream"]:
        response = client.get("/api/v1/diagnostics/" + route)
        assert response.status_code == 503, (route, response.text)
        assert response.headers["content-type"].startswith("application/json")
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


def test_event_name_contract_matches_the_entire_redaction_allowlist():
    text = (Path(__file__).resolve().parents[2] / "docs/DIAGNOSTICS-LOGS-CONTRACT.md").read_text(encoding="utf-8")
    names = text.split("<!-- runtime-event-names:start -->", 1)[1].split("<!-- runtime-event-names:end -->", 1)[0]
    documented = {line.strip("- `") for line in names.splitlines() if line.startswith("- `")}
    assert documented == _SAFE_EVENT_NAMES | {"runtime_event_redacted"}


def test_initialized_index_connection_and_corrupt_metadata_fail_as_503(client, runtime, monkeypatch):
    import app.diagnostic_index as index_module

    runtime.store.audit("memory_search", "private", {})
    assert len(page(client)["items"]) == 1
    index = index_for(runtime)

    def assert_unavailable():
        for route in ("logs", "export", "logs/stream"):
            response = client.get("/api/v1/diagnostics/" + route)
            assert response.status_code == 503, (route, response.text)
            assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"

    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic index unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(index_module.sqlite3, "connect", fail_connect)
        assert_unavailable()
    with sqlite3.connect(index.path) as connection:
        payload = connection.execute("SELECT payload FROM diagnostic_entries WHERE stream='audit'").fetchone()[0]
        connection.execute("UPDATE diagnostic_entries SET payload='broken-json' WHERE stream='audit'")
    assert_unavailable()
    with sqlite3.connect(index.path) as connection:
        connection.execute("UPDATE diagnostic_entries SET payload=? WHERE stream='audit'", (payload,))
        connection.execute("UPDATE diagnostic_meta SET value='not-an-integer' WHERE key='highwater'")
    assert_unavailable()
    with sqlite3.connect(index.path) as connection:
        connection.execute("UPDATE diagnostic_meta SET value='0' WHERE key='highwater'")
    assert_unavailable()


def test_low_id_replace_from_either_connection_is_a_rewrite(runtime):
    logs = RuntimeLogBuffer()
    for number in range(4):
        runtime.store.audit("memory_search", "private", {"count": number})
    initial = diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"]
    maximum = initial[0]["id"]
    statement = "INSERT OR REPLACE INTO audit_log(audit_id,occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?,?)"
    with runtime.store.transaction() as tx:
        assert tx.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        tx.execute(statement, (1, "2026-01-01T00:00:00Z", "event_commit", "same", '{}'))
    changed = diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"]
    assert changed[0]["action"] == "event_commit" and changed[0]["id"] > maximum
    assert initial[-1]["id"] not in {item["id"] for item in changed}
    with sqlite3.connect(runtime.store.path) as external:
        assert external.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        external.execute(statement, (2, "2026-01-01T00:00:00Z", "memory_invalidate", "external", '{}'))
    external_items = diagnostics.diagnostic_logs(runtime, logs, 10, 0)["items"]
    assert external_items[0]["action"] == "memory_invalidate" and external_items[0]["id"] > changed[0]["id"]
    assert initial[-2]["id"] not in {item["id"] for item in external_items}


def test_audit_revision_and_all_source_batches_share_one_sql_snapshot(runtime, monkeypatch):
    logs = RuntimeLogBuffer()
    diagnostics.diagnostic_logs(runtime, logs, 1, 0)  # Install tracking before concurrent writes.
    with runtime.store.transaction() as tx:
        tx.executemany("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                       (("2026-01-01T00:00:00Z", "memory_search", "private", '{}') for _ in range(750)))
    project = diagnostics._audit_item
    changed = False

    def change_after_first_batch(row):
        nonlocal changed
        if not changed:
            assert runtime.store._ensure_open().in_transaction
            changed = True
            with sqlite3.connect(runtime.store.path) as external:
                external.execute("UPDATE audit_log SET action='event_commit' WHERE audit_id=700")
                external.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                                 ("2026-01-01T00:00:00Z", "memory_upsert", "new", '{}'))
        return project(row)

    monkeypatch.setattr(diagnostics, "_audit_item", change_after_first_batch)
    snapshot = diagnostics.diagnostic_logs(runtime, logs, 1000, 0)
    assert changed and snapshot["total"] == 750
    assert {item["action"] for item in snapshot["items"]} == {"memory_search"}
    next_snapshot = diagnostics.diagnostic_logs(runtime, logs, 1000, 0)
    assert next_snapshot["total"] == 751
    assert {item["action"] for item in next_snapshot["items"][:2]} == {"event_commit", "memory_upsert"}
    assert min(item["id"] for item in next_snapshot["items"][:2]) > snapshot["items"][0]["id"]


def test_simple_pages_and_initial_sse_decode_only_the_selected_rows(runtime, monkeypatch):
    logs = RuntimeLogBuffer()
    with runtime.store.transaction() as tx:
        tx.executemany("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                       (("2026-01-01T00:00:00Z", "memory_search", "private", '{}') for _ in range(3001)))
    append(logs, level=logging.WARNING)
    append(logs, level=logging.ERROR)
    diagnostics.diagnostic_logs(runtime, logs, 1, 0)
    index = index_for(runtime)
    original = index._item
    decoded = []

    def track(row):
        decoded.append(row["stream"])
        return original(row)

    monkeypatch.setattr(index, "_item", track)
    audit = diagnostics.diagnostic_logs(runtime, logs, 1, 0, source="audit")
    assert audit["total"] == 3001 and decoded == ["audit"]
    decoded.clear()
    runtime_page = diagnostics.diagnostic_logs(runtime, logs, 1, 0, source="runtime")
    assert runtime_page["total"] == 2 and decoded == ["runtime"]
    decoded.clear()
    filtered = diagnostics.diagnostic_logs(runtime, logs, 1, 0, levels=["warn"])
    assert filtered["total"] == 1 and decoded == ["runtime"]
    decoded.clear()
    searched = diagnostics.diagnostic_logs(runtime, logs, 1, 0, source="runtime", q="memory")
    assert searched["total"] == 2 and decoded == ["runtime", "runtime"]
    decoded.clear()
    initial, _cursor = diagnostics._initial_stream_items(runtime, logs, None, 20)
    assert len(initial) == len(decoded) == 20
    decoded.clear()
    older = diagnostics.diagnostic_logs(runtime, logs, 1, 0, before_id=audit["items"][0]["id"])
    assert older["total"] == 3000 and decoded == ["audit"]


def test_disk_staging_can_spill_but_never_contains_runtime_bodies(runtime, monkeypatch):
    from app.diagnostic_index import DiagnosticIndex

    staged = []
    original = DiagnosticIndex._stage

    def inspect(self, item, key, raw_id, buffer_id):
        original(self, item, key, raw_id, buffer_id)
        assert self.connection.execute("PRAGMA temp_store").fetchone()[0] == 1
        assert self.connection.execute("PRAGMA temp.cache_size").fetchone()[0] == -1024
        row = self.connection.execute("SELECT payload FROM diagnostic_pending WHERE source_key=?", (key,)).fetchone()
        staged.append((item["stream"], row[0]))

    monkeypatch.setattr(DiagnosticIndex, "_stage", inspect)
    runtime.store.audit("memory_search", "PRIVATE_SUBJECT", {"body": "PRIVATE_BODY", "count": 1})
    logs = RuntimeLogBuffer()
    append(logs, model="runtime-body-value", body="PRIVATE_BODY")
    diagnostics.diagnostic_logs(runtime, logs, 10, 0)
    assert len(staged) == 2
    assert next(payload for stream, payload in staged if stream == "runtime") is None
    audit = next(payload for stream, payload in staged if stream == "audit")
    assert "PRIVATE" not in audit and json.loads(audit)["detail"] == {"count": 1}


def test_idle_poll_does_not_change_sidecar_rows_or_data_version(runtime):
    logs = RuntimeLogBuffer()
    runtime.store.audit("memory_search", "private", {})
    for _ in range(4):
        append(logs)
    diagnostics.diagnostic_logs(runtime, logs, 10, 0)
    index = index_for(runtime)
    with sqlite3.connect(index.path) as observer, index.session():
        before_version = observer.execute("PRAGMA data_version").fetchone()[0]
        before_changes = index.connection.total_changes
        for _ in range(3):
            index.sync(runtime, logs, diagnostics._audit_item)
        assert index.connection.total_changes == before_changes
        assert observer.execute("PRAGMA data_version").fetchone()[0] == before_version


def test_indexed_runtime_overwrite_keeps_survivor_ids_and_interleaved_audit(client, runtime):
    logs = RuntimeLogBuffer(capacity=4)
    client.app.state.runtime_log_buffer = logs
    for number in range(2):
        append(logs, count=number)
    first = page(client)["items"]
    runtime.store.audit("event_commit", "private", {})
    middle_audit = next(item for item in page(client)["items"] if item["stream"] == "audit")
    for number in range(2, 4):
        append(logs, count=number)
    previous = page(client)["items"]
    survivor_ids = {item["detail"]["count"]: item["id"] for item in previous
                    if item["stream"] == "runtime" and item["detail"]["count"] >= 2}
    for number in range(4, 6):
        append(logs, count=number)
    current = page(client)["items"]
    assert len(current) == 5 and middle_audit in current
    assert {item["detail"]["count"]: item["id"] for item in current
            if item["stream"] == "runtime" and item["detail"]["count"] in survivor_ids} == survivor_ids
    exported = client.get("/api/v1/diagnostics/export?source=all")
    assert exported.status_code == 200 and exported.json()["data"]["items"] == current
    events = stream_events(runtime, logs, min(item["id"] for item in first), 6)
    assert event_payload(events[0]) == {"stream": "runtime", "reason": "buffer_overrun", "from_id": 2, "through_id": 2}
    assert [event_payload(event) for event in events[1:]] == list(reversed(current))


def test_long_runtime_gaps_are_compact_and_do_not_skip_audit_or_middle_cursors(runtime):
    logs = RuntimeLogBuffer(capacity=10_000)
    runtime.store.audit("memory_search", "before", {})
    before = diagnostics.diagnostic_logs(runtime, logs, 1, 0)["items"][0]
    for _ in range(5_000):
        append(logs)
    diagnostics.diagnostic_logs(runtime, logs, 1, 0)
    runtime.store.audit("memory_upsert", "between", {})
    middle = diagnostics.diagnostic_logs(runtime, logs, 1, 0)["items"][0]
    for _ in range(5_000):
        append(logs)
    diagnostics.diagnostic_logs(runtime, logs, 1, 0)
    runtime.store.audit("event_commit", "after", {})
    after = diagnostics.diagnostic_logs(runtime, logs, 1, 0)["items"][0]
    for _ in range(10_000):
        append(logs)
    current = diagnostics.diagnostic_logs(runtime, logs, 1, 0)
    assert current["total"] == 10_003
    index = index_for(runtime)
    with index.session():
        gaps = index.connection.execute("SELECT first_id,public_id FROM diagnostic_entries "
                                        "WHERE stream='runtime' AND gap_reason IS NOT NULL ORDER BY public_id").fetchall()
        assert [tuple(row) for row in gaps] == [(before["id"] + 1, middle["id"] - 1), (middle["id"] + 1, after["id"] - 1)]
        assert index.connection.execute("SELECT COUNT(*) FROM diagnostic_entries").fetchone()[0] == 10_005
    # Five events include the first live runtime; the old 10,000 gap rows could not.
    events = stream_events(runtime, logs, before["id"], 5)
    assert [event.splitlines()[1] for event in events] == ["event: gap", "event: log", "event: gap", "event: log", "event: log"]
    assert event_payload(events[1]) == middle and event_payload(events[3]) == after
    assert event_payload(events[4])["id"] == after["id"] + 1
    inside = stream_events(runtime, logs, 2500, 2)
    assert event_payload(inside[0])["from_id"] == 2501
    assert event_payload(inside[0])["through_id"] == middle["id"] - 1
    assert event_payload(inside[1]) == middle


def test_corrupt_runtime_seen_is_rejected_without_rewinding_or_modifying_index(client, runtime):
    logs = client.app.state.runtime_log_buffer
    append(logs)
    append(logs)
    original = page(client)["items"]
    index = index_for(runtime)
    key = "runtime_seen:" + logs.index_snapshot()[0]
    for bad in ("-1", "3"):
        with sqlite3.connect(index.path) as connection:
            connection.execute("UPDATE diagnostic_meta SET value=? WHERE key=?", (bad, key))
            highwater = connection.execute("SELECT value FROM diagnostic_meta WHERE key='highwater'").fetchone()[0]
        for route in ("logs", "export", "logs/stream"):
            response = client.get("/api/v1/diagnostics/" + route)
            assert response.status_code == 503, (bad, route, response.text)
        with sqlite3.connect(index.path) as connection:
            assert connection.execute("SELECT value FROM diagnostic_meta WHERE key=?", (key,)).fetchone()[0] == bad
            assert connection.execute("SELECT value FROM diagnostic_meta WHERE key='highwater'").fetchone()[0] == highwater
    with sqlite3.connect(index.path) as connection:
        connection.execute("UPDATE diagnostic_meta SET value='2' WHERE key=?", (key,))
    assert page(client)["items"] == original


def test_valid_json_missing_audit_projection_fields_is_unavailable(client, runtime):
    runtime.store.audit("memory_search", "private", {})
    original = page(client)["items"][0]
    index = index_for(runtime)
    for field in ("occurred_at", "action", "detail", "source", "level", "message"):
        broken = {key: value for key, value in original.items() if key != field}
        with sqlite3.connect(index.path) as connection:
            connection.execute("UPDATE diagnostic_entries SET payload=? WHERE public_id=?", (json.dumps(broken), original["id"]))
        for route in ("logs", "export", "logs/stream"):
            response = client.get("/api/v1/diagnostics/" + route)
            assert response.status_code == 503, (field, route, response.text)
    with sqlite3.connect(index.path) as connection:
        connection.execute("UPDATE diagnostic_entries SET payload=? WHERE public_id=?", (json.dumps(original), original["id"]))
    assert page(client)["items"] == [original]


@pytest.mark.parametrize("status", ["draft", "inactive", "active"])
def test_world_save_uses_authoritative_role_status_and_keeps_pending_revision(setup, status):
    runtime, app, client = setup
    create(client)
    assert persona(client).status_code == 200
    assert avatar(client).status_code == 201
    if status != "draft":
        assert client.post("/api/v1/roles/wizard/finalize").status_code == 200
    if status == "active":
        registry = RoleRegistryStore(runtime)
        with runtime.store.transaction() as tx:
            original = registry._read(tx, "original")
            original["status"] = "inactive"
            registry._save(tx, original)
            record = registry._read(tx, "wizard")
            record["status"] = "active"
            registry._save(tx, record)
    document = client.get("/api/v1/roles/wizard/world/schedule").json()["data"]["content"]
    response = client.post("/api/v1/roles/wizard/world/schedule/update", json={"content": document})
    assert response.status_code == 200, response.text
    saved = response.json()["data"]
    assert saved["applied"] is False and saved["requires_restart"] is (status == "active")
    assert ("重新加载" if status == "active" else "下次启用") in saved["message"]
    pending = next(item for item in app.state.desktop.pending_restarts() if item["kind"] == "world" and item["role_id"] == "wizard")
    assert pending["revision"] == saved["pending_revision"]
