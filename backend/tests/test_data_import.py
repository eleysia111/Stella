"""K4b / N8 §7: one-time import of a Core data directory, with synthetic temp data only.

No real production directory is read: every source is built here with Core's own
schema in ``tmp_path``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app import data_import
from app.main import create_app
from app.sidecar_runtime import build_service
from stella.history import ConversationHistoryStore, ConversationMessage
from stella.memory.models import MemoryLayer, MemoryRecord
from stella.memory.store import MemoryStore

API_KEY = "data-import-" + "d" * 40
FRIEND = "wxid_friend_0001"


def make_source(root: Path, *, prefix: str = "wechatauto") -> Path:
    """A former Core data directory: two roles, a channel scope and an unrelated scope."""
    root.mkdir(parents=True)
    db = root / "stella.sqlite3"
    private, group = f"{prefix}-private", f"{prefix}-group"
    store = MemoryStore(db, default_role_id="shiroha").open()
    try:
        for role in ("shiroha", "other"):
            for scope in (private, group, "desktop"):
                store.register_role_scope(role_id=role, scope_id=scope)
        store.put(MemoryRecord(memory_id="m-shiroha", scope_id=private, content="她说周六去码头",
                               layer=MemoryLayer.EPISODIC, role_id="shiroha", entity_ids=(FRIEND,)))
        store.put(MemoryRecord(memory_id="m-shared", scope_id=group, content="群里在聊西瓜冰棒",
                               layer=MemoryLayer.EPISODIC))
        store.put(MemoryRecord(memory_id="m-other", scope_id=private, content="别的角色的记忆",
                               layer=MemoryLayer.EPISODIC, role_id="other"))
        store.put(MemoryRecord(memory_id="m-desktop", scope_id="desktop", content="桌面里的记忆",
                               layer=MemoryLayer.EPISODIC, role_id="shiroha"))
    finally:
        store.close()
    history = ConversationHistoryStore(db, default_role_id="shiroha").open()
    try:
        history.append(ConversationMessage(message_id="msg-1", scope_id=private, conversation_id=private,
                                           entity_id=FRIEND, role="user", text="周六有空吗",
                                           occurred_at="2026-11-01T10:00:00+08:00"), role_id="shiroha")
    finally:
        history.close()
    return root


def tree(root: Path) -> dict[str, str]:
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()}


def rows(env, sql: str, params: tuple = ()) -> list[tuple]:
    with env.runtime.store.transaction() as tx:
        return [tuple(row) for row in tx.execute(sql, params).fetchall()]


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    service = build_service(data)
    asyncio.run(service.start())
    app = create_app(stella_service=service, api_key=API_KEY, desktop_encryption_key=Fernet.generate_key())
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
        env = SimpleNamespace(app=app, client=client, service=service, runtime=service.runtime, data=data,
                              tmp=tmp_path)
        # N13: no built-in default target; the frontend always names the running role.
        env.preview = lambda **body: client.post("/api/v1/data-imports/preview",
                                                 json={"target_role_id": "shiroha", **body})
        env.start = lambda preview, **extra: client.post("/api/v1/data-imports", json={
            "preview_id": preview["preview_id"], "confirm_token": preview["confirm_token"], **extra})
        yield env
    service.runtime.close()


def wait_job(env, job_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = env.client.get(f"/api/v1/data-imports/{job_id}").json()["data"]
        if job["status"] in {"succeeded", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError("import job did not finish")


def run_import(env, source: Path, **preview_body) -> dict:
    preview = env.preview(source_dir=str(source), **preview_body)
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["can_import"] is True, data["blocking"]
    started = env.start(data, confirm_source_dir=str(source))
    assert started.status_code == 202, started.text
    return wait_job(env, started.json()["data"]["job_id"])


def test_every_core_table_has_an_import_decision():
    """A new Core table must be classified explicitly, never silently skipped or copied."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "stella.sqlite3"
        MemoryStore(db, default_role_id="shiroha").open().close()
        ConversationHistoryStore(db, default_role_id="shiroha").open().close()
        conn = sqlite3.connect(db)
        tables = {name for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        conn.close()
    assert tables - set(data_import.IMPORTED_TABLES) - data_import.NOT_IMPORTED == set()
    assert not set(data_import.IMPORTED_TABLES) & data_import.NOT_IMPORTED


def test_preview_is_read_only_then_import_is_idempotent_and_rolls_back(env):
    source = make_source(env.tmp / "old-stella")
    before_source = tree(source)
    before_memories = rows(env, "SELECT COUNT(*) FROM memories")
    response = env.preview(source_dir=str(source))
    assert response.status_code == 200, response.text
    preview = response.json()["data"]
    assert preview["can_import"] is True and preview["target_role_id"] == "shiroha"
    scopes = {row["source_scope"]: row for row in preview["scopes"]}
    assert scopes["wechatauto-private"]["mapping"] == scopes["wechatauto-group"]["mapping"] == "identity"
    assert scopes["desktop"]["mapping"] == "not_importable"
    tables = {row["table"]: row for row in preview["tables"]}
    assert tables["memories"] == {"table": "memories", "new": 2, "duplicate": 0, "conflict": 0}
    assert tables["conversation_messages"]["new"] == 1 and tables["memory_entities"]["new"] == 1
    # N8 §7 rule 2: deduplicated_count names the skipped duplicates; totals.duplicate stays.
    assert preview["deduplicated_count"] == preview["totals"]["duplicate"] == 0
    assert {row["role_id"] for row in preview["roles"]} >= {"shiroha", "other"}
    assert "conversation_inbox" in preview["skipped_tables"] and "audit_log" in preview["skipped_tables"]
    assert rows(env, "SELECT COUNT(*) FROM memories") == before_memories  # nothing written yet
    assert tree(source) == before_source  # the source is never opened by SQLite

    assert env.start(preview, confirm_source_dir=str(env.tmp)).json()["error"]["details"]["reason_code"] == \
        "SOURCE_CONFIRMATION_MISMATCH"
    wrong = env.client.post("/api/v1/data-imports", json={"preview_id": preview["preview_id"],
                                                        "confirm_token": "x" * 32,
                                                        "confirm_source_dir": str(source)})
    assert wrong.status_code == 422 and wrong.json()["error"]["details"]["reason_code"] == "PREVIEW_NOT_FOUND"
    started = env.start(preview, confirm_source_dir=str(source))
    assert started.status_code == 202, started.text
    job = wait_job(env, started.json()["data"]["job_id"])
    assert job["status"] == "succeeded" and job["rolled_back"] is False and job["imported_at"]
    assert job["totals"]["new"] >= 4 and job["source_revision"] == preview["source_revision"]
    assert job["deduplicated_count"] == job["totals"]["duplicate"] == 0
    assert env.start(preview, confirm_source_dir=str(source)).json()["error"]["details"]["reason_code"] == \
        "PREVIEW_NOT_FOUND"  # one confirmation per preview

    imported = {row[0]: row[1:] for row in rows(env, "SELECT memory_id, scope_id, role_id FROM memories")}
    # D24 §8: private and group both land in the one person scope.
    assert imported["m-shiroha"] == ("wechatauto", "shiroha")
    assert imported["m-shared"] == ("wechatauto", "shiroha")  # Core filled the default role
    assert "m-other" not in imported and "m-desktop" not in imported  # other role, other scope
    assert rows(env, "SELECT entity_id FROM memory_entities WHERE memory_id='m-shiroha'") == [(FRIEND,)]
    assert rows(env, "SELECT role_id, scope_id FROM conversation_messages WHERE message_id='msg-1'") == [
        ("shiroha", "wechatauto")]
    bindings = rows(env, "SELECT role_id, scope_id FROM role_scope_bindings WHERE role_id='shiroha'")
    assert ("shiroha", "wechatauto") in bindings and ("shiroha", "wechatauto-private") not in bindings
    audit = rows(env, "SELECT action FROM audit_log WHERE subject_id=?", (job["job_id"],))
    assert audit == [("data_import",)]
    visible = env.client.get("/api/v1/memory/m-shiroha", params={"role_id": "shiroha",
                                                               "scope_id": "wechatauto-private"})
    assert visible.status_code == 200 and "码头" in visible.text
    assert env.runtime.config.role_id == "shiroha"  # the active role is untouched

    # Importing the same data again only deduplicates.
    repeat = env.preview(source_dir=str(source)).json()["data"]
    assert repeat["deduplicated_count"] == repeat["totals"]["duplicate"] == job["totals"]["new"]
    again = run_import(env, source)
    assert again["status"] == "succeeded" and again["totals"]["new"] == 0 and again["totals"]["duplicate"] >= 4
    assert again["deduplicated_count"] == again["totals"]["duplicate"] == job["totals"]["new"]

    # Rolling back the first job removes what it inserted and nothing else.
    rolled = env.client.post(f"/api/v1/data-imports/{job['job_id']}/rollback")
    assert rolled.status_code == 200, rolled.text
    assert rolled.json()["data"]["rolled_back"] is True and rolled.json()["data"]["rolled_back_at"]
    assert rows(env, "SELECT COUNT(*) FROM memories") == before_memories
    assert rows(env, "SELECT COUNT(*) FROM conversation_messages WHERE message_id='msg-1'") == [(0,)]
    twice = env.client.post(f"/api/v1/data-imports/{job['job_id']}/rollback")
    assert twice.status_code == 422 and twice.json()["error"]["details"]["reason_code"] == "JOB_NOT_ROLLBACKABLE"
    assert tree(source) == before_source


def test_a_conflicting_row_fails_the_whole_job_and_writes_nothing(env):
    source = make_source(env.tmp / "old-stella")
    env.runtime.store.register_role_scope(role_id="shiroha", scope_id="wechatauto-private")
    preview = env.preview(source_dir=str(source)).json()["data"]
    assert preview["can_import"] is True
    # Between preview and confirmation the target gains a different row under the same key.
    env.runtime.store.put(MemoryRecord(memory_id="m-shiroha", scope_id="wechatauto-private", content="不一样的内容",
                                       layer=MemoryLayer.EPISODIC, role_id="shiroha"))
    before = rows(env, "SELECT memory_id, content FROM memories ORDER BY memory_id")
    job = wait_job(env, env.start(preview, confirm_source_dir=str(source)).json()["data"]["job_id"])
    assert job["status"] == "failed" and job["rolled_back"] is True and job["deduplicated_count"] == 0
    assert job["error"] == {"code": "DATA_IMPORT_CONFLICT", "reason_code": "ROW_CONFLICT", "table": "memories",
                            "count": 1}
    assert rows(env, "SELECT memory_id, content FROM memories ORDER BY memory_id") == before
    assert rows(env, "SELECT COUNT(*) FROM conversation_messages WHERE message_id='msg-1'") == [(0,)]
    # The preview now reports the conflict and refuses to import.
    blocked = env.preview(source_dir=str(source)).json()["data"]
    assert blocked["can_import"] is False and "CONFLICT" in blocked["blocking"]
    assert blocked["conflicts"] == [{"table": "memories", "count": 1}]
    refused = env.start(blocked, confirm_source_dir=str(source))
    assert refused.json()["error"]["details"]["reason_code"] == "PREVIEW_BLOCKED"


def test_other_scope_prefix_imports_only_after_a_confirmed_mapping(env):
    source = make_source(env.tmp / "legacy", prefix="legacy")
    preview = env.preview(source_dir=str(source)).json()["data"]
    assert preview["can_import"] is False and preview["blocking"] == ["SCOPE_MAPPING_REQUIRED"]
    assert {row["source_scope"]: row["mapping"] for row in preview["scopes"]}["legacy-private"] == "required"
    wrong = env.preview(source_dir=str(source), scope_mapping={"legacy-private": "wechatauto-group"})
    assert wrong.status_code == 422 and wrong.json()["error"]["details"]["reason_code"] == "SCOPE_MAPPING_INVALID"
    # Only the private scope is wanted; the group scope is listed but not imported.
    job = run_import(env, source, target_scope_id="wechatauto-private",
                     scope_mapping={"legacy-private": "wechatauto-private"})
    assert job["status"] == "succeeded" and job["scope_mapping"] == {"legacy-private": "wechatauto-private"}
    assert rows(env, "SELECT scope_id FROM memories WHERE memory_id='m-shiroha'") == [("wechatauto",)]  # D24 §8
    assert rows(env, "SELECT COUNT(*) FROM memories WHERE memory_id='m-shared'") == [(0,)]
    assert rows(env, "SELECT scope_id, conversation_id FROM conversation_messages WHERE message_id='msg-1'") == [
        ("wechatauto", "wechatauto-private")]  # the conversation itself is unchanged


def test_unsafe_or_changed_sources_are_refused_without_leaking_paths(env):
    def reason(path, **body):
        response = env.preview(source_dir=path, **body)
        assert response.status_code == 422, response.text
        assert path not in response.text or path == ""
        return response.json()["error"]["details"]["reason_code"]

    source = make_source(env.tmp / "old-stella")
    assert reason("relative/stella") == "SOURCE_PATH_INVALID"
    assert reason(str(env.tmp / "missing")) == "SOURCE_NOT_FOUND"
    assert reason(str(env.data)) == "SOURCE_IS_DATA_DIR"
    assert reason(str(env.tmp)) == "SOURCE_IS_DATA_DIR"  # contains the data directory
    empty = env.tmp / "empty"
    empty.mkdir()
    assert reason(str(empty)) == "SOURCE_FORMAT_INVALID"
    assert reason(str(source), target_role_id="nobody") == "TARGET_ROLE_NOT_FOUND"
    if os.name == "nt":
        import _winapi
        link = env.tmp / "linked"
        _winapi.CreateJunction(str(source), str(link))
        assert reason(str(link)) == "SOURCE_PATH_LINK"
        import msvcrt
        lock = (source / ".sidecar.lock").open("a+b")
        lock.write(b"0")
        lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            assert reason(str(source)) == "SOURCE_LOCKED"
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            lock.close()
    # The source changes after the preview: the job refuses and writes nothing.
    preview = env.preview(source_dir=str(source)).json()["data"]
    conn = sqlite3.connect(source / "stella.sqlite3")
    conn.execute("UPDATE memories SET content='改过了' WHERE memory_id='m-shiroha'")
    conn.commit()
    conn.close()
    job = wait_job(env, env.start(preview, confirm_source_dir=str(source)).json()["data"]["job_id"])
    assert job["status"] == "failed" and job["error"]["reason_code"] == "SOURCE_CHANGED"
    assert rows(env, "SELECT COUNT(*) FROM memories WHERE memory_id='m-shiroha'") == [(0,)]
    assert not (env.data / "imports").exists() or not any((env.data / "imports").iterdir())


def test_interrupted_jobs_are_settled_from_the_audit_after_restart(env):
    store = env.runtime.store
    data_import.ensure_schema(store)
    with store.transaction() as tx:
        for job_id in ("a" * 32, "b" * 32):
            tx.execute(f"INSERT INTO {data_import.JOB_TABLE}(job_id,status,stage,error_json,rolled_back,result_json,"
                       "created_at,updated_at) VALUES(?, 'running','importing',NULL,0,'{}','t','t')", (job_id,))
        tx.execute("INSERT INTO audit_log(occurred_at,action,subject_id,detail_json) VALUES(?,?,?,?)",
                   ("2026-11-17T10:00:00+08:00", "data_import", "a" * 32,
                    '{"imported_at": "2026-11-17T10:00:00+08:00", "inserted": {}, "deduplicated_count": 3}'))
    (env.data / "imports" / "imp_left_over").mkdir(parents=True)
    data_import.recover(store, env.data)
    committed = data_import.get_job(store, "a" * 32)
    lost = data_import.get_job(store, "b" * 32)
    assert committed["status"] == "succeeded" and committed["imported_at"] == "2026-11-17T10:00:00+08:00"
    assert committed["deduplicated_count"] == 3 and lost["deduplicated_count"] == 0
    assert lost["status"] == "failed" and lost["rolled_back"] is True
    assert lost["error"] == {"code": "DATA_IMPORT_INVALID", "reason_code": "INTERRUPTED"}
    assert not (env.data / "imports").exists()


def move_column_last(db: Path, table: str, column: str) -> None:
    """Rebuild ``table`` with ``column`` last, as a Core migration that ALTER-appends it leaves it."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        order = [row for row in info if row[1] != column] + [row for row in info if row[1] == column]
        pk = [row[1] for row in sorted((row for row in info if row[5]), key=lambda row: row[5])]
        defs = [f'"{row[1]}" {row[2]}' + (" NOT NULL" if row[3] else "")
                + (f" DEFAULT {row[4]}" if row[4] is not None else "") for row in order]
        indexes = [sql for (sql,) in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (table,))]
        names = ",".join(f'"{row[1]}"' for row in order)
        conn.execute(f'CREATE TABLE "{table}_reordered" ({", ".join(defs)}, PRIMARY KEY ({", ".join(pk)}))')
        conn.execute(f'INSERT INTO "{table}_reordered" ({names}) SELECT {names} FROM "{table}"')
        conn.execute(f'DROP TABLE "{table}"')
        # Renaming the new table (not the old one) keeps the children's FK text pointing at ``table``.
        conn.execute(f'ALTER TABLE "{table}_reordered" RENAME TO "{table}"')
        for sql in indexes:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def by_name(conn, table: str, key: str, value: str) -> dict:
    conn.row_factory = sqlite3.Row
    row = conn.execute(f'SELECT * FROM "{table}" WHERE "{key}"=?', (value,)).fetchone()
    return dict(row)


def test_an_upgraded_source_with_columns_in_another_order_imports_column_by_column(env):
    """An ALTER-appended column sits last in an old database; names, not positions, must match."""
    source = make_source(env.tmp / "upgraded", prefix="wechatpadpro")
    db = source / "stella.sqlite3"
    move_column_last(db, "conversation_messages", "role_id")
    move_column_last(db, "memories", "role_id")
    probe = sqlite3.connect(db)
    order = [row[1] for row in probe.execute('PRAGMA table_info("conversation_messages")')]
    expected_message = by_name(probe, "conversation_messages", "message_id", "msg-1")
    expected_memory = by_name(probe, "memories", "memory_id", "m-shiroha")
    probe.close()
    assert order[-1] == "role_id" and order[1] != "role_id"  # differs from a fresh target table
    before = tree(source)
    mapping = {"wechatpadpro-private": "wechatauto-private", "wechatpadpro-group": "wechatauto-group"}
    preview = env.preview(source_dir=str(source), scope_mapping=mapping)
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert data["can_import"] is True and data["blocking"] == []
    tables = {row["table"]: row for row in data["tables"]}
    assert tables["conversation_messages"]["new"] == 1 and tables["memories"]["new"] == 2
    job = run_import(env, source, scope_mapping=mapping)
    assert job["status"] == "succeeded", job
    with env.runtime.store.transaction() as tx:
        target_message = dict(zip([row[1] for row in tx.execute('PRAGMA table_info("conversation_messages")')],
                                  tx.execute("SELECT * FROM conversation_messages WHERE message_id='msg-1'").fetchone()))
        target_memory = dict(zip([row[1] for row in tx.execute('PRAGMA table_info("memories")')],
                                 tx.execute("SELECT * FROM memories WHERE memory_id='m-shiroha'").fetchone()))
    # Every column lands under its own name; only the mapped scope (and conversation) changes.
    # D24 §8: the scope becomes the one person scope; the conversation keeps its own ID.
    assert target_message == {**expected_message, "scope_id": "wechatauto",
                              "conversation_id": "wechatauto-private"}
    origins = json.loads(target_memory.pop("metadata_json"))["origins"]
    assert origins == [{"conversation_kind": "private", "conversation_id": FRIEND}]  # D24 §6.3
    expected_memory = {key: value for key, value in expected_memory.items() if key != "metadata_json"}
    assert target_memory == {**expected_memory, "scope_id": "wechatauto"}
    assert target_message["role_id"] == target_memory["role_id"] == "shiroha"
    assert tree(source) == before


def test_a_source_table_with_a_missing_or_extra_column_is_still_invalid(env):
    source = make_source(env.tmp / "extra")
    conn = sqlite3.connect(source / "stella.sqlite3")
    conn.execute("ALTER TABLE conversation_messages ADD COLUMN unknown_future_column TEXT")
    conn.commit()
    conn.close()
    response = env.preview(source_dir=str(source))
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    # Core's own migration already refuses the unknown column while upgrading the snapshot.
    assert error["code"] == "DATA_IMPORT_INVALID" and error["details"]["reason_code"] == "SOURCE_SCHEMA_INVALID"
