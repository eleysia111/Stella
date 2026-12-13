"""Desktop K55: user facts are written in Chinese once — no ``user / likes`` twin."""
from __future__ import annotations

import json

import pytest

from stella import fact_dedupe_migration
from stella.memory.extraction import MemoryExtractionRequest, MemoryExtractor
from stella.memory.fact_dedupe import display_subject, negative
from stella.memory.models import FactRecord, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore
from stella.person_migration import MigrationError
from test_memory_retention_promotion import FakeProvider, add_episode, make_worker

AT = "2026-11-30T08:00:00Z"


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "k55.sqlite3", default_role_id="role-a").open()
    yield value
    value.close()


def old_fact(store, memory_id, subject, predicate, obj, *, entity="user", confidence=0.8, at=AT, scope="scope-a"):
    """A fact as written before K55 (no dedupe on the way in)."""
    record = MemoryRecord(
        memory_id=memory_id, scope_id=scope, content=f"{subject} {predicate} {obj}", layer=MemoryLayer.SEMANTIC,
        tier=MemoryTier.WARM, source="test", entity_ids=(entity,), created_at=at, updated_at=at, valid_at=at,
        confidence=confidence, provenance={"source_event_ids": [f"ev-{memory_id}"]}, role_id="role-a",
    )
    fact = FactRecord(fact_id=f"fact_{memory_id}", memory_id=memory_id, subject=subject, predicate=predicate,
                      object_value=obj, valid_from=at, confidence=confidence,
                      provenance={"memory_id": memory_id, "source_event_ids": [f"ev-{memory_id}"]})
    store.save_memory_with_fact(record, fact)
    return record


def valid_facts(store):
    return [fact for fact in store.list_facts() if store.get(fact.memory_id).invalid_at is None]


def real_data_shape(store):
    """The v1.2 data: two things said, each written twice, plus unrelated facts."""
    old_fact(store, "promoted_chicken", "用户", "喜欢", "烤鸡腿", confidence=0.7)
    old_fact(store, "mem_chicken", "user", "likes", "烤鸡腿", confidence=0.9, at="2026-11-30T08:00:11Z")
    old_fact(store, "promoted_rice", "用户", "想吃", "Stella 做的炒饭")
    old_fact(store, "mem_rice", "user", "likes", "Stella 做的炒饭", at="2026-11-30T08:00:11Z")
    old_fact(store, "promoted_city", "用户", "住在", "杭州")
    old_fact(store, "mem_cat", "user", "has", "一只橘猫")  # English, no Chinese twin
    old_fact(store, "promoted_hate", "用户", "讨厌", "香菜")
    old_fact(store, "mem_coriander", "user", "likes", "香菜")  # opposite polarity: not the same fact
    old_fact(store, "other_scope", "用户", "喜欢", "烤鸡腿", scope="scope-b")


def test_the_migration_merges_the_english_twins(store, tmp_path):
    real_data_shape(store)
    assert len(valid_facts(store)) == 9
    planned = fact_dedupe_migration.migrate(store, dry_run=True)
    assert (planned["state"], planned["merged"], planned["relabeled"]) == ("planned", 2, 2)
    assert len(valid_facts(store)) == 9  # a dry run changes nothing
    report = fact_dedupe_migration.migrate(store, backup_dir=tmp_path / "backups")
    assert (report["state"], report["merged"], report["relabeled"]) == ("migrated", 2, 2)
    assert (tmp_path / "backups" / "stella-pre-k55.sqlite3").exists()
    facts = {fact.memory_id: fact for fact in valid_facts(store)}
    assert len(facts) == 7 and "mem_chicken" not in facts and "mem_rice" not in facts
    chicken = facts["promoted_chicken"]
    assert chicken.subject == "用户" and chicken.confidence == 0.9  # the higher of the two
    assert "ev-mem_chicken" in chicken.provenance["source_event_ids"]
    merged = store.get("mem_chicken")
    assert merged.metadata["invalid_reason"] == "k55_merged" and merged.metadata["merged_into"] == "promoted_chicken"
    assert store.list_facts(memory_id="mem_chicken", include_invalidated=True)[0].valid_to is not None
    # Unpaired English subjects are relabeled; the opposite-polarity fact stays its own.
    assert facts["mem_cat"].subject == "用户" and facts["mem_coriander"].subject == "用户"
    assert facts["mem_coriander"].predicate == "likes" and "promoted_hate" in facts
    assert not any(fact.subject == "user" for fact in valid_facts(store))
    # Once only.
    assert fact_dedupe_migration.migrate(store, backup_dir=tmp_path / "backups")["state"] == "done"


def test_nothing_to_do_needs_no_backup(store, tmp_path):
    old_fact(store, "promoted_city", "用户", "住在", "杭州")
    report = fact_dedupe_migration.migrate(store, backup_dir=tmp_path / "backups")
    assert (report["merged"], report["relabeled"]) == (0, 0)
    assert not (tmp_path / "backups").exists()


def test_a_failed_backup_changes_nothing(store, tmp_path, monkeypatch):
    real_data_shape(store)

    def broken(_target):
        raise OSError("disk full")
    monkeypatch.setattr(store, "backup", broken)
    with pytest.raises(MigrationError, match="backup_failed"):
        fact_dedupe_migration.migrate(store, backup_dir=tmp_path / "backups")
    assert len(valid_facts(store)) == 9
    assert fact_dedupe_migration.migrate(store, dry_run=True)["state"] == "planned"


# ---- new writes ---------------------------------------------------------------------------
def extract(store, response, *, entity="user", source_event_id="turn-1"):
    extractor = MemoryExtractor(FakeProvider(response), model="test-model")
    request = MemoryExtractionRequest(source_event_id=source_event_id, text="我最喜欢吃烤鸡腿了",
                                      scope_id="scope-a", entity_ids=(entity,), role_id="role-a")
    return extractor.extract_and_store(request, MemoryPipeline(store))


def test_a_missing_subject_is_written_as_user_not_the_id(store):
    extract(store, {"memories": [{"memory_type": "semantic", "content": "用户喜欢烤鸡腿",
                                  "predicate": "喜欢", "object": "烤鸡腿"}]})
    facts = valid_facts(store)
    assert [(fact.subject, fact.predicate, fact.object_value) for fact in facts] == [("用户", "喜欢", "烤鸡腿")]


def test_both_paths_on_the_same_sentence_leave_one_chinese_fact(store):
    # The promotion path first, as in the real data.
    episode, _source = add_episode(store, "k55", entity_ids=("user",))
    provider = FakeProvider({"memories": [{"memory_type": "semantic", "content": "用户喜欢烤鸡腿", "subject": "用户",
                                           "predicate": "喜欢", "object": "烤鸡腿", "confidence": 0.7}]})
    make_worker(store, provider).process_once()
    promoted = [fact for fact in valid_facts(store) if fact.object_value == "烤鸡腿"]
    assert [(fact.subject, fact.predicate) for fact in promoted] == [("用户", "喜欢")]
    # Then extraction, the old way: an English predicate and no subject.
    extract(store, {"memories": [{"memory_type": "semantic", "content": "User likes grilled drumsticks",
                                  "predicate": "likes", "object": "烤鸡腿", "confidence": 0.9}]})
    facts = [fact for fact in valid_facts(store) if fact.object_value == "烤鸡腿"]
    assert len(facts) == 1 and facts[0].subject == "用户" and facts[0].predicate == "喜欢"
    assert facts[0].confidence == 0.9 and facts[0].provenance.get("merged_sources")
    # The same extraction replayed adds nothing more.
    extract(store, {"memories": [{"memory_type": "semantic", "content": "User likes grilled drumsticks",
                                  "predicate": "likes", "object": "烤鸡腿", "confidence": 0.9}]})
    again = [fact for fact in valid_facts(store) if fact.object_value == "烤鸡腿"]
    assert len(again) == 1 and again[0].provenance["merged_sources"] == facts[0].provenance["merged_sources"]


def test_extraction_first_then_promotion_also_leaves_one(store):
    extract(store, {"memories": [{"memory_type": "semantic", "content": "用户想吃炒饭",
                                  "predicate": "想吃", "object": "Stella 做的炒饭"}]})
    add_episode(store, "k55b", entity_ids=("user",))
    provider = FakeProvider({"memories": [{"memory_type": "semantic", "content": "用户想吃炒饭", "subject": "用户",
                                           "predicate": "喜欢", "object": "Stella 做的炒饭"}]})
    make_worker(store, provider).process_once()
    assert len([fact for fact in valid_facts(store) if fact.object_value == "Stella 做的炒饭"]) == 1


def test_opposite_polarity_is_never_merged(store):
    extract(store, {"memories": [{"memory_type": "semantic", "content": "用户讨厌香菜",
                                  "predicate": "讨厌", "object": "香菜"}]})
    extract(store, {"memories": [{"memory_type": "semantic", "content": "用户喜欢香菜",
                                  "predicate": "喜欢", "object": "香菜"}]}, source_event_id="turn-2")
    assert sorted(fact.predicate for fact in valid_facts(store)) == ["喜欢", "讨厌"]


def test_another_person_keeps_their_own_fact(store):
    extract(store, {"memories": [{"memory_type": "semantic", "content": "用户喜欢烤鸡腿",
                                  "predicate": "喜欢", "object": "烤鸡腿"}]})
    extract(store, {"memories": [{"memory_type": "semantic", "content": "他喜欢烤鸡腿",
                                  "predicate": "喜欢", "object": "烤鸡腿"}]}, entity="wxid_friend",
            source_event_id="turn-3")
    subjects = sorted(fact.subject for fact in valid_facts(store))
    assert subjects == ["wxid_friend", "用户"]  # a contact's id is shown by the desktop as their name


def test_helpers():
    assert display_subject(None) == display_subject("user") == display_subject(" USER ") == "用户"
    assert display_subject("wxid_friend") == "wxid_friend" and display_subject("小明") == "小明"
    assert negative("讨厌") and negative("不喜欢") and negative("dislikes") and not negative("喜欢")
    assert not negative("likes") and not negative("想吃")


def test_the_prompt_asks_for_chinese():
    from stella.memory import extraction
    assert "short Chinese verb phrase" in extraction._SYSTEM_PROMPT and "never an internal id" in extraction._SYSTEM_PROMPT
    assert json.dumps(extraction._SYSTEM_PROMPT)
