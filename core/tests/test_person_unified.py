"""Desktop D24: one person, one memory across private and group chats (K34).

Temporary data directories, fake inbound messages and fake providers only.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stella.media import NormalizedInbound
from stella.memory import RelationshipSignal
from stella.memory.extraction import GROUP_SPEAKER_NOTE, MemoryExtractionRequest, extraction_request
from stella.person import (group_only, group_turn_roles, mentioned_people, merge_origins, person_scope, quoted_user,
                           unify_scope)
from stella.person_migration import BACKUP_NAME, MigrationError, migrate
import stella.person_migration as person_migration
from stella.runtime import StellaConfig, StellaRuntime

SCOPE = "wechatauto"
GROUP = "12345@chatroom"
X, B, C, D = "wxid_xiaoming", "wxid_bob", "wxid_carol", "wxid_dave"
HER = "wxid_her_account"


def now(offset_minutes=0):
    return (datetime.now(timezone.utc) + timedelta(minutes=offset_minutes)).isoformat()


def group_message(message_id, sender, text, *, minutes=0):
    return NormalizedInbound(message_id=message_id, scope_id=SCOPE, entity_id=GROUP, text=text,
                             received_at=now(minutes), sender_id=sender, conversation_kind="group",
                             metadata={"conversation_id": GROUP, "self_identity": HER})


def private_message(message_id, sender, text, *, minutes=0):
    return NormalizedInbound(message_id=message_id, scope_id=SCOPE, entity_id=sender, text=text,
                             received_at=now(minutes), sender_id=sender, conversation_kind="private",
                             metadata={"conversation_id": sender})


@pytest.fixture
def runtime(tmp_path):
    value = StellaRuntime(StellaConfig(data_dir=tmp_path))
    yield value
    value.close()


# ---- helpers -----------------------------------------------------------------------------------
def test_scope_helpers():
    assert person_scope("wechatauto-private") == person_scope("wechatauto-group") == "wechatauto"
    assert person_scope("desktop") == "desktop"
    inbound = NormalizedInbound(message_id="m", scope_id="wechatauto-group", entity_id=GROUP, text="hi",
                                sender_id=X, conversation_kind="group", metadata={"conversation_id": GROUP})
    assert unify_scope(inbound).scope_id == "wechatauto"
    assert merge_origins([{"conversation_kind": "private", "conversation_id": X}],
                         [{"conversation_kind": "private", "conversation_id": X},
                          {"conversation_kind": "group", "conversation_id": GROUP}]) == [
        {"conversation_kind": "private", "conversation_id": X}, {"conversation_kind": "group", "conversation_id": GROUP}]
    assert group_only({"origins": [{"conversation_kind": "group", "conversation_id": GROUP}]})
    assert not group_only({"origins": [{"conversation_kind": "group", "conversation_id": GROUP},
                                       {"conversation_kind": "private", "conversation_id": X}]})
    assert not group_only({})


def test_who_a_group_turn_counts_toward():
    quoted = f'<msg><appmsg><refermsg><chatusr>{HER}</chatusr><content>早</content></refermsg></appmsg></msg>'
    assert quoted_user(quoted) == HER
    c = group_message("g1", C, "@白羽 今天好冷")
    d = group_message("g2", D, "我也觉得")
    # C addressed her; D's line in the same turn is memory only (D24 §5 rule 3).
    assert group_turn_roles((c, d), mention_names=("白羽",), self_ids=(HER,), will_reply=True) == (C, (C,))
    # Quoting her counts like @her.
    q = group_message("g3", D, quoted)
    assert group_turn_roles((c, q), mention_names=("白羽",), self_ids=(HER,), will_reply=True) == (D, (C, D))
    # Nobody addressed her and she does not answer: nobody counts.
    chat = group_message("g4", D, "周末去哪")
    assert group_turn_roles((chat,), mention_names=("白羽",), self_ids=(HER,), will_reply=False) == (D, ())
    # The group policy let an unaddressed turn through: only the trigger (last) speaker counts.
    assert group_turn_roles((chat, d), mention_names=("白羽",), self_ids=(HER,), will_reply=True) == (D, (D,))
    assert mentioned_people(group_message("g5", C, "@Bob 你说呢"), {"Bob": B}, exclude=(C,)) == (B,)


# ---- §10.1 a private reply sees what the person just said in a group --------------------------------
def test_private_reply_carries_the_persons_recent_group_messages(runtime):
    runtime.conversation_labels = {GROUP: "周末爬山群"}
    runtime.handle_turn((group_message("g-x1", X, "我下周要去杭州出差"),), subject_entity_id=X, counted_subject_ids=())
    runtime.handle_turn((group_message("g-c1", C, "别人的一句话"),), subject_entity_id=C, counted_subject_ids=())
    context = runtime.handle_turn((private_message("p-x1", X, "我刚在群里说了什么？", minutes=1),))
    assert any("周末爬山群" in line and "杭州出差" in line for line in context.group_remarks)
    assert not any("别人的一句话" in line for line in context.group_remarks)  # only X's own words
    request = runtime.build_generation_request(private_message("p-x1", X, "我刚在群里说了什么？", minutes=1),
                                               context, model="fake-model")
    system = "\n".join(str(item.get("content")) for item in request.messages if item.get("role") == "system")
    assert "杭州出差" in system and "周末爬山群" in system
    # The group message's source event belongs to X, from the group.
    memories = runtime.store.list(scope_id=SCOPE, entity_ids=(X,), role_id=runtime.config.role_id)
    origins = [item.metadata.get("origins") for item in memories if "杭州" in item.content]
    assert origins and origins[0] == [{"conversation_kind": "group", "conversation_id": GROUP}]


def test_remarks_are_bounded(runtime):
    for index in range(30):
        runtime.handle_turn((group_message(f"g-{index}", X, "很长的一句话" * 80, minutes=-index),),
                            subject_entity_id=X, counted_subject_ids=())
    old = group_message("g-old", X, "四天前的话")
    old = NormalizedInbound(**{**old.__dict__, "received_at": (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()})
    runtime.handle_turn((old,), subject_entity_id=X, counted_subject_ids=())
    context = runtime.handle_turn((private_message("p-x2", X, "在吗", minutes=1),))
    assert 0 < len(context.group_remarks) <= 20
    assert all(len(line.split("：", 1)[1]) <= 200 for line in context.group_remarks)
    assert sum(len(line) for line in context.group_remarks) <= 3000
    assert not any("四天前" in line for line in context.group_remarks)


# ---- §10.2 Q17: only what is said to her counts toward the relationship ----------------------------
def evidence(runtime, subject):
    return runtime.store.list_relationship_evidence(scope_id=SCOPE, observer_role_id=runtime.config.role_id,
                                                    subject_entity_id=subject)


def test_group_relationship_counts_only_addressed_speakers(runtime):
    runtime.handle_turn((group_message("q-c", C, "@白羽 谢谢你，太开心了"), group_message("q-d", D, "哈哈好开心")),
                        subject_entity_id=C, counted_subject_ids=(C,))
    assert evidence(runtime, C) and not evidence(runtime, D)
    runtime.handle_turn((group_message("q-d2", D, "今天真开心谢谢大家"),), subject_entity_id=D, counted_subject_ids=())
    assert not evidence(runtime, D)
    assert runtime.store.get_emotion(scope_id=SCOPE, role_id=runtime.config.role_id, subject_entity_id=D) is None
    # Another speaker who quoted her in the same turn counts too.
    runtime.handle_turn((group_message("q-c2", C, "@白羽 好的"), group_message("q-d3", D, "谢谢你太好了")),
                        subject_entity_id=C, counted_subject_ids=(C, D))
    assert evidence(runtime, D)


# ---- §10.3 Q16 / Q16a: whose memories a group reply may use ---------------------------------------
def remember(runtime, content, entity, origins):
    return runtime.pipeline.ingest_event(content, scope_id=SCOPE, entity_ids=(entity,), role_id=runtime.config.role_id,
                                         metadata={"origins": origins})


def test_group_reply_uses_the_speakers_private_memories_but_not_others(runtime):
    private = lambda who: [{"conversation_kind": "private", "conversation_id": who}]  # noqa: E731
    group = [{"conversation_kind": "group", "conversation_id": GROUP}]
    remember(runtime, "小明私下说他养了一只猫叫咪咪", X, private(X))
    remember(runtime, "Bob私下说他在准备离职", B, private(B))
    remember(runtime, "Bob在群里说他喜欢爬山", B, group)
    remember(runtime, "Bob说他离职后去爬山", B, merge_origins(private(B), group))
    remember(runtime, "群里在商量周末去爬山", GROUP, group)
    context = runtime.handle_turn((group_message("m-x", X, "@白羽 @Bob 猫 离职 爬山 怎么看"),),
                                  subject_entity_id=X, counted_subject_ids=(X,), mentioned_entity_ids=(B,))
    contents = [item.record.content for item in context.memories]
    assert any("咪咪" in item for item in contents)            # the speaker's own private memory (Q16)
    assert any("喜欢爬山" in item for item in contents)          # B's group-only memory
    assert any("商量周末" in item for item in contents)          # the group's own facts
    assert not any("准备离职" in item for item in contents)      # B's private memory (Q16a)
    assert not any("离职后去爬山" in item for item in contents)  # B's merged private+group memory (Q16a)


# ---- §10.4 two roles still never see each other ----------------------------------------------------
def test_roles_stay_apart(tmp_path):
    first = StellaRuntime(StellaConfig(data_dir=tmp_path))
    try:
        first.handle_turn((group_message("r-1", X, "只告诉第一个角色的秘密"),), subject_entity_id=X, counted_subject_ids=())
        other = first.store.list(scope_id=SCOPE, entity_ids=(X,), role_id="star")
        assert not other
        assert first.store.list(scope_id=SCOPE, entity_ids=(X,), role_id=first.config.role_id)
    finally:
        first.close()


# ---- extraction attributes group candidates to their speaker -----------------------------------------
def test_group_extraction_request_labels_speakers():
    turn = (group_message("e1", X, "我养了一只猫"), group_message("e2", C, "我下周去北京"))
    request = extraction_request(turn, source_event_id="turn:1", scope_id=SCOPE, role_id="shiroha")
    assert request.text.startswith(GROUP_SPEAKER_NOTE) and "S1: 我养了一只猫" in request.text
    assert request.entity_ids == (GROUP,)
    assert request.entities_for("S2") == (C,) and request.entities_for("group") == (GROUP,)
    assert request.origins == ({"conversation_kind": "group", "conversation_id": GROUP},)
    copy = MemoryExtractionRequest.from_job_payload("turn:1", request.to_job_payload())
    assert copy.speakers == request.speakers and copy.entities_for("S1") == (X,)
    single = extraction_request(turn[:1], source_event_id="turn:2", scope_id=SCOPE, role_id="shiroha")
    assert single.entities_for("anything") == (X,)


# ---- §10.5 / §10.6 migration -----------------------------------------------------------------------
def seed_old_data(runtime):
    role = runtime.config.role_id
    old_private, old_group = "wechatauto-private", "wechatauto-group"
    store = runtime.store
    # Private history and memory for X; X also spoke in a group; a multi-speaker group fact.
    runtime.history.stage_inbound(NormalizedInbound(message_id="p1", scope_id=old_private, entity_id=X, text="我养猫",
                                                    received_at=now(-60), sender_id=X, conversation_kind="private",
                                                    metadata={"conversation_id": X}), prepared=True)
    runtime.pipeline.ingest_event("我养猫", scope_id=old_private, entity_ids=(X,), role_id=role,
                                  idempotency_key="source-event:p1", event_id="p1")
    for message_id, sender, text in (("g1", X, "我在群里说要去杭州"), ("g2", C, "大家周末爬山"), ("g3", D, "好呀")):
        runtime.history.stage_inbound(NormalizedInbound(message_id=message_id, scope_id=old_group, entity_id=GROUP,
                                                        text=text, received_at=now(-30), sender_id=sender,
                                                        conversation_kind="group",
                                                        metadata={"conversation_id": GROUP}), prepared=True)
    single = runtime.pipeline.ingest_event("小明要去杭州", scope_id=old_group, entity_ids=(GROUP,), role_id=role,
                                           provenance={"source_event_ids": ["g1"]})
    multi = runtime.pipeline.ingest_event("群里约周末爬山", scope_id=old_group, entity_ids=(GROUP,), role_id=role,
                                          provenance={"source_event_ids": ["g2", "g3"]})
    # X has a relationship in both scopes; tiers differ (private: close, group: acquaintance).
    for scope, signal_id in ((old_private, "s-private"), (old_group, "s-group")):
        runtime.pipeline.apply_relationship(RelationshipSignal(observer_role_id=role, subject_entity_id=X, valence=0.8,
                                                               importance=0.6, source_event_id=signal_id,
                                                               signal_id=signal_id), scope_id=scope)
    store.update_relationship_tier_state(scope_id=old_private, role_id=role, subject_entity_id=X, tier="close",
                                         ever_close=True)
    store.update_relationship_tier_state(scope_id=old_group, role_id=role, subject_entity_id=X, tier="acquaintance")
    with store.transaction() as tx:
        for scope, sent in ((old_private, 2), (old_group, 1)):
            tx.execute("INSERT INTO mood_daily(scope_id, role_id, subject_entity_id, day_key, mood, appetite_json, quota, "
                       "sent, components_json, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (scope, role, X, "2026-12-01", 0.3 if scope == old_private else -0.2, "{}", 3, sent, "{}", now()))
        tx.execute("INSERT OR IGNORE INTO role_context_roles(role_id, registered_at) VALUES(?,?)", ("deepseek", now()))
        for scope in ("desktop", old_private, old_group):
            tx.execute("INSERT OR IGNORE INTO role_scope_bindings(role_id, scope_id, bound_at) VALUES(?,?,?)", (role, scope, now()))
            tx.execute("INSERT OR IGNORE INTO role_scope_bindings(role_id, scope_id, bound_at) VALUES(?,?,?)", ("deepseek", scope, now()))
    return single.memory_id, multi.memory_id


def scopes_in(path, table):
    with sqlite3.connect(path) as conn:
        return sorted({row[0] for row in conn.execute(f"SELECT scope_id FROM {table}")})


def test_migration_dry_run_then_merge_then_idempotent(runtime, tmp_path):
    single, multi = seed_old_data(runtime)
    db = str(runtime.store.path)
    before_bytes = Path(db).read_bytes()
    plan = migrate(runtime.store, backup_dir=tmp_path / "backups", dry_run=True)
    assert plan["state"] == "planned" and plan["group_memories_to_person"] == 1 and plan["group_memories_kept_on_group"] == 1
    assert plan["relationship_conflicts"] == 1 and plan["before"]["memories"] == 3
    assert not (tmp_path / "backups" / BACKUP_NAME).exists() and scopes_in(db, "memories") == ["wechatauto-group", "wechatauto-private"]
    assert Path(db).read_bytes() == before_bytes or scopes_in(db, "relationships") == ["wechatauto-group", "wechatauto-private"]
    json.dumps(plan)  # plain counts only

    report = migrate(runtime.store, backup_dir=tmp_path / "backups")
    assert report["state"] == "migrated" and (tmp_path / "backups" / BACKUP_NAME).exists()
    assert report["after"]["memories"] == plan["before"]["memories"]
    assert report["after"] == plan["after"]  # D24 §10.5: the dry-run predicts every table's count
    assert plan["after"]["relationships"] == 1 and plan["after"]["mood_daily"] == 1
    for table in ("memories", "conversation_messages", "relationship_evidence", "mood_daily", "relationships",
                  "relationship_tier_state"):
        assert scopes_in(db, table) == ["wechatauto"], table
    role = runtime.config.role_id
    with sqlite3.connect(db) as conn:
        assert [row[0] for row in conn.execute("SELECT entity_id FROM memory_entities WHERE memory_id=?", (single,))] == [X]
        assert [row[0] for row in conn.execute("SELECT entity_id FROM memory_entities WHERE memory_id=?", (multi,))] == [GROUP]
        tier = conn.execute("SELECT tier, ever_close, pending_count FROM relationship_tier_state WHERE subject_entity_id=?", (X,)).fetchall()
        assert tier == [("close", 1, 0)]  # the higher tier, never lowered
        assert conn.execute("SELECT COUNT(*) FROM relationship_evidence WHERE subject_entity_id=?", (X,)).fetchone()[0] == 2
        state = json.loads(conn.execute("SELECT state_json FROM relationships WHERE subject_entity_id=?", (X,)).fetchone()[0])
        assert state["evidence_count"] == 2
        mood = conn.execute("SELECT mood, sent FROM mood_daily WHERE subject_entity_id=?", (X,)).fetchall()
        assert mood == [(0.3, 3)]  # the private row's mood, sends added
        bindings = sorted(conn.execute("SELECT role_id, scope_id FROM role_scope_bindings").fetchall())
        assert bindings == sorted({(role, "wechatauto"), ("deepseek", "wechatauto")})
        origins = json.loads(conn.execute("SELECT metadata_json FROM memories WHERE memory_id=?", (single,)).fetchone()[0])["origins"]
        assert origins == [{"conversation_kind": "group", "conversation_id": GROUP}]
    assert migrate(runtime.store, backup_dir=tmp_path / "backups") == {"state": "done", "version": "d24-person-unified",
                                                                       "dry_run": False}


def test_migration_failure_rolls_everything_back(runtime, tmp_path, monkeypatch):
    seed_old_data(runtime)
    db = str(runtime.store.path)

    def broken(conn):
        raise RuntimeError("injected")
    monkeypatch.setattr(person_migration, "_consolidated_origins", broken)
    with pytest.raises(RuntimeError, match="injected"):
        migrate(runtime.store, backup_dir=tmp_path / "backups")
    assert scopes_in(db, "memories") == ["wechatauto-group", "wechatauto-private"]
    assert "desktop" in scopes_in(db, "role_scope_bindings")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM role_scope_contract_migrations WHERE version='d24-person-unified'").fetchone()[0] == 0
    monkeypatch.undo()
    assert migrate(runtime.store, backup_dir=tmp_path / "backups")["state"] == "migrated"


def test_migration_stops_when_desktop_holds_role_data(runtime, tmp_path):
    runtime.pipeline.ingest_event("桌面范围里的记忆", scope_id="desktop", entity_ids=("someone",), role_id=runtime.config.role_id)
    assert migrate(runtime.store, dry_run=True)["blocked"] == "d24_desktop_scope_not_empty"
    with pytest.raises(MigrationError, match="d24_desktop_scope_not_empty"):
        migrate(runtime.store, backup_dir=tmp_path)
