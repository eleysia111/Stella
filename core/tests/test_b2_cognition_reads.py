from __future__ import annotations

import pytest

from stella.memory.models import BeliefState, FactRecord
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore


def _layer_counts(store: MemoryStore) -> list[tuple[str, int]]:
    with store.transaction() as tx:
        return [tuple(row) for row in tx.execute(
            "SELECT layer,count(*) FROM memories GROUP BY layer ORDER BY layer"
        ).fetchall()]


def test_belief_list_is_exact_role_and_scope_without_writes(tmp_path):
    store = MemoryStore(tmp_path / "beliefs.sqlite3", default_role_id="role-a").open()
    states = (
        ("scope-a", BeliefState("role-a", "entity-a", {"stance": "A"}, updated_at="2026-11-01T02:00:00Z")),
        ("scope-a", BeliefState("role-a", "entity-b", {"stance": "B"}, updated_at="2026-11-01T02:00:00Z")),
        ("scope-a", BeliefState("role-b", "entity-c", {"stance": "C"}, updated_at="2026-11-01T03:00:00Z")),
        ("scope-b", BeliefState("role-a", "entity-d", {"stance": "D"}, updated_at="2026-11-01T04:00:00Z")),
    )
    for scope_id, state in states:
        store.save_belief(state, scope_id=scope_id)
    before = _layer_counts(store)
    changes_before = store._ensure_open().total_changes

    result = store.list_beliefs(scope_id="scope-a", observer_role_id="role-a")
    repeated = store.list_beliefs(scope_id="scope-a", observer_role_id="role-a")

    assert [item.subject_entity_id for item in result] == ["entity-a", "entity-b"]
    assert repeated == result
    assert all(item.observer_role_id == "role-a" for item in result)
    assert _layer_counts(store) == before
    assert store._ensure_open().total_changes == changes_before
    store.close()


def test_visible_facts_are_exact_owner_entity_and_current(tmp_path):
    store = MemoryStore(tmp_path / "facts.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)
    own = pipeline.remember_fact(
        "A likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-a",
        subject="user", predicate="likes", object_value="tea",
    )
    other_role = pipeline.remember_fact(
        "B likes tea", scope_id="scope-a", entity_ids=("entity-a",), role_id="role-b",
        subject="user", predicate="likes", object_value="tea",
    )
    other_scope = pipeline.remember_fact(
        "A likes tea elsewhere", scope_id="scope-b", entity_ids=("entity-a",), role_id="role-a",
        subject="user", predicate="likes", object_value="scope-b-tea",
    )
    pipeline.remember_fact(
        "A likes coffee", scope_id="scope-a", entity_ids=("entity-b",), role_id="role-a",
        subject="user", predicate="likes", object_value="coffee",
    )
    before = _layer_counts(store)
    changes_before = store._ensure_open().total_changes

    visible = store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )
    repeated = store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )

    assert [item.memory_id for item in visible] == [own.memory_id]
    assert repeated == visible
    assert other_role.memory_id not in {item.memory_id for item in visible}
    assert other_scope.memory_id not in {item.memory_id for item in visible}
    assert store.has_visible_facts_for_other_role(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )
    assert not store.has_visible_facts_for_other_role(
        scope_id="scope-a", role_id="role-a", entity_id="entity-b",
    )
    assert _layer_counts(store) == before
    assert store._ensure_open().total_changes == changes_before
    store.close()


def test_visible_facts_exclude_every_inactive_shape(tmp_path):
    store = MemoryStore(tmp_path / "inactive-facts.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)

    def remember(label: str, *, role_id: str = "role-a"):
        return pipeline.remember_fact(
            f"fact {label}", scope_id="scope-a", entity_ids=("entity-a",), role_id=role_id,
            subject="user", predicate="status", object_value=label,
        )

    visible = remember("visible")
    invalid_fact = remember("fact-valid-to")
    invalid_memory = remember("memory-invalid-at")
    tombstoned = remember("tombstoned")
    expired = remember("expired")
    dormant = remember("dormant")
    sibling_invalid = remember("sibling-invalid", role_id="role-b")
    with store.transaction() as tx:
        tx.execute(
            "UPDATE facts SET valid_to='2026-11-01T00:00:00Z' WHERE memory_id=?",
            (invalid_fact.memory_id,),
        )
        tx.execute(
            "UPDATE memories SET invalid_at='2026-11-01T00:00:00Z' WHERE memory_id=?",
            (invalid_memory.memory_id,),
        )
        tx.execute("UPDATE memories SET lifecycle='tombstoned' WHERE memory_id=?", (tombstoned.memory_id,))
        tx.execute("UPDATE memories SET expires_at='2000-01-01T00:00:00Z' WHERE memory_id=?", (expired.memory_id,))
        tx.execute(
            "UPDATE memory_retention SET dormant_at='2026-11-01T00:00:00Z' WHERE memory_id=?",
            (dormant.memory_id,),
        )
        tx.execute(
            "UPDATE facts SET valid_to='2026-11-01T00:00:00Z' WHERE memory_id=?",
            (sibling_invalid.memory_id,),
        )
    before = _layer_counts(store)
    changes_before = store._ensure_open().total_changes

    result = store.list_visible_facts(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )

    assert [item.memory_id for item in result] == [visible.memory_id]
    assert not store.has_visible_facts_for_other_role(
        scope_id="scope-a", role_id="role-a", entity_id="entity-a",
    )
    assert _layer_counts(store) == before
    assert store._ensure_open().total_changes == changes_before
    store.close()


def test_cognition_models_reject_non_finite_json_before_write(tmp_path):
    store = MemoryStore(tmp_path / "non-finite.sqlite3", default_role_id="role-a").open()
    before = _layer_counts(store)

    with pytest.raises(ValueError, match="standard JSON"):
        FactRecord(
            fact_id="bad-fact", memory_id="missing", subject="user", predicate="score",
            object_value=float("nan"), valid_from="2026-11-01T00:00:00Z",
        )
    with pytest.raises(ValueError, match="standard JSON"):
        BeliefState("role-a", "entity-a", {"score": float("inf")})

    assert _layer_counts(store) == before
    assert store.list_beliefs(scope_id="scope-a", observer_role_id="role-a") == []
    store.close()
