from __future__ import annotations

import json
import sqlite3

from stella.history import ConversationHistoryStore, ConversationMessage
from stella.memory.store import MemoryStore
from stella.media.models import NormalizedInbound


def _message(role_id: str, text: str) -> ConversationMessage:
    return ConversationMessage(
        message_id="same-message",
        scope_id="shared-scope",
        conversation_id="shared-conversation",
        entity_id="entity",
        role="user",
        text=text,
        occurred_at="2026-11-09T12:00:00Z",
        role_id=role_id,
    )


def _inbound(message_id: str = "same-inbound") -> NormalizedInbound:
    return NormalizedInbound(
        message_id=message_id,
        scope_id="shared-scope",
        entity_id="entity",
        text="pending inbound",
        received_at="2026-11-09T12:00:00Z",
        metadata={"conversation_id": "shared-conversation"},
    )


def test_history_role_keys_partition_messages_inbox_summaries_and_share_events(tmp_path):
    history = ConversationHistoryStore(tmp_path / "history.sqlite3", default_role_id="role-a").open()
    history.append(_message("role-a", "blueberry content"))
    history.append(_message("role-b", "cranberry content"))

    assert [item.text for _, item in history.transcript(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    )] == ["blueberry content"]
    assert [item.text for _, item in history.transcript(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    )] == ["cranberry content"]
    assert history.search(
        "cranberry", scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    ).items == ()
    assert history.search(
        "cranberry", scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    ).items[0].message.text == "cranberry content"

    assert history.save_context_summary(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
        expected_seq=0, through_seq=1, summary="A summary",
    )
    assert history.save_context_summary(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
        expected_seq=0, through_seq=1, summary="B summary", role_id="role-b",
    )
    assert history.context_summary(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    ) == (1, "A summary")
    assert history.context_summary(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    ) == (1, "B summary")

    inbound = _inbound()
    assert history.stage_inbound(inbound, role_id="role-a")
    assert history.stage_inbound(inbound, role_id="role-b")
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    ) == {"same-inbound"}
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    ) == {"same-inbound"}
    recovered_a = history.recover_inbound(role_id="role-a")
    recovered_b = history.recover_inbound(role_id="role-b")
    assert recovered_a[0].metadata["role_id"] == "role-a"
    assert recovered_b[0].metadata["role_id"] == "role-b"
    history.finish_inbound(recovered_a)
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    ) == set()
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    ) == {"same-inbound"}

    for role_id, details in (("role-a", "share A"), ("role-b", "share B")):
        assert history.record_share_event(
            role_id=role_id,
            event_id="same-event",
            scope_id="shared-scope",
            conversation_id="shared-conversation",
            entity_id="entity",
            title="title",
            details=details,
            occurred_at="2026-11-09T12:00:00Z",
        )
    assert history.share_events(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
    )[0]["details"] == "share A"
    assert history.share_events(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    )[0]["details"] == "share B"
    history.close()


def test_lifecycle_inbox_owner_can_be_recovered_handed_off_and_finished(tmp_path):
    history = ConversationHistoryStore(tmp_path / "lifecycle.sqlite3", default_role_id="role-a").open()
    inbound = _inbound("handoff-message")
    assert history.stage_inbound(inbound, role_id="__lifecycle_inbox__")
    lifecycle_row = history.recover_inbound(role_id="__lifecycle_inbox__")[0]
    assert lifecycle_row.metadata["role_id"] == "__lifecycle_inbox__"

    assert history.stage_inbound(lifecycle_row, role_id="role-b")
    history.finish_inbound((lifecycle_row,), role_id="__lifecycle_inbox__")
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity",
        role_id="__lifecycle_inbox__",
    ) == set()
    assert history.pending_message_ids(
        scope_id="shared-scope", conversation_id="shared-conversation", entity_id="entity", role_id="role-b",
    ) == {"handoff-message"}
    assert history.recover_inbound(role_id="role-b")[0].metadata["role_id"] == "role-b"
    history.close()


def test_legacy_history_migration_preserves_rowids_and_keeps_first_owner(tmp_path):
    path = tmp_path / "legacy-history.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE conversation_messages (
            message_id TEXT NOT NULL, scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            entity_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL,
            occurred_at TEXT NOT NULL, sender_id TEXT NOT NULL,
            content_kinds_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
            PRIMARY KEY(scope_id,conversation_id,entity_id,message_id)
        );
        CREATE TABLE conversation_inbox (
            scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL, entity_id TEXT NOT NULL,
            message_id TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(scope_id,conversation_id,entity_id,message_id)
        );
        CREATE TABLE conversation_context_summaries (
            scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL, entity_id TEXT NOT NULL,
            through_seq INTEGER NOT NULL, summary TEXT NOT NULL,
            PRIMARY KEY(scope_id,conversation_id,entity_id)
        );
        CREATE TABLE proactive_share_events (
            event_id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            entity_id TEXT NOT NULL, title TEXT NOT NULL, details TEXT NOT NULL,
            source TEXT NOT NULL, url TEXT NOT NULL, occurred_at TEXT NOT NULL,
            expires_at TEXT, share_value REAL NOT NULL DEFAULT 0,
            tier_floor TEXT NOT NULL DEFAULT 'acquaintance', mood_delta REAL NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(
        "INSERT INTO conversation_messages(rowid,message_id,scope_id,conversation_id,entity_id,role,text,occurred_at,sender_id,content_kinds_json,metadata_json) VALUES(41,?,?,?,?,?,?,?,?,?,?)",
        ("legacy-message", "legacy-scope", "legacy-conversation", "legacy-entity", "user", "legacy body", "2026-11-08T12:00:00Z", "legacy-entity", "[]", "{}"),
    )
    legacy_inbound = {
        "message_id": "legacy-inbound",
        "scope_id": "legacy-scope",
        "entity_id": "legacy-entity",
        "text": "queued",
        "received_at": "2026-11-08T12:01:00Z",
        "sender_id": "legacy-entity",
        "conversation_kind": "private",
        "metadata": {"conversation_id": "legacy-conversation"},
        "media": [],
    }
    conn.execute(
        "INSERT INTO conversation_inbox VALUES(?,?,?,?,?,?)",
        ("legacy-scope", "legacy-conversation", "legacy-entity", "legacy-inbound", json.dumps(legacy_inbound), "observed"),
    )
    conn.execute(
        "INSERT INTO conversation_context_summaries VALUES(?,?,?,?,?)",
        ("legacy-scope", "legacy-conversation", "legacy-entity", 41, "legacy summary"),
    )
    conn.execute(
        "INSERT INTO proactive_share_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("legacy-event", "legacy-scope", "legacy-conversation", "legacy-entity", "legacy title", "legacy share", "stella", "", "2026-11-08T12:00:00Z", None, 0.0, "acquaintance", 0.0),
    )
    conn.commit()
    conn.close()

    history = ConversationHistoryStore(path, default_role_id="active-role").open()
    transcript = history.transcript(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity",
    )
    assert [(seq, message.message_id, message.role_id) for seq, message in transcript] == [(41, "legacy-message", "active-role")]
    assert history.context_summary(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity",
    ) == (41, "legacy summary")
    assert history.recover_inbound()[0].metadata["role_id"] == "active-role"
    assert history.share_events(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity",
    )[0]["event_id"] == "legacy-event"
    history.close()

    reopened = ConversationHistoryStore(path, default_role_id="different-role").open()
    assert reopened.transcript(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity",
    ) == ()
    assert reopened.transcript(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity", role_id="active-role",
    )[0][0] == 41
    assert reopened.context_summary(
        scope_id="legacy-scope", conversation_id="legacy-conversation", entity_id="legacy-entity", role_id="active-role",
    ) == (41, "legacy summary")
    assert reopened.recover_inbound(role_id="active-role")[0].metadata["role_id"] == "active-role"
    assert reopened._conn.execute("SELECT count(*) FROM proactive_share_events WHERE role_id='active-role'").fetchone()[0] == 1
    reopened.close()


def test_legacy_world_day_plan_migrates_to_default_role_and_partitions_roles(tmp_path):
    path = tmp_path / "legacy-world.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE world_day_plan (
            world_id TEXT NOT NULL, day_key TEXT NOT NULL, season TEXT NOT NULL,
            weather TEXT NOT NULL, day_kind TEXT NOT NULL, festivals_json TEXT NOT NULL,
            entries_json TEXT NOT NULL, seed INTEGER NOT NULL, generated_at TEXT NOT NULL,
            PRIMARY KEY(world_id,day_key)
        )"""
    )
    conn.execute(
        "INSERT INTO world_day_plan(rowid,world_id,day_key,season,weather,day_kind,festivals_json,entries_json,seed,generated_at) VALUES(23,?,?,?,?,?,?,?,?,?)",
        ("shared-world", "2026-11-09", "autumn", "clear", "weekday", "[]", "[]", 7, "2026-11-09T12:00:00Z"),
    )
    conn.commit()
    conn.close()

    store = MemoryStore(path, default_role_id="active-role").open()
    legacy = store.get_world_day_plan(world_id="shared-world", day_key="2026-11-09")
    assert legacy is not None and legacy["seed"] == 7 and legacy["role_id"] == "active-role"
    assert store.get_world_day_plan(world_id="shared-world", day_key="2026-11-09", role_id="other-role") is None
    store.save_world_day_plan(
        role_id="other-role", world_id="shared-world", day_key="2026-11-09",
        season="winter", weather="rain", day_kind="holiday", festivals=(), entries=(), seed=99,
    )
    assert store.get_world_day_plan(world_id="shared-world", day_key="2026-11-09")["seed"] == 7
    assert store.get_world_day_plan(world_id="shared-world", day_key="2026-11-09", role_id="other-role")["seed"] == 99
    assert tuple(store._ensure_open().execute(
        "SELECT rowid,role_id FROM world_day_plan WHERE world_id='shared-world' AND day_key='2026-11-09' AND role_id='active-role'"
    ).fetchone()) == (23, "active-role")
    store.close()

    reopened = MemoryStore(path, default_role_id="active-role").open()
    assert reopened.get_world_day_plan(world_id="shared-world", day_key="2026-11-09")["seed"] == 7
    assert reopened.get_world_day_plan(world_id="shared-world", day_key="2026-11-09", role_id="other-role")["seed"] == 99
    reopened.close()
