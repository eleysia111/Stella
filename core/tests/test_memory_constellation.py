from __future__ import annotations

import hashlib
import math

import pytest

from stella.memory.constellation import LAYOUT_VERSION, build_constellation
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.store import MemoryStore


def _record(
    memory_id: str,
    layer: MemoryLayer,
    *,
    role_id: str = "role-a",
    scope_id: str = "scope-a",
    content: str | None = None,
    importance: float = 0.5,
    confidence: float = 0.8,
    lifecycle: Lifecycle = Lifecycle.ACTIVE,
    provenance: dict | None = None,
    metadata: dict | None = None,
    entity_ids: tuple[str, ...] = ("entity-a",),
    updated_at: str = "2026-10-31T00:00:00Z",
    invalid_at: str | None = None,
    expires_at: str | None = None,
) -> MemoryRecord:
    return MemoryRecord(
        memory_id=memory_id,
        scope_id=scope_id,
        role_id=role_id,
        content=content or f"Memory {memory_id}",
        layer=layer,
        tier=MemoryTier.HOT if layer is MemoryLayer.EVENT else MemoryTier.WARM,
        source="test",
        entity_ids=entity_ids,
        created_at=updated_at,
        updated_at=updated_at,
        valid_at=updated_at,
        invalid_at=invalid_at,
        expires_at=expires_at,
        importance=importance,
        confidence=confidence,
        lifecycle=lifecycle,
        provenance=provenance or {},
        metadata=metadata or {},
    )


def _event(store: MemoryStore, memory_id: str, event_id: str, **kwargs) -> MemoryRecord:
    record = _record(memory_id, MemoryLayer.EVENT, **kwargs)
    store.put_event(
        record,
        event_id=event_id,
        idempotency_key=f"constellation:{record.role_id}:{record.scope_id}:{event_id}",
        scope_id=record.scope_id,
        content_hash=hashlib.sha256(record.content.encode()).hexdigest(),
        occurred_at=record.created_at,
        payload={"source": "test"},
    )
    return record


def _graph(store: MemoryStore, **kwargs):
    role_id = kwargs.get("role_id", "role-a")
    scope_id = kwargs.get("scope_id", "scope-a")
    snapshot = store.constellation_snapshot(**kwargs)
    return build_constellation(snapshot, role_id=role_id, scope_id=scope_id)


def test_all_layers_have_stable_bounded_visuals_and_dormant_glow(tmp_path):
    store = MemoryStore(tmp_path / "visuals.sqlite3", default_role_id="role-a").open()
    try:
        layers = list(MemoryLayer)
        for index, layer in enumerate(layers):
            store.put(_record(
                f"node-{layer.value}",
                layer,
                content="  a\n\t b   " + "x" * 200,
                importance=0.6,
                confidence=0.5,
                updated_at=f"2026-10-{20 + index:02d}T00:00:00Z",
            ))
        with store.transaction() as tx:
            tx.execute(
                "UPDATE memory_retention SET dormant_at=? WHERE memory_id=?",
                ("2026-11-01T00:00:00Z", "node-episodic"),
            )

        first = _graph(store, scope_id="scope-a", role_id="role-a", limit=20, include_dormant=True)
        second = _graph(store, scope_id="scope-a", role_id="role-a", limit=20, include_dormant=True)
        assert first == second
        assert first["layout"] == {"version": LAYOUT_VERSION, "semantic_proximity": False}
        assert len(first["nodes"]) == 7
        expected_kinds = {
            "semantic": "star", "core_profile": "star", "procedural": "star", "belief": "star",
            "episodic": "planet", "event": "dust", "session": "dust",
        }
        radius_ranges = {"star": (0.20, 0.55), "planet": (0.55, 0.78), "dust": (0.78, 1.00)}
        by_layer = {node["layer"]: node for node in first["nodes"]}
        for layer, node in by_layer.items():
            assert node["visual_kind"] == expected_kinds[layer]
            assert all(math.isfinite(node[axis]) and -1 <= node[axis] <= 1 for axis in ("x", "y", "z"))
            radius = math.sqrt(sum(node[axis] ** 2 for axis in ("x", "y", "z")))
            low, high = radius_ranges[node["visual_kind"]]
            assert low <= radius <= high
            assert len(node["label"]) == 160
            assert "\n" not in node["label"] and "\t" not in node["label"]
        assert by_layer["episodic"]["dormant"] is True
        assert by_layer["episodic"]["glow_weight"] == (0.8 * 0.6 + 0.2 * 0.5) * 0.35
        assert by_layer["episodic"]["drilldown"] == "evidence"
        assert by_layer["semantic"]["drilldown"] == "trace"
        assert by_layer["event"]["drilldown"] == "none"
    finally:
        store.close()


def test_layout_version_golden_coordinates_and_complete_edge_ids():
    records = [
        _record("event-a", MemoryLayer.EVENT),
        _record("semantic-a", MemoryLayer.SEMANTIC),
        _record("a|b", MemoryLayer.EVENT),
        _record("c", MemoryLayer.SEMANTIC),
        _record("a", MemoryLayer.EVENT),
        _record("b|c", MemoryLayer.SEMANTIC),
    ]
    snapshot = {
        "nodes": [{
            "record": record,
            "retention": "short" if record.layer is MemoryLayer.EVENT else "long",
            "retention_score": None,
            "dormant": False,
            "occurred_at": record.created_at,
        } for record in records],
        "edges": [
            ("extraction", "event-a", "semantic-a"),
            ("extraction", "a|b", "c"),
            ("extraction", "a", "b|c"),
        ],
        "total_estimate": len(records),
    }

    graph = build_constellation(snapshot, role_id="role-a", scope_id="scope-a")
    event = next(node for node in graph["nodes"] if node["id"] == "event-a")
    assert (event["x"], event["y"], event["z"]) == pytest.approx((
        -0.7738250919624401,
        -0.1653315118211652,
        0.3879411858229897,
    ), rel=0, abs=1e-15)
    edge_ids = {
        (edge["source"], edge["target"]): edge["id"]
        for edge in graph["edges"]
    }
    assert edge_ids[("event-a", "semantic-a")] == "edge_edab9b8f7505fbf82070a951a2a3eb94"
    assert edge_ids[("a|b", "c")] != edge_ids[("a", "b|c")]


def test_table_only_and_provenance_only_consolidation_sources_are_independent(tmp_path):
    store = MemoryStore(tmp_path / "consolidation-sources.sqlite3", default_role_id="role-a").open()
    try:
        event = _event(store, "event-a", "event-id-a")
        table_only = _record("episode-table", MemoryLayer.EPISODIC)
        provenance_only = _record(
            "episode-provenance",
            MemoryLayer.EPISODIC,
            provenance={"source_memory_ids": [event.memory_id]},
        )
        store.put(table_only)
        store.put(provenance_only)
        with store.transaction() as tx:
            tx.execute(
                "INSERT INTO consolidation_sources VALUES(?,?,?,?)",
                (event.memory_id, table_only.memory_id, "job-a", "2026-11-01T00:00:00Z"),
            )

        graph = _graph(store, scope_id="scope-a", role_id="role-a", limit=10)
        assert {(edge["kind"], edge["source"], edge["target"]) for edge in graph["edges"]} == {
            ("consolidation", event.memory_id, table_only.memory_id),
            ("consolidation", event.memory_id, provenance_only.memory_id),
        }
    finally:
        store.close()


def test_snapshot_sort_tiebreakers_and_entity_values_are_stable(tmp_path):
    store = MemoryStore(tmp_path / "sort-entities.sqlite3", default_role_id="role-a").open()
    try:
        store.put(_record(
            "b-old",
            MemoryLayer.SEMANTIC,
            entity_ids=("entity-z", "entity-a", "entity-z"),
        ))
        store.put(_record("a-old", MemoryLayer.SEMANTIC))
        store.put(_record(
            "z-new",
            MemoryLayer.SEMANTIC,
            updated_at="2026-11-01T00:00:00Z",
        ))

        graph = _graph(store, scope_id="scope-a", role_id="role-a", limit=10)
        assert [node["id"] for node in graph["nodes"]] == ["z-new", "a-old", "b-old"]
        b_old = next(node for node in graph["nodes"] if node["id"] == "b-old")
        assert b_old["entity_ids"] == ["entity-a", "entity-z"]
    finally:
        store.close()


def test_promotion_and_marked_extraction_coexist_without_unmarked_fabrication(tmp_path):
    store = MemoryStore(tmp_path / "promotion-extraction.sqlite3", default_role_id="role-a").open()
    try:
        event = _event(store, "event-a", "event-id-a")
        episode = _record("episode-a", MemoryLayer.EPISODIC)
        promoted_and_extracted = _record(
            "semantic-both",
            MemoryLayer.SEMANTIC,
            provenance={"source_event_ids": ["event-id-a"], "extraction_schema": "v1"},
        )
        unmarked = _record(
            "semantic-unmarked",
            MemoryLayer.SEMANTIC,
            provenance={"source_memory_ids": [event.memory_id]},
        )
        for record in (episode, promoted_and_extracted, unmarked):
            store.put(record)
        with store.transaction() as tx:
            tx.execute(
                "INSERT INTO memory_promotions VALUES(?,?,?)",
                (promoted_and_extracted.memory_id, episode.memory_id, "2026-11-01T00:00:00Z"),
            )

        graph = _graph(store, scope_id="scope-a", role_id="role-a", limit=10)
        edges = {(edge["kind"], edge["source"], edge["target"]) for edge in graph["edges"]}
        assert ("promotion", episode.memory_id, promoted_and_extracted.memory_id) in edges
        assert ("extraction", event.memory_id, promoted_and_extracted.memory_id) in edges
        assert all(edge[2] != unmarked.memory_id for edge in edges)
    finally:
        store.close()


def test_missing_retention_and_invalid_dormant_time_fail_closed(tmp_path):
    store = MemoryStore(tmp_path / "invalid-retention.sqlite3", default_role_id="role-a").open()
    try:
        store.put(_record("node-a", MemoryLayer.SEMANTIC))
        with store.transaction() as tx:
            tx.execute(
                "UPDATE memory_retention SET dormant_at='not-a-time' WHERE memory_id='node-a'"
            )
        with pytest.raises(ValueError, match="timestamp"):
            store.constellation_snapshot(
                scope_id="scope-a", role_id="role-a", include_dormant=True,
            )

        with store.transaction() as tx:
            tx.execute("DELETE FROM memory_retention WHERE memory_id='node-a'")
        with pytest.raises(ValueError, match="missing retention"):
            store.constellation_snapshot(scope_id="scope-a", role_id="role-a")
    finally:
        store.close()


def test_snapshot_uses_one_sqlite_read_transaction_across_queries(tmp_path):
    path = tmp_path / "read-snapshot.sqlite3"
    store = MemoryStore(path, default_role_id="role-a").open()
    writer = MemoryStore(path, default_role_id="role-a").open()
    try:
        store.put(_record("initial", MemoryLayer.SEMANTIC))
        inserted_between_queries = False

        def insert_after_count(statement: str) -> None:
            nonlocal inserted_between_queries
            if inserted_between_queries or "SELECT m.*,r.retention" not in statement:
                return
            inserted_between_queries = True
            writer.put(_record("late-arrival", MemoryLayer.SEMANTIC))

        connection = store._ensure_open()
        connection.set_trace_callback(insert_after_count)
        try:
            snapshot = store.constellation_snapshot(scope_id="scope-a", role_id="role-a")
        finally:
            connection.set_trace_callback(None)

        assert inserted_between_queries is True
        assert snapshot["total_estimate"] == 1
        assert [item["record"].memory_id for item in snapshot["nodes"]] == ["initial"]
        later = writer.constellation_snapshot(scope_id="scope-a", role_id="role-a")
        assert later["total_estimate"] == 2
    finally:
        writer.close()
        store.close()


def test_snapshot_is_exact_role_scope_current_data_and_uses_only_source_edges(tmp_path):
    store = MemoryStore(tmp_path / "isolation.sqlite3", default_role_id="role-a").open()
    try:
        event = _event(store, "event-a", "event-id-a")
        episode = _record(
            "episode-a",
            MemoryLayer.EPISODIC,
            lifecycle=Lifecycle.CONSOLIDATED,
            provenance={"source_memory_ids": [event.memory_id]},
        )
        store.put(episode)
        promoted = _record(
            "semantic-promoted",
            MemoryLayer.SEMANTIC,
            provenance={"source_memory_ids": [event.memory_id], "promotion_schema": "v1"},
        )
        store.put(promoted)
        extracted = _record(
            "semantic-extracted",
            MemoryLayer.SEMANTIC,
            provenance={"source_event_ids": ["event-id-a"], "extraction_schema": "v1"},
            metadata={"extraction": {"schema": "v1"}},
        )
        store.put(extracted)
        with store.transaction() as tx:
            tx.execute(
                "INSERT INTO consolidation_sources VALUES(?,?,?,?)",
                (event.memory_id, episode.memory_id, "job-a", "2026-11-01T00:00:00Z"),
            )
            tx.execute(
                "INSERT INTO memory_promotions VALUES(?,?,?)",
                (promoted.memory_id, episode.memory_id, "2026-11-01T00:00:00Z"),
            )

        hidden_role_event = _event(
            store, "event-other-role", "event-other-role-id", role_id="role-b"
        )
        hidden_scope_event = _event(
            store, "event-other-scope", "event-other-scope-id", scope_id="scope-b"
        )
        hidden_role_semantic = _record(
            "semantic-other-role", MemoryLayer.SEMANTIC, role_id="role-b"
        )
        store.put(hidden_role_semantic)
        with store.transaction() as tx:
            tx.execute(
                "INSERT INTO consolidation_sources VALUES(?,?,?,?)",
                (hidden_role_event.memory_id, episode.memory_id, "cross-role-job", "2026-11-01T00:00:00Z"),
            )
            tx.execute(
                "INSERT INTO consolidation_sources VALUES(?,?,?,?)",
                (hidden_scope_event.memory_id, episode.memory_id, "cross-scope-job", "2026-11-01T00:00:00Z"),
            )
            tx.execute(
                "INSERT INTO memory_promotions VALUES(?,?,?)",
                (hidden_role_semantic.memory_id, episode.memory_id, "2026-11-01T00:00:00Z"),
            )
        store.put(_record("candidate", MemoryLayer.SEMANTIC, lifecycle=Lifecycle.CANDIDATE))
        store.put(_record("tombstoned", MemoryLayer.SEMANTIC, lifecycle=Lifecycle.TOMBSTONED))
        store.put(_record("invalid", MemoryLayer.SEMANTIC, invalid_at="2026-11-01T00:00:00Z"))
        store.put(_record("expired", MemoryLayer.SEMANTIC, expires_at="2026-10-01T00:00:00Z"))

        graph = _graph(store, scope_id="scope-a", role_id="role-a", limit=100)
        ids = {node["id"] for node in graph["nodes"]}
        assert ids == {event.memory_id, episode.memory_id, promoted.memory_id, extracted.memory_id}
        assert graph["edges"] == sorted(graph["edges"], key=lambda edge: (edge["kind"], edge["source"], edge["target"]))
        assert {(edge["kind"], edge["source"], edge["target"]) for edge in graph["edges"]} == {
            ("consolidation", event.memory_id, episode.memory_id),
            ("promotion", episode.memory_id, promoted.memory_id),
            ("extraction", event.memory_id, extracted.memory_id),
        }
        assert all(edge["source"] in ids and edge["target"] in ids for edge in graph["edges"])
        assert "other-role" not in str(graph) and "other-scope" not in str(graph)
    finally:
        store.close()


def test_dormant_filter_node_truncation_and_low_priority_insert_keep_existing_layout(tmp_path):
    store = MemoryStore(tmp_path / "bounded.sqlite3", default_role_id="role-a").open()
    try:
        for memory_id, importance in (("high-a", 0.9), ("high-b", 0.8), ("dormant", 0.7)):
            store.put(_record(memory_id, MemoryLayer.EPISODIC, importance=importance))
        with store.transaction() as tx:
            tx.execute(
                "UPDATE memory_retention SET dormant_at=? WHERE memory_id='dormant'",
                ("2026-11-01T00:00:00Z",),
            )

        before = _graph(store, scope_id="scope-a", role_id="role-a", limit=2)
        assert [node["id"] for node in before["nodes"]] == ["high-a", "high-b"]
        assert before["total_estimate"] == 2
        assert before["truncated"] is False

        store.put(_record("low", MemoryLayer.SEMANTIC, importance=0.01))
        after = _graph(store, scope_id="scope-a", role_id="role-a", limit=2)
        assert after["total_estimate"] == 3
        assert after["truncated"] is True
        assert after["nodes"] == before["nodes"]

        included = _graph(store, scope_id="scope-a", role_id="role-a", limit=10, include_dormant=True)
        dormant = next(node for node in included["nodes"] if node["id"] == "dormant")
        assert dormant["dormant"] is True
    finally:
        store.close()


def test_edges_are_stably_limited_to_two_thousand():
    records = [_record(f"node-{index:03d}", MemoryLayer.SEMANTIC) for index in range(46)]
    snapshot = {
        "nodes": [{
            "record": record,
            "retention": "long",
            "retention_score": None,
            "dormant": False,
            "occurred_at": record.created_at,
        } for record in records],
        "edges": [
            ("extraction", source.memory_id, target.memory_id)
            for source in records for target in records if source is not target
        ],
        "total_estimate": len(records),
    }
    graph = build_constellation(snapshot, role_id="role-a", scope_id="scope-a")
    assert graph["edge_total_estimate"] == 46 * 45
    assert len(graph["edges"]) == 2_000
    assert graph["edges_truncated"] is True
    assert graph["edges"] == sorted(graph["edges"], key=lambda edge: (edge["kind"], edge["source"], edge["target"]))


def test_repeated_snapshot_is_zero_write(tmp_path):
    store = MemoryStore(tmp_path / "zero-write.sqlite3", default_role_id="role-a").open()
    try:
        _event(store, "event-a", "event-id-a")
        with store.transaction() as tx:
            tx.execute(
                "INSERT INTO vector_index VALUES(?,?,?,?,?,?,?)",
                ("event-a", "hash", "v1", 1, "[0.1,0.2]", "hash-a", "2026-11-01T00:00:00Z"),
            )
        before = tuple(store._ensure_open().iterdump())
        first = _graph(store, scope_id="scope-a", role_id="role-a", limit=300)
        second = _graph(store, scope_id="scope-a", role_id="role-a", limit=300)
        after = tuple(store._ensure_open().iterdump())
        assert first == second
        assert after == before
    finally:
        store.close()
