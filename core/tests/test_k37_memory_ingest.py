"""Desktop K37: one source event per message, no placeholders in memory, micro-story backfill."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.media.unavailable import mark_media_status
from stella.memory.consolidation import ConsolidationConfig, ConsolidationWorker
from stella.memory.extraction import extraction_request
from stella.memory.models import Lifecycle, MemoryLayer, MemoryRecord, MemoryTier
from stella.memory.narrative import ConsolidationNarrativeGenerator
from stella.memory.pipeline import MemoryPipeline
from stella.memory.store import MemoryStore
from stella.runtime import StellaConfig, StellaRuntime
from stella import turn_event_migration
from stella.turns import combine_turn

PNG = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
FRIEND = "wxid_friend"


def message(message_id: str, text: str = "", *, sticker: str | None = None, description: str = "",
            second: int = 0) -> NormalizedInbound:
    attachments = ()
    if sticker is not None:
        metadata = {"media_available": bool(sticker)}
        if not sticker:
            metadata["media_preparation_error"] = "download_failed"
        if description:
            metadata["description"] = description
        attachments = (MediaAttachment(kind=MediaKind.STICKER, url=sticker, mime_type="image/png", metadata=metadata),)
    inbound = NormalizedInbound(
        message_id=message_id, scope_id="wechatauto", entity_id=FRIEND, text=text, attachments=attachments,
        received_at=f"2026-12-04T01:00:{second:02d}+00:00", sender_id=FRIEND, conversation_kind="private",
        metadata={"conversation_id": FRIEND})
    return mark_media_status(inbound)


@pytest.fixture
def runtime(tmp_path):
    value = StellaRuntime(StellaConfig(data_dir=Path(tmp_path)))
    yield value
    value.close()


def event_rows(runtime):
    return runtime.store._ensure_open().execute(
        "SELECT e.event_id, m.content FROM events e JOIN memories m ON m.memory_id=e.memory_id "
        "WHERE m.source='user_message' ORDER BY e.event_id").fetchall()


# ---- 1. one source event per message ----------------------------------------------------------
def test_a_turn_of_three_messages_writes_three_source_events_and_no_turn_event(runtime):
    turn = (message("m1", "今天去爬山了", second=1), message("m2", "山顶风很大", second=2),
            message("m3", "下山吃了碗面", second=3))
    runtime.handle_turn(turn)
    rows = event_rows(runtime)
    assert [row[0] for row in rows] == ["m1", "m2", "m3"]
    assert not any(row[0].startswith("turn:") for row in rows)

    episodes = runtime.pipeline.consolidate_due(scope_id="wechatauto")
    assert len(episodes) == 1
    content = episodes[0].content
    for sentence in ("今天去爬山了", "山顶风很大", "下山吃了碗面"):
        assert content.count(sentence) == 1, content
    statements = [item for item in re.split("[；\n]", content) if item]
    assert len(statements) == len(set(statements)) == 3


# ---- 2. placeholders stay out of events and memories --------------------------------------------
@pytest.mark.parametrize("url", [PNG, ""])  # read but undescribed / could not be opened
def test_a_sticker_only_message_writes_no_event(runtime, url):
    only = message("m-sticker", sticker=url)
    assert only.prompt_text()  # the placeholder is still in the conversation history
    runtime.handle_turn((only,))
    assert event_rows(runtime) == []
    history = runtime.store._ensure_open().execute(
        "SELECT text FROM conversation_messages WHERE message_id='m-sticker'").fetchone()
    assert history is not None and "表情" in history[0]


def test_text_with_a_placeholder_keeps_the_text_only_and_a_read_sticker_keeps_its_description(runtime):
    runtime.handle_turn((message("m-mixed", "哈哈哈", sticker=""), message("m-read", sticker=PNG, description="一只翻白眼的猫", second=1)))
    rows = dict(event_rows(runtime))
    assert rows == {"m-mixed": "哈哈哈", "m-read": "[表情：一只翻白眼的猫]"}
    assert not any("打不开" in text or "对方发来" in text for text in rows.values())


def test_extraction_reads_memory_text_and_cites_the_message_events():
    turn = (message("m1", "周末搬家", sticker=""), message("m2", "累坏了", second=1))
    request = extraction_request(turn, source_event_id=combine_turn(turn).message_id, scope_id="wechatauto",
                                 role_id="shiroha")
    assert request.text == "周末搬家\n累坏了"
    assert request.evidence_event_ids == ("m1", "m2")
    again = type(request).from_job_payload(request.source_event_id, request.to_job_payload())
    assert again.evidence_event_ids == ("m1", "m2")


# ---- old turn: events are kept and leave consolidation --------------------------------------------
def put_event(store: MemoryStore, event_id: str, content: str, *, at: str = "2026-01-01T00:00:00Z",
              entity: str = "entity-a") -> MemoryRecord:
    record = MemoryRecord(memory_id=f"mem-{event_id.replace(':', '-')}", scope_id="scope-a", content=content,
                          layer=MemoryLayer.EVENT, tier=MemoryTier.HOT, source="user_message",
                          entity_ids=(entity,), created_at=at, updated_at=at, valid_at=at, role_id="role-a")
    store.put_event(record, event_id=event_id, idempotency_key=f"source-event:{event_id}", scope_id=record.scope_id,
                    content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(), occurred_at=at,
                    payload={"source": "user_message"})
    return record


@pytest.fixture
def store(tmp_path):
    value = MemoryStore(tmp_path / "k37.sqlite3", default_role_id="role-a").open()
    yield value
    value.close()


def test_migration_marks_old_turn_events_once_with_a_backup_and_consolidation_skips_them(store, tmp_path):
    put_event(store, "m1", "去看海")
    put_event(store, "m2", "海风很冷")
    turn = put_event(store, "turn:abc", "去看海\n海风很冷")

    planned = turn_event_migration.migrate(store, dry_run=True)
    assert planned["state"] == "planned" and planned["turn_events"] == 1 and planned["turn_events_unconsolidated"] == 1
    assert not store.get(turn.memory_id).metadata.get("consolidation_excluded")

    backups = tmp_path / "backups"
    report = turn_event_migration.migrate(store, backup_dir=backups)
    assert report["state"] == "migrated" and report["turn_events"] == 1
    assert (backups / turn_event_migration.BACKUP_NAME).exists()
    kept = store.get(turn.memory_id)
    assert kept is not None and kept.metadata["consolidation_excluded"] == "k37_duplicate_turn"
    assert turn_event_migration.migrate(store, backup_dir=backups)["state"] == "done"

    worker = ConsolidationWorker(MemoryPipeline(store), config=ConsolidationConfig(min_age_seconds=0))
    worker.process_once(now="2026-01-02T00:00:00Z")
    episodes = [item for item in store.list(scope_id="scope-a", role_id="role-a") if item.layer is MemoryLayer.EPISODIC]
    assert len(episodes) == 1
    assert episodes[0].content == "去看海；海风很冷"
    assert turn.memory_id not in episodes[0].metadata["consolidation"]["source_memory_ids"]
    assert store.get(turn.memory_id).lifecycle is Lifecycle.ACTIVE  # kept, never deleted


# ---- 3. why a micro-story is missing ----------------------------------------------------------
class Provider:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response


def worker_for(store, provider, *, per_pass=1, diagnostics=None, enabled=True):
    generator = ConsolidationNarrativeGenerator(provider, model="m", timeout_seconds=2.0) if enabled else None
    return ConsolidationWorker(
        MemoryPipeline(store),
        config=ConsolidationConfig(min_age_seconds=0, narrative_backfill_per_pass=per_pass,
                                   narrative_backfill_max_attempts=2, narrative_backfill_rate_limit_seconds=600),
        narrative_generator=generator,
        diagnostic_sink=(lambda *args: diagnostics.append(args)) if diagnostics is not None else None)


def test_a_failed_story_records_its_reason(store):
    put_event(store, "m1", "一起做了晚饭")
    diagnostics = []
    worker_for(store, Provider(RuntimeError("llm_http_429")), diagnostics=diagnostics).process_once(now="2026-01-02T00:00:00Z")
    episode = next(item for item in store.list(scope_id="scope-a", role_id="role-a") if item.layer is MemoryLayer.EPISODIC)
    assert episode.metadata["consolidation"]["narrative_status"] == "provider_error"
    assert episode.metadata["consolidation"]["narrative_reason"] == "llm_http_429"
    detail = next(item[2] for item in diagnostics if item[0] == "memory_episode_narrative")
    assert detail["status"] == "provider_error" and detail["reason"] == "llm_http_429"


def test_generator_defaults_to_thirty_seconds_and_asks_for_a_short_story():
    provider = Provider("晚风里两个人慢慢走回家。")
    generator = ConsolidationNarrativeGenerator(provider, model="m")
    captured = []
    provider.complete = lambda request: captured.append(request) or "晚风里两个人慢慢走回家。"
    assert generator.generate("散步回家").status == "generated"
    assert captured[0].timeout_seconds == 30.0
    assert "200 字以内" in captured[0].messages[0]["content"]


# ---- 4. backfill: limited per pass, resumable, backs off on 429 ----------------------------------------
def legacy_episodes(store, count):
    for index in range(count):
        put_event(store, f"old-{index}", f"旧的一件事 {index}", at=f"2026-01-01T00:0{index}:00Z",
                  entity=f"entity-{index}")
    worker_for(store, None, enabled=False).process_once(now="2026-01-02T00:00:00Z")
    found = [item for item in store.list(scope_id="scope-a", role_id="role-a") if item.layer is MemoryLayer.EPISODIC]
    assert len(found) == count and not any("narrative_status" in item.metadata["consolidation"] for item in found)
    return found


def narratives(store):
    return {item.memory_id: item.metadata["consolidation"].get("narrative")
            for item in store.list(scope_id="scope-a", role_id="role-a") if item.layer is MemoryLayer.EPISODIC}


def test_backfill_is_limited_per_pass_and_resumes_after_an_interruption(store):
    legacy_episodes(store, 3)
    first = worker_for(store, Provider("补上的微故事。"))
    assert first.backfill_narratives(now="2026-01-03T00:00:00Z")["generated"] == 1
    assert sum(1 for value in narratives(store).values() if value) == 1

    # A restart (a new worker) continues with the rest; generated stories are never redone.
    second_provider = Provider("又补上一段。")
    second = worker_for(store, second_provider, per_pass=5)
    assert second.backfill_narratives(now="2026-01-03T00:01:00Z")["generated"] == 2
    assert all(narratives(store).values())
    assert second.backfill_narratives(now="2026-01-03T00:02:00Z")["attempted"] == 0
    assert second_provider.calls == 2


def test_backfill_backs_off_on_429_without_spending_attempts_and_gives_up_after_max_failures(store):
    legacy_episodes(store, 1)
    diagnostics = []
    provider = Provider(RuntimeError("llm_http_429"))
    worker = worker_for(store, provider, diagnostics=diagnostics)
    assert worker.backfill_narratives(now="2026-01-03T00:00:00Z")["rate_limited"] == 1
    paused = next(item[2] for item in diagnostics if item[0] == "memory_narrative_backfill")
    assert paused["status"] == "rate_limited" and paused["retry_at"] == "2026-01-03T00:10:00Z"
    assert worker.backfill_narratives(now="2026-01-03T00:05:00Z")["attempted"] == 0
    assert provider.calls == 1
    episode = next(item for item in store.list(scope_id="scope-a", role_id="role-a") if item.layer is MemoryLayer.EPISODIC)
    assert "narrative_backfill_attempts" not in episode.metadata["consolidation"]

    provider.responses = [RuntimeError("provider_unreachable")]
    assert worker.backfill_narratives(now="2026-01-03T00:11:00Z")["failed"] == 1
    assert worker.backfill_narratives(now="2026-01-03T00:12:00Z")["failed"] == 1
    assert worker.backfill_narratives(now="2026-01-03T00:13:00Z")["attempted"] == 0  # max 2 tries
    assert provider.calls == 3
