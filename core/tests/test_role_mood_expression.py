from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import threading
from types import SimpleNamespace

import pytest

from stella.proactive.mood_expression import RoleMoodExpressionConfig, build_role_mood_expression_input
from stella.roles import load_role_package
from stella.runtime import StellaConfig, StellaRuntime
from stella.service import StellaService, StellaServiceConfig
from stella.capabilities import CapabilityStatus


NOW = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
DAY = "2026-10-15"
EVENTS = (("event-a", 0.12, "entry-a", "沿海边走了一段"),)


class Provider:
    def __init__(self, output="沿海边走了一段，心里安静了一会儿。"):
        self.output = output
        self.calls = 0
        self.requests = []

    def complete(self, request):
        self.calls += 1
        self.requests.append(request)
        if isinstance(self.output, BaseException):
            raise self.output
        return self.output


class BlockingProvider(Provider):
    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, request):
        self.calls += 1
        self.entered.set()
        self.release.wait(2)
        return self.output


def test_worker_and_service_reject_subsecond_poll_intervals():
    with pytest.raises(ValueError, match="interval_seconds must be at least 1"):
        RoleMoodExpressionConfig(interval_seconds=0)
    with pytest.raises(ValueError, match="mood_expression_interval_seconds must be at least 1"):
        StellaServiceConfig(model="mock-model", mood_expression_interval_seconds=0)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    value = StellaRuntime(StellaConfig(data_dir=tmp_path, role_id="shiroha", world_role_id="shiroha"))
    monkeypatch.setattr(value, "role_mood_inputs", lambda **kwargs: (1.0, EVENTS))
    yield value
    value.close()


def make_worker(runtime, provider, *, interval=60, timeout=0.5):
    return runtime.create_role_mood_expression_worker(
        provider, model="mock-model", role_package=load_role_package("shiroha"),
        config=RoleMoodExpressionConfig(interval_seconds=interval, timeout_seconds=timeout),
    )


def current_input(runtime, events=EVENTS, material=1.0):
    projection = runtime.mood.role_daily_projection(day_key=DAY, material=material, world_events=events)
    return runtime.current_role_mood_expression_input(
        day_key=DAY, projection=projection, world_events=events,
    )


def test_disabled_worker_keeps_cache_identity_current_without_generating(runtime):
    initial_provider, active_provider = Provider(), Provider()
    before = runtime.store._ensure_open().total_changes
    service = StellaService(runtime, initial_provider, None,
        config=StellaServiceConfig(model="initial-model", mood_expression_enabled=False,
            memory_extraction_enabled=False, belief_extraction_enabled=False,
            consolidation_enabled=False, retention_enabled=False,
            promotion_enabled=False, embedding_index_enabled=False),
        poller=SimpleNamespace())
    initial = current_input(runtime)
    assert initial is not None and initial.model == "initial-model"
    assert service._mood_expression_worker is None
    service.set_active_text_provider(active_provider, "active-model", "active-provider")
    active = current_input(runtime)
    assert active.model == "active-model" and active.fingerprint != initial.fingerprint
    service.clear_active_text_provider()
    assert current_input(runtime).fingerprint == initial.fingerprint
    assert service._mood_expression_worker is None
    assert initial_provider.calls == active_provider.calls == 0
    assert runtime.store._ensure_open().total_changes == before


def test_expression_fingerprint_changes_with_mood_only(runtime):
    make_worker(runtime, Provider())
    first = current_input(runtime, material=0.0)
    changed = current_input(runtime, material=1.0)
    assert first.fingerprint != changed.fingerprint


def test_expression_daily_budget_is_role_isolated(runtime):
    make_worker(runtime, Provider())

    def key(role_id, event):
        events = (event,)
        projection = runtime.mood.role_daily_projection(
            day_key=DAY, material=1.0, world_events=events,
        )
        return build_role_mood_expression_input(
            role_id=role_id, day_key=DAY, projection=projection,
            world_events=events, role_version=load_role_package("shiroha").version,
            prompt_version="role_mood_expression_v1", model="mock-model",
        )

    events = (
        ("event-a", 0.12, "entry-a", "沿海边走了一段"),
        ("event-b", 0.08, "entry-b", "在港口看船靠岸"),
        ("event-c", -0.05, "entry-c", "在石阶上坐了一会儿"),
    )
    role_a = [key("shiroha", event) for event in events]
    role_b = [key("other", event) for event in events]
    for expression_input in role_a[:2]:
        assert runtime.store.claim_role_mood_expression(expression_input)
    assert not runtime.store.claim_role_mood_expression(role_a[2])
    for expression_input in role_b[:2]:
        assert runtime.store.claim_role_mood_expression(expression_input)
    assert not runtime.store.claim_role_mood_expression(role_b[2])
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 2
    assert runtime.store.role_mood_expression_started_calls(role_id="other", day_key=DAY) == 2


def test_no_evidence_never_calls_provider(runtime, monkeypatch):
    provider = Provider()
    monkeypatch.setattr(runtime, "role_mood_inputs", lambda **kwargs: (0.0, ()))
    result = make_worker(runtime, provider).process_once(now=NOW)
    assert result == {"status": "insufficient_evidence", "claimed": False}
    assert provider.calls == 0
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 0


def test_same_input_concurrent_workers_claim_only_once(runtime):
    provider = BlockingProvider()
    worker = make_worker(runtime, provider)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(worker.process_once, now=NOW)
        assert provider.entered.wait(1)
        second = pool.submit(worker.process_once, now=NOW)
        assert second.result(timeout=1) == {"status": "pending", "claimed": False}
        provider.release.set()
        assert first.result(timeout=1)["status"] == "ready"
    assert provider.calls == 1
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 1


def test_same_input_claim_across_two_runtime_connections_succeeds_once(runtime):
    make_worker(runtime, Provider())
    second = StellaRuntime(StellaConfig(
        data_dir=runtime.data_dir, role_id="shiroha", world_role_id="shiroha",
    ))
    key = current_input(runtime)
    barrier = threading.Barrier(2)

    def claim(store):
        barrier.wait(timeout=1)
        return store.claim_role_mood_expression(key)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [
                pool.submit(claim, store)
                for store in (runtime.store, second.store)
            ]
            claimed = [future.result(timeout=2) for future in results]
        assert sorted(claimed) == [False, True]
        assert runtime.store.role_mood_expression_started_calls(
            role_id="shiroha", day_key=DAY,
        ) == 1
    finally:
        second.close()


def test_daily_budget_persists_and_input_never_retries(runtime, monkeypatch):
    provider = Provider(RuntimeError("down"))
    worker = make_worker(runtime, provider)
    assert worker.process_once(now=NOW)["status"] == "failed"
    assert worker.process_once(now=NOW) == {"status": "failed", "claimed": False}
    changed = (("event-b", -0.1, "entry-b", "淋了一阵雨"),)
    monkeypatch.setattr(runtime, "role_mood_inputs", lambda **kwargs: (0.0, changed))
    assert worker.process_once(now=NOW)["status"] == "failed"
    third = (("event-c", 0.1, "entry-c", "看船靠岸"),)
    monkeypatch.setattr(runtime, "role_mood_inputs", lambda **kwargs: (0.0, third))
    assert worker.process_once(now=NOW) == {"status": "failed", "claimed": False}
    assert provider.calls == 2
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 2


def test_pending_claim_fails_closed_after_runtime_restart(runtime, monkeypatch):
    make_worker(runtime, Provider())
    key = current_input(runtime)
    assert runtime.store.claim_role_mood_expression(key)
    with runtime.store.transaction() as tx:
        tx.execute(
            "UPDATE mood_role_expressions SET updated_at='2000-01-01T00:00:00Z' "
            "WHERE role_id=? AND day_key=? AND fingerprint=? AND prompt_version=?",
            (key.role_id, key.day_key, key.fingerprint, key.prompt_version),
        )
    data_dir = runtime.data_dir
    runtime.close()
    restarted = StellaRuntime(StellaConfig(data_dir=data_dir, role_id="shiroha", world_role_id="shiroha"))
    monkeypatch.setattr(restarted, "role_mood_inputs", lambda **kwargs: (1.0, EVENTS))
    provider = Provider()
    try:
        result = make_worker(restarted, provider).process_once(now=NOW)
        assert result == {"status": "failed", "claimed": False}
        current = current_input(restarted)
        row = restarted.store.get_role_mood_expression(
            role_id="shiroha", day_key=DAY, fingerprint=current.fingerprint,
            prompt_version=current.prompt_version,
        )
        assert row["status"] == "failed"
        assert row["text"] is None
        assert provider.calls == 0
        assert restarted.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 1
    finally:
        restarted.close()


def test_missing_provider_preserves_budget_and_timeout_is_a_persisted_failure(runtime):
    missing = make_worker(runtime, None)
    assert missing.process_once(now=NOW) == {"status": "failed", "claimed": False}
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 0
    key = current_input(runtime)
    assert runtime.store.get_role_mood_expression(role_id="shiroha", day_key=DAY,
        fingerprint=key.fingerprint, prompt_version=key.prompt_version)["status"] == "failed"

    changed = (("event-timeout", 0.1, "entry-timeout", "看船靠岸"),)
    runtime.role_mood_inputs = lambda **kwargs: (0.0, changed)
    slow = BlockingProvider()
    timed_worker = make_worker(runtime, slow, timeout=0.1)
    assert timed_worker.process_once(now=NOW)["status"] == "failed"
    slow.release.set()
    key = current_input(runtime, changed, material=0.0)
    row = runtime.store.get_role_mood_expression(
        role_id="shiroha", day_key=DAY,
        fingerprint=key.fingerprint, prompt_version=key.prompt_version,
    )
    assert row["status"] == "failed"
    assert row["text"] is None


def test_same_role_and_version_with_new_persona_invalidates_expression(runtime, tmp_path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("我是修改前的白羽。", encoding="utf-8")
    first_role = load_role_package("shiroha", override_path=prompt)
    provider = Provider()
    first = runtime.create_role_mood_expression_worker(provider, model="mock-model", role_package=first_role)
    assert first.process_once(now=NOW)["status"] == "ready"
    first_input = current_input(runtime)
    prompt.write_text("我是修改后的白羽。", encoding="utf-8")
    second_role = load_role_package("shiroha", override_path=prompt)
    assert (first_role.role_id, first_role.version) == (second_role.role_id, second_role.version)
    second = runtime.create_role_mood_expression_worker(provider, model="mock-model", role_package=second_role)
    second_input = current_input(runtime)
    assert second_input.fingerprint != first_input.fingerprint
    assert runtime.store.get_role_mood_expression(role_id="shiroha", day_key=DAY,
        fingerprint=second_input.fingerprint, prompt_version=second_input.prompt_version) is None
    assert second.process_once(now=NOW)["status"] == "ready"
    assert "我是修改前的白羽" in provider.requests[0].messages[0]["content"]
    assert "我是修改后的白羽" in provider.requests[1].messages[0]["content"]
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 2


def test_unconfigured_and_cleared_provider_preserves_daily_start_budget(runtime):
    class Unconfigured:
        def complete(self, request):
            raise AssertionError("Unconfigured provider must never be called")

        def capability_status(self):
            return {"text_generation": CapabilityStatus("text_generation", "disabled", "provider_not_configured")}

    service = StellaService(runtime, Unconfigured(), object(),
        config=StellaServiceConfig(model="unconfigured", role_package=load_role_package("shiroha"),
            retention_enabled=False, promotion_enabled=False, consolidation_enabled=False,
            embedding_index_enabled=False, memory_extraction_enabled=False, belief_extraction_enabled=False),
        poller=SimpleNamespace(generator=SimpleNamespace(provider=None)))
    worker = service._mood_expression_worker
    for _ in range(3):
        assert worker.process_once(now=NOW) == {"status": "failed", "claimed": False}
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 0
    unavailable_key = current_input(runtime)
    row = runtime.store.get_role_mood_expression(role_id="shiroha", day_key=DAY,
        fingerprint=unavailable_key.fingerprint, prompt_version=unavailable_key.prompt_version)
    assert row["status"] == "failed" and row["text"] is None
    first, second = Provider(), Provider()
    service.set_active_text_provider(first, "first-model", "first-provider")
    assert worker.process_once(now=NOW)["status"] == "ready"
    service.clear_active_text_provider()
    assert worker.process_once(now=NOW) == {"status": "failed", "claimed": False}
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 1
    service.set_active_text_provider(second, "second-model", "second-provider")
    assert worker.process_once(now=NOW)["status"] == "ready"
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key=DAY) == 2


def test_provider_receives_current_mood_and_mature_event_evidence(runtime):
    provider = Provider()
    worker = make_worker(runtime, provider)
    expected = current_input(runtime)
    result = worker.process_once(now=NOW)

    assert result["status"] == "ready"
    payload = json.loads(provider.requests[0].messages[1]["content"])
    assert payload == expected.payload
    assert payload["role_id"] == "shiroha"
    assert payload["day_key"] == DAY
    assert payload["mood"] == expected.payload["mood"]
    assert payload["events"] == [{
        "event_id": "event-a", "entry_id": "entry-a",
        "material": "沿海边走了一段", "delta": 0.12,
    }]


@pytest.mark.parametrize("output", [
    "", "好" * 161, {"text": "不是纯文本"}, "```text\n心情\n```",
    '{"text":"心里安静"}', "calm today", "一句。两句。三句。",
    "- 心里安静了一会儿。", "1. 这是一段列表。", "# 心境", ">引用没有空格。",
])
def test_invalid_outputs_fail_closed(runtime, output):
    worker = make_worker(runtime, Provider(output))
    result = worker.process_once(now=NOW)
    row = runtime.store.get_role_mood_expression(
        role_id="shiroha", day_key=DAY,
        fingerprint=current_input(runtime).fingerprint,
        prompt_version=current_input(runtime).prompt_version,
    )
    assert result["status"] == "failed"
    assert row["status"] == "failed"
    assert row["text"] is None


def test_ready_cache_is_role_isolated(runtime):
    worker = make_worker(runtime, Provider())
    assert worker.process_once(now=NOW)["status"] == "ready"
    key = current_input(runtime)
    assert runtime.store.get_role_mood_expression(
        role_id="shiroha", day_key=DAY, fingerprint=key.fingerprint,
        prompt_version=key.prompt_version,
    )["status"] == "ready"
    assert runtime.store.get_role_mood_expression(
        role_id="other", day_key=DAY, fingerprint=key.fingerprint,
        prompt_version=key.prompt_version,
    ) is None


def test_logical_day_gets_fresh_budget(runtime, monkeypatch):
    provider = Provider()
    worker = make_worker(runtime, provider)
    assert worker.process_once(now=NOW)["status"] == "ready"
    next_now = datetime(2026, 10, 16, 12, 0, tzinfo=timezone.utc)
    assert worker.process_once(now=next_now)["status"] == "ready"
    assert runtime.store.role_mood_expression_started_calls(role_id="shiroha", day_key="2026-10-16") == 1


def test_stopped_worker_discards_late_provider_output(runtime):
    async def scenario():
        provider = BlockingProvider()
        worker = make_worker(runtime, provider, interval=1, timeout=1.5)
        await worker.start()
        assert await asyncio.to_thread(provider.entered.wait, 1)
        await worker.stop()
        provider.release.set()
        await asyncio.sleep(0.1)
        with runtime.store.transaction() as tx:
            rows = tx.execute("SELECT status,text FROM mood_role_expressions").fetchall()
        assert [tuple(row) for row in rows] == [("failed", None)]
    asyncio.run(scenario())


def test_stop_wins_race_before_terminal_cache_write(runtime):
    class FinalWriteGate:
        def __init__(self):
            self.lock = threading.Lock()
            self.entered = threading.Event()
            self.release = threading.Event()

        def __enter__(self):
            if threading.current_thread() is not threading.main_thread():
                self.entered.set()
                assert self.release.wait(2)
            self.lock.acquire()
            return self

        def __exit__(self, *_args):
            self.lock.release()

    worker = make_worker(runtime, Provider())
    gate = FinalWriteGate()
    worker._generation_lock = gate
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(worker.process_once, now=NOW, generation=0)
        assert gate.entered.wait(1)
        try:
            asyncio.run(worker.stop())
        finally:
            gate.release.set()
        result = pending.result(timeout=2)

    key = current_input(runtime)
    row = runtime.store.get_role_mood_expression(
        role_id="shiroha", day_key=DAY, fingerprint=key.fingerprint,
        prompt_version=key.prompt_version,
    )
    assert result == {"status": "failed", "claimed": True, "discarded": True}
    assert row["status"] == "failed"
    assert row["text"] is None


def test_mood_expression_capability_is_unavailable_without_provider(runtime):
    service = object.__new__(StellaService)
    service.listener = None
    service._mood_expression_worker = SimpleNamespace(provider=None, running=True)
    service._memory_extractor = None
    service._belief_extractor = None
    service._consolidation_worker = None
    service._embedding_index_worker = None
    service._retention_worker = None
    service._promotion_worker = None
    service._tasks = []
    service.config = SimpleNamespace(mood_expression_enabled=True, primary_user_ids=())
    service.provider = None
    service.runtime = SimpleNamespace(capability_status=lambda: {})
    service.channel = None
    service.poller = SimpleNamespace(running=False, config=SimpleNamespace(enabled=False))
    service.role_package = load_role_package("shiroha")
    service._proactive_targets = ()

    status = service._capabilities()["workers"]["mood_expression"]
    assert status.state == "unavailable"
    assert status.reason == "provider_not_configured"
    assert status.details["running"] is True


def test_reasoning_model_gets_room_and_a_cut_off_answer_is_never_kept(runtime):
    # Desktop K32: 256 tokens let a reasoning model think for 242 and then get cut off.
    provider = Provider()
    assert make_worker(runtime, provider).process_once(now=NOW)["status"] == "ready"
    assert provider.requests[0].max_tokens >= 2048

    class Truncated(Provider):
        def complete(self, request):
            self.requests.append(request)
            raise RuntimeError("llm_response_truncated")

    worker = make_worker(runtime, Truncated())
    text, reason = worker._generate(current_input(runtime), provider=Truncated(), role_prompt="")
    assert text is None and reason == "output_truncated"
