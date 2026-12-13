"""Desktop K43: episodes written from duplicate turn events or placeholders are rebuilt once."""
from __future__ import annotations

import hashlib
import json

import pytest

from stella import episode_rebuild, turn_event_migration
from stella.memory.consolidation import ConsolidationConfig, ConsolidationWorker
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore
from stella.person_migration import MigrationError

COLD = "我这里快冷成北极了"


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "k43.sqlite3", default_role_id="role-a").open()
    yield value
    value.close()


def put_event(store, event_id, content, *, at="2026-12-03T09:31:00Z", entity="entity-a"):
    record = MemoryRecord(memory_id=f"mem-{event_id.replace(':', '-')}", scope_id="scope-a", content=content,
                          layer=MemoryLayer.EVENT, tier=MemoryTier.HOT, source="user_message",
                          entity_ids=(entity,), created_at=at, updated_at=at, valid_at=at, role_id="role-a")
    store.put_event(record, event_id=event_id, idempotency_key=f"source-event:{event_id}", scope_id=record.scope_id,
                    content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(), occurred_at=at,
                    payload={"source": "user_message"})
    return record


def old_episode(store, *, entity="entity-a", narrative_status="failed"):
    """An episode consolidated before K37: per-message events plus the whole-turn event."""
    put_event(store, f"m1-{entity}", COLD, entity=entity)
    put_event(store, f"m2-{entity}", "[对方发来一个表情]", entity=entity)
    put_event(store, f"m3-{entity}", "你那边呢", entity=entity)
    turn = put_event(store, f"turn:{entity}", f"{COLD}\n[对方发来一个表情]\n你那边呢", entity=entity)
    worker = ConsolidationWorker(MemoryPipeline(store), config=ConsolidationConfig(min_age_seconds=0))
    worker.process_once(now="2026-12-04T00:00:00Z")
    episode = next(item for item in store.list(scope_id="scope-a", role_id="role-a")
                   if item.layer is MemoryLayer.EPISODIC and item.entity_ids == (entity,))
    assert episode.content.count(COLD) == 2 and "[对方发来一个表情]" in episode.content
    values = {"narrative_status": narrative_status, "narrative_backfill_attempts": 3, "narrative_reason": "deadline",
              "narrative_kind": "unavailable"}
    if narrative_status == "generated":
        values = {"narrative_status": "generated", "narrative": "她说那边冷得像北极。", "narrative_kind": "llm_micro_story_v1"}
    store.set_episode_narrative(episode.memory_id, values)
    return episode, turn


def raw_episode(store, memory_id, content, *, source="consolidation", lifecycle=Lifecycle.ACTIVE):
    record = MemoryRecord(memory_id=memory_id, scope_id="scope-a", content=content, layer=MemoryLayer.EPISODIC,
                          tier=MemoryTier.WARM, source=source, entity_ids=("entity-b",), role_id="role-a",
                          lifecycle=lifecycle, created_at="2026-11-20T00:00:00Z", updated_at="2026-11-20T00:00:00Z")
    store.put(record)
    return record


def test_an_old_episode_says_each_sentence_once_without_placeholders(store, tmp_path):
    episode, turn = old_episode(store)
    turn_event_migration.migrate(store)
    planned = episode_rebuild.migrate(store, dry_run=True)
    assert (planned["state"], planned["rebuilt"]) == ("planned", 1)
    assert store.get(episode.memory_id).content == episode.content  # a dry run changes nothing

    backups = tmp_path / "backups"
    report = episode_rebuild.migrate(store, backup_dir=backups)
    assert (report["state"], report["rebuilt"], report["skipped"], report["unchanged"]) == ("migrated", 1, 0, 0)
    assert (backups / episode_rebuild.BACKUP_NAME).is_file()
    rebuilt = store.get(episode.memory_id)
    assert rebuilt.content == f"{COLD}；你那边呢"
    consolidation = rebuilt.metadata["consolidation"]
    assert consolidation["narrative_status"] == "pending"
    assert "narrative_backfill_attempts" not in consolidation and "narrative_reason" not in consolidation
    assert consolidation["rebuilt_by"] == episode_rebuild.VERSION and consolidation["unique_statement_count"] == 2
    # Nothing deleted: the turn event and every message event are still there.
    assert store.get(turn.memory_id) is not None and store.get("mem-m2-entity-a") is not None
    # Once only.
    assert episode_rebuild.migrate(store, backup_dir=backups)["state"] == "done"
    # The backfill picks it up again.
    assert episode.memory_id in {item.memory_id for item in store.list_narrative_backfill(limit=10)}


def test_turn_events_are_recognised_even_before_the_k37_mark(store):
    episode, _turn = old_episode(store)
    report = episode_rebuild.migrate(store)
    assert report["rebuilt"] == 1
    assert store.get(episode.memory_id).content == f"{COLD}；你那边呢"


def test_a_generated_story_stays_but_the_text_is_still_cleaned(store):
    episode, _turn = old_episode(store, narrative_status="generated")
    episode_rebuild.migrate(store)
    rebuilt = store.get(episode.memory_id)
    assert rebuilt.content == f"{COLD}；你那边呢"
    assert rebuilt.metadata["consolidation"]["narrative_status"] == "generated"
    assert rebuilt.metadata["consolidation"]["narrative"] == "她说那边冷得像北极。"


def test_the_oldest_episodes_without_sources_are_cleaned_from_their_own_text(store):
    raw_episode(store, "old-1", f"{COLD}；[对方发来一个表情]；你那边呢；{COLD} 你那边呢")
    raw_episode(store, "old-2", "今天下雨了；记得带伞")  # nothing to fix
    raw_episode(store, "old-3", "[对方发来一个表情]；[sticker mime=image/gif]")  # only placeholders
    report = episode_rebuild.migrate(store)
    assert (report["rebuilt"], report["skipped"], report["unchanged"]) == (1, 1, 0)
    assert store.get("old-1").content == f"{COLD}；你那边呢"
    assert store.get("old-2").content == "今天下雨了；记得带伞"
    assert store.get("old-3").content == "[对方发来一个表情]；[sticker mime=image/gif]"  # left as it was


def test_an_unchanged_text_is_counted_and_left_alone(store):
    raw_episode(store, "same", "哈哈哈 哈哈哈")  # a repeat inside one statement is the person's own words
    before = store.get("same")
    report = episode_rebuild.migrate(store)
    assert report["unchanged"] == 1 and report["rebuilt"] == 0
    after = store.get("same")
    assert (after.content, dict(after.metadata)) == (before.content, dict(before.metadata))


def test_a_failed_backup_changes_nothing(store, tmp_path, monkeypatch):
    episode, _turn = old_episode(store)

    def broken(_target):
        raise OSError("disk full")
    monkeypatch.setattr(store, "backup", broken)
    with pytest.raises(MigrationError, match="backup_failed"):
        episode_rebuild.migrate(store, backup_dir=tmp_path / "backups")
    assert store.get(episode.memory_id).content == episode.content
    assert episode_rebuild.migrate(store, dry_run=True)["state"] == "planned"


def test_rebuild_on_a_plain_connection_matches_the_migration(store):
    episode, _turn = old_episode(store)
    conn = store._ensure_open()
    counts = episode_rebuild.rebuild(conn)
    conn.commit()
    assert counts == {"rebuilt": 1, "skipped": 0, "unchanged": 0}
    metadata = json.loads(conn.execute("SELECT metadata_json FROM memories WHERE memory_id=?",
                                       (episode.memory_id,)).fetchone()[0])
    assert metadata["consolidation"]["narrative_status"] == "pending"


def test_clean_removes_only_placeholders():
    assert episode_rebuild.clean("好呀 [对方发来一张图片，你这边打不开，看不到内容]") == "好呀"
    assert episode_rebuild.clean("[表情：一只猫在笑]") == "[表情：一只猫在笑]"  # a read sticker's description stays
    assert episode_rebuild.clean("[file name=a.pdf]") == "[file name=a.pdf]"


def test_retired_turn_events_only_show_when_the_event_layer_is_asked_for(store):
    put_event(store, "m1", COLD)
    turn = put_event(store, "turn:x", f"{COLD}\n你那边呢")
    turn_event_migration.migrate(store)

    def ids(**kwargs):
        page = store.list_memory_page(scope_id="scope-a", role_id="role-a", page=1, page_size=100, **kwargs)
        return {item.memory_id for item in page["records"]}, page["total"]
    default, total = ids()
    assert turn.memory_id not in default and total == len(default)
    events, total = ids(layers=("event",))
    assert turn.memory_id in events and total == len(events) == 2
    episodic, total = ids(layers=("episodic",))
    assert episodic == set() and total == 0
    with pytest.raises(ValueError):
        ids(layers=("nope",))
