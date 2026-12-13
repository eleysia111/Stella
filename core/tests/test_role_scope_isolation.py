from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from stella.memory.models import MemoryLayer, MemoryRecord, RelationshipState
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore
from stella.proactive.mood import MoodEngine


def layer_counts(store: MemoryStore) -> list[tuple[str, int]]:
    with store.transaction() as tx:
        return [(str(row[0]), int(row[1])) for row in tx.execute(
            "SELECT layer,count(*) FROM memories GROUP BY layer ORDER BY layer"
        ).fetchall()]


def test_null_role_migration_is_idempotent_and_preserves_layer_counts(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    store = MemoryStore(path, default_role_id="legacy-runtime").open()
    store.put(MemoryRecord(
        memory_id="legacy-event", scope_id="scope-a", content="legacy event",
        layer=MemoryLayer.EVENT, role_id="legacy-runtime",
    ))
    store.put(MemoryRecord(
        memory_id="legacy-semantic", scope_id="scope-b", content="legacy semantic",
        layer=MemoryLayer.SEMANTIC, role_id="legacy-runtime",
    ))
    legacy_event = store.get("legacy-event")
    assert legacy_event is not None
    assert store.put_vector(
        model="legacy-model", version="v1", record=legacy_event, vector=(0.1, 0.2),
        content_hash=hashlib.sha256(legacy_event.content.encode()).hexdigest(),
    )
    before = layer_counts(store)
    with store.transaction() as tx:
        tx.execute("UPDATE memories SET role_id=NULL")
        tx.execute("UPDATE vector_representations SET role_id=NULL")
        tx.execute("DELETE FROM role_scope_bindings")
        tx.execute("DELETE FROM role_context_roles")
        tx.execute("DELETE FROM role_scope_contract_migrations WHERE version='v1'")
    store.close()

    migrated = MemoryStore(path, default_role_id="selected-role").open()
    assert layer_counts(migrated) == before
    assert {record.role_id for record in migrated.list(include_dormant=True)} == {"selected-role"}
    assert migrated.role_scope_is_bound(role_id="selected-role", scope_id="scope-a")
    assert migrated.role_scope_is_bound(role_id="selected-role", scope_id="scope-b")
    _, migrated_vectors = migrated.vector_representation_rows(
        model="legacy-model", version="v1", scope_id="scope-a", role_id="selected-role",
    )
    assert len(migrated_vectors) == 2
    assert {row[0] for row in migrated_vectors} == {"legacy-event"}
    assert {row[6] for row in migrated_vectors} == {"selected-role"}
    assert migrated.vector_representation_rows(
        model="legacy-model", version="v1", scope_id="scope-a", role_id="legacy-runtime",
    )[1] == []
    first_contexts = migrated.list_role_contexts()
    migrated.close()

    reopened = MemoryStore(path, default_role_id="selected-role").open()
    assert layer_counts(reopened) == before
    assert reopened.list_role_contexts() == first_contexts
    assert reopened._ensure_open().execute(
        "SELECT count(*) FROM memories WHERE role_id IS NULL"
    ).fetchone()[0] == 0
    reopened.close()


def test_completed_legacy_migration_does_not_claim_new_scope_for_default_role(tmp_path):
    path = tmp_path / "future-scope.sqlite3"
    store = MemoryStore(path, default_role_id="role-a").open()
    store.put(MemoryRecord(
        memory_id="memory-a", scope_id="scope-a", role_id="role-a",
        content="role A", layer=MemoryLayer.SEMANTIC,
    ))
    assert store.role_scope_is_bound(role_id="role-a", scope_id="scope-a")
    store.close()

    reopened = MemoryStore(path, default_role_id="role-b").open()
    assert reopened.role_exists("role-b")
    assert not reopened.role_scope_is_bound(role_id="role-b", scope_id="scope-a")
    reopened.put(MemoryRecord(
        memory_id="memory-b", scope_id="scope-b", role_id="role-b",
        content="role B", layer=MemoryLayer.SEMANTIC,
    ))
    assert reopened.role_scope_is_bound(role_id="role-b", scope_id="scope-b")
    assert not reopened.role_scope_is_bound(role_id="role-b", scope_id="scope-a")
    assert reopened.role_scope_is_bound(role_id="role-a", scope_id="scope-a")
    reopened.close()


def test_reads_deduplication_and_consolidation_are_exact_role_only(tmp_path):
    store = MemoryStore(tmp_path / "isolation.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)
    event_a = pipeline.ingest_event(
        "same statement", scope_id="shared-scope", entity_ids=("entity-a",),
        role_id="role-a", deduplicate=True,
    )
    event_b = pipeline.ingest_event(
        "same statement", scope_id="shared-scope", entity_ids=("entity-a",),
        role_id="role-b", deduplicate=True,
    )
    assert event_a.memory_id != event_b.memory_id
    assert [item.memory_id for item in store.list(scope_id="shared-scope", role_id="role-a")] == [event_a.memory_id]
    assert [item.memory_id for item in store.list(scope_id="shared-scope", role_id="role-b")] == [event_b.memory_id]

    summary = pipeline.consolidate_event(
        event_a.memory_id,
        job_id="role-a-consolidation",
        eligible_before="9999-12-31T23:59:59Z",
    )
    assert summary.role_id == "role-a"
    assert summary.provenance["source_memory_ids"] == [event_a.memory_id]
    assert store.get(event_b.memory_id).lifecycle.value == "active"
    store.close()


def test_first_role_owned_writes_register_role_scope_pairs(tmp_path):
    store = MemoryStore(tmp_path / "registration.sqlite3", default_role_id="role-a").open()
    store.put(MemoryRecord(
        memory_id="memory-b", scope_id="scope-b", role_id="role-b",
        content="role B", layer=MemoryLayer.SEMANTIC,
    ))
    store.save_relationship(RelationshipState(
        "role-c", "entity-c", trust=0.4,
    ), scope_id="scope-c")
    assert store.role_scope_is_bound(role_id="role-b", scope_id="scope-b")
    assert store.role_scope_is_bound(role_id="role-c", scope_id="scope-c")

    hidden = store.get("memory-b")
    with store.transaction() as tx:
        tx.execute("UPDATE memories SET role_id=NULL WHERE memory_id=?", (hidden.memory_id,))
    assert store.list(scope_id="scope-b", role_id="role-b") == []
    store.close()


def test_memory_upsert_cannot_change_owner_boundary(tmp_path):
    store = MemoryStore(tmp_path / "owner-boundary.sqlite3", default_role_id="role-a").open()
    original = MemoryRecord(
        memory_id="owned-memory", scope_id="scope-a", role_id="role-a",
        content="owned", layer=MemoryLayer.SEMANTIC,
    )
    store.put(original)

    with pytest.raises(ValueError, match="owner boundary"):
        store.put(replace(original, role_id="role-b"))
    with pytest.raises(ValueError, match="owner boundary"):
        store.put(replace(original, scope_id="scope-b"))

    assert store.get(original.memory_id) == original
    assert not store.role_scope_is_bound(role_id="role-b", scope_id="scope-a")
    assert not store.role_scope_is_bound(role_id="role-a", scope_id="scope-b")
    store.close()


def test_event_idempotency_key_cannot_replay_across_scopes(tmp_path):
    store = MemoryStore(tmp_path / "event-scope.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)
    first = pipeline.ingest_event(
        "same content", scope_id="scope-a", role_id="role-a",
        idempotency_key="shared-key", event_id="event-a",
    )

    with pytest.raises(ValueError, match="another role or scope"):
        pipeline.ingest_event(
            "same content", scope_id="scope-b", role_id="role-a",
            idempotency_key="shared-key", event_id="event-b",
        )

    assert store.list(scope_id="scope-a", role_id="role-a") == [first]
    assert store.list(scope_id="scope-b", role_id="role-a") == []
    store.close()


def test_event_occurrence_times_do_not_cross_role_or_scope(tmp_path):
    store = MemoryStore(tmp_path / "event-times.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)
    own = pipeline.ingest_event(
        "own event", scope_id="scope-a", role_id="role-a",
        idempotency_key="own-key", event_id="own-event", occurred_at="2026-01-01T00:00:00Z",
    )
    pipeline.ingest_event(
        "other role", scope_id="scope-a", role_id="role-b",
        idempotency_key="other-role-key", event_id="other-role-event",
        occurred_at="2025-01-01T00:00:00Z",
    )
    pipeline.ingest_event(
        "other scope", scope_id="scope-b", role_id="role-a",
        idempotency_key="other-scope-key", event_id="other-scope-event",
        occurred_at="2024-01-01T00:00:00Z",
    )
    target = MemoryRecord(
        memory_id="target", scope_id="scope-a", role_id="role-a",
        content="target", layer=MemoryLayer.SEMANTIC,
    )
    store.put(target)

    assert store.event_occurrence_times(
        [target.memory_id], scope_id="scope-a", role_id="role-a",
        source_event_ids={target.memory_id: ("other-role-event", "other-scope-event")},
    ) == {}
    assert store.event_occurrence_times(
        [target.memory_id], scope_id="scope-a", role_id="role-a",
        source_memory_ids={target.memory_id: (own.memory_id,)},
    ) == {target.memory_id: "2026-01-01T00:00:00Z"}
    store.close()


def test_extraction_recovery_uses_role_specific_checkpoints(tmp_path):
    store = MemoryStore(tmp_path / "recovery.sqlite3", default_role_id="role-a").open()
    pipeline = MemoryPipeline(store)
    with store.transaction() as tx:
        tx.execute(
            "INSERT INTO service_checkpoints VALUES('extraction_reconcile',?,?)",
            ("2000-01-01T00:00:00Z", "2000-01-01T00:00:00Z"),
        )
    for role_id, event_id in (("role-a", "recover-a"), ("role-b", "recover-b")):
        pipeline.ingest_event(
            f"message for {role_id}", scope_id="scope-a", role_id=role_id,
            entity_ids=("entity-a",), source="user_message",
            idempotency_key=f"recover-key-{role_id}", event_id=event_id,
        )

    assert store.recover_unqueued_extraction_jobs(
        role_id="role-a", memory_enabled=True, belief_enabled=False,
        now="2100-01-01T00:00:00Z",
    ) == {"memory": 1, "belief": 0}
    jobs = store.list_extraction_jobs(kind="memory")
    assert [job["request"]["role_id"] for job in jobs] == ["role-a"]
    assert store.recover_unqueued_extraction_jobs(
        role_id="role-b", memory_enabled=True, belief_enabled=False,
        now="2100-01-01T00:00:00Z",
    ) == {"memory": 1, "belief": 0}
    with store.transaction() as tx:
        checkpoints = {row[0] for row in tx.execute(
            "SELECT checkpoint_id FROM service_checkpoints WHERE checkpoint_id LIKE 'extraction_reconcile:%'"
        ).fetchall()}
    assert checkpoints == {"extraction_reconcile:role-a", "extraction_reconcile:role-b"}
    store.close()


@pytest.mark.parametrize(
    "kind,owner_field",
    [("memory", "role_id"), ("belief", "observer_role_id")],
)
def test_extraction_claim_is_partitioned_by_request_role(tmp_path, kind, owner_field):
    store = MemoryStore(tmp_path / f"claim-{kind}.sqlite3", default_role_id="role-a").open()
    for role_id in ("role-b", "role-a"):
        store.enqueue_extraction_job(
            kind=kind,
            source_event_id=f"{kind}-{role_id}",
            request={owner_field: role_id, "scope_id": "scope-a"},
        )

    claimed_a = store.claim_extraction_job(kind=kind, role_id="role-a")
    claimed_b = store.claim_extraction_job(kind=kind, role_id="role-b")
    assert claimed_a is not None and claimed_a["request"][owner_field] == "role-a"
    assert claimed_b is not None and claimed_b["request"][owner_field] == "role-b"
    store.close()


def test_first_mood_projection_registers_role_scope_pair(tmp_path):
    store = MemoryStore(tmp_path / "mood-registration.sqlite3", default_role_id="role-a").open()
    MoodEngine(store, role_id="role-b").snapshot(
        scope_id="scope-b", subject_entity_id="entity-b", day_key="2026-11-01",
        relationship=None,
    )
    assert store.role_scope_is_bound(role_id="role-b", scope_id="scope-b")
    store.close()
