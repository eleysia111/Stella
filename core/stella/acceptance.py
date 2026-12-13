from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .emotion import Appraisal, EmotionReducer
from .memory import BeliefExtractionRequest, BeliefExtractor, ConsolidationConfig, ConsolidationWorker, HashEmbeddingProvider, HybridRetriever, Lifecycle, MemoryLayer, MemoryPipeline, MemoryStore, MemoryTier, RelationshipSignal, ScopeKind
from .persona import PersonaContextAssembler


def _utc(offset_hours: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=offset_hours)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _cross_process_read(path: Path) -> dict[str, object]:
    package_root = str(Path(__file__).resolve().parents[1])
    code = """
import json, sys
sys.path.insert(0, sys.argv[2])
from stella.memory import MemoryStore
store = MemoryStore(sys.argv[1]).open()
records = store.list(scope_id='private', entity_ids=('user',))
print(json.dumps({'count': len(records), 'content': [item.content for item in records]}, ensure_ascii=False))
store.close()
"""
    environment = dict(os.environ)
    # The child must emit the same UTF-8 JSON that the parent decodes below;
    # otherwise a Chinese Windows locale can select a legacy console codec.
    environment["PYTHONIOENCODING"] = "utf-8"
    # The bundled runtime uses python312._pth and intentionally ignores PYTHONPATH.
    completed = subprocess.run(
        [sys.executable, "-c", code, str(path), package_root],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=environment,
        cwd=package_root,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"cross-process child failed: stdout={completed.stdout!r} stderr={completed.stderr!r}")
    return json.loads(completed.stdout)


class _AcceptanceBeliefProvider:
    def complete(self, _request):
        return json.dumps({"beliefs": [{"stance": "用户重视可验证的长期记忆", "confidence": 0.8, "evidence_ids": ["event-1"]}]}, ensure_ascii=False)


def run() -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="stella-acceptance-") as folder:
        root = Path(folder)
        store = MemoryStore(root / "stella.sqlite3").open()
        pipeline = MemoryPipeline(store)

        event = pipeline.ingest_event("用户在海边钓鱼", scope_id="private", entity_ids=("user",), idempotency_key="evt-1", event_id="event-1", provenance={"source_event_ids": ["event-1"]})
        replay = pipeline.ingest_event("用户在海边钓鱼", scope_id="private", entity_ids=("user",), idempotency_key="evt-1", event_id="event-1")
        assert event.memory_id == replay.memory_id
        # Close before the child opens the SQLite file. This also makes failed
        # acceptance runs clean up reliably on Windows.
        store.close()
        child = _cross_process_read(root / "stella.sqlite3")
        store.open()
        assert child["count"] == 1

        semantic = pipeline.remember_fact("用户喜欢海边钓鱼", scope_id="private", entity_ids=("user",), subject="user", predicate="likes", object_value="海边钓鱼")
        procedure = pipeline.remember_preference("先给结论再给细节", scope_id="private", entity_ids=("user",))
        session = pipeline.ingest_event("临时测试上下文", scope_id="private", entity_ids=("user",), layer=MemoryLayer.SESSION, tier=MemoryTier.HOT, expires_at=_utc(-1))
        assert session not in store.list(scope_id="private", entity_ids=("user",))
        assert session in store.list(scope_id="private", entity_ids=("user",), include_expired=True)
        worker_event = pipeline.ingest_event("需要后台巩固的事件", scope_id="private", entity_ids=("user",))
        worker = ConsolidationWorker(pipeline, config=ConsolidationConfig(min_age_seconds=0, retry_delay_seconds=0))
        worker_result = worker.process_once()
        worker_summary = store.find_consolidation_for_source(worker_event.memory_id)
        assert worker_result["consolidated"] >= 1 and worker_summary is not None
        manual_event = pipeline.ingest_event("需要手动巩固的事件", scope_id="private", entity_ids=("user",))
        promoted = pipeline.consolidate_due(scope_id="private")
        assert promoted and any(manual_event.memory_id in item.provenance.get("source_memory_ids", ()) for item in promoted)

        other = pipeline.remember_fact("另一个人的城市摄影", scope_id="private", entity_ids=("other",))
        structured = HybridRetriever(store).search("没有关键词的查询", scope_id="private", entity_ids=("user",))
        assert structured.status == "ready" and structured.route_mode == "structured_fallback"
        assert structured.items and all(item.record.memory_id != other.memory_id for item in structured.items)
        assert structured.items[0].citation["memory_id"]

        vector = HybridRetriever(store, embedding_provider=HashEmbeddingProvider())
        generation = vector.rebuild_index()
        vector_result = vector.search("海边钓鱼", scope_id="private", entity_ids=("user",))
        assert generation == 1 and vector_result.route_mode == "hybrid_vector"
        updated = pipeline.supersede(semantic.memory_id, replacement_content="用户最近更喜欢城市摄影", scope_id="private", entity_ids=("user",))
        assert store.get(semantic.memory_id).invalid_at is not None
        assert updated.memory_id != semantic.memory_id
        vector_result_after_update = vector.search("城市摄影", scope_id="private", entity_ids=("user",))
        assert vector_result_after_update.items[0].record.memory_id == updated.memory_id or vector_result_after_update.route_mode == "structured_fallback"

        belief_a = pipeline.update_belief(scope_id="private", observer_role_id="stella", subject_entity_id="user", stance="用户重视可靠性", confidence=.7, evidence_ids=(event.memory_id,))
        belief_b = pipeline.update_belief(scope_id="private", observer_role_id="stella", subject_entity_id="user", stance="用户也重视长期记忆", confidence=.8, evidence_ids=(updated.memory_id,))
        assert belief_b.previous and belief_b.previous["stance"] == belief_a.current["stance"]
        assert len(belief_b.history_summary) <= 2_000
        signal = RelationshipSignal("stella", "user", .8, .9, source_event_id="event-1")
        relationship_a = pipeline.apply_relationship(signal, scope_id="private")
        relationship_duplicate = pipeline.apply_relationship(signal, scope_id="private")
        assert relationship_a.evidence_count == 1 and relationship_duplicate.evidence_count == 1
        relationship_decay = pipeline.decay_relationship(scope_id="private", observer_role_id="stella", subject_entity_id="user", now=_utc(24), tau_days=1)
        assert relationship_decay and abs(relationship_decay.trust) < abs(relationship_a.trust)
        assert len(store.list_relationship_evidence(scope_id="private")) == 1

        emotion = EmotionReducer(store, decay_hours=1)
        t0 = _utc()
        appraisal = Appraisal("emotion-1", valence=.9, arousal=.7, relevance=1.0, social_cue=.6, occurred_at=t0)
        transition = emotion.reduce(appraisal, scope_id="private", role_id="stella", subject_entity_id="user", now=t0)
        duplicate_transition = emotion.reduce(appraisal, scope_id="private", role_id="stella", subject_entity_id="user", now=_utc(1))
        assert transition.current.joy > 0 and duplicate_transition.reasons == ("duplicate",)
        decayed = emotion.reduce(Appraisal("emotion-2", occurred_at=_utc(8)), scope_id="private", role_id="stella", subject_entity_id="user", now=_utc(8))
        assert 0 <= decayed.current.joy < transition.current.joy
        assert len(emotion.replay(scope_id="private", role_id="stella", subject_entity_id="user")) == 2

        context = PersonaContextAssembler(store, HybridRetriever(store), emotion.load).assemble(role_id="stella", scope_id="private", subject_entity_id="user", query="海边钓鱼")
        rendered = context.render(role_prompt="You are Stella.")
        assert context.memory_status == "ready" and "海边钓鱼" in rendered and "用户也重视长期记忆" in rendered

        belief_request = BeliefExtractionRequest("event-1", "用户重视长期记忆", "private", "stella", "user")
        belief_extractor = BeliefExtractor(_AcceptanceBeliefProvider(), model="acceptance")
        belief_ingest = belief_extractor.store_candidates(belief_request, pipeline, belief_extractor.extract(belief_request))
        assert belief_ingest.stored_count == 1 and store.get_belief(scope_id="private", observer_role_id="stella", subject_entity_id="user") is not None

        backup = store.backup(root / "backup.sqlite3")
        restored = MemoryStore(root / "restored.sqlite3").open()
        restored.restore(backup)
        assert restored.list(scope_id="private", entity_ids=("user",))
        assert any(item["action"] == "event_commit" for item in restored.list_audit())
        restored.close()
        store.close()
        return {
            "product": "stella",
            "passed": True,
            "checks": 16,
            "cross_process": True,
            "consolidation_worker": True,
            "belief_extraction": True,
            "layers": [layer.value for layer in MemoryLayer],
            "vector_generation": generation,
            "relationship_evidence": 1,
            "emotion_replay_events": 2,
            "sakura_dependency": False,
        }


def main() -> None:
    print(json.dumps(run(), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()

