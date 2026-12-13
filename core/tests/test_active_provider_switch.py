from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Event
from types import SimpleNamespace

from stella.media import NormalizedInbound
from stella.providers import TextGenerationRequest
from stella.proactive.generator import ProactiveMessageGenerator
from stella.proactive.models import CandidateKind, ProactiveEvent, ProactiveTarget
from stella.roles import load_role_package
from stella.service import StellaService, StellaServiceConfig


class RecordingProvider:
    def __init__(self, result: str, *, entered: Event | None = None, release: Event | None = None):
        self.result = result
        self.entered = entered
        self.release = release
        self.requests = []

    def complete(self, request):
        self.requests.append(request)
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            assert self.release.wait(2)
        return self.result

    def capability_status(self):
        return {}


class Runtime:
    def __init__(self):
        self.config = SimpleNamespace(role_id="shiroha")
        self.conversation_context = SimpleNamespace(provider=None, model="")

    def load_sticker_catalog(self):
        return ()

    def create_outbound_dispatcher(self, *_args, **_kwargs):
        return object()

    def sticker_policy(self, *, persona_id):
        return persona_id


def make_service(provider):
    runtime = Runtime()
    generator = SimpleNamespace(provider=provider)
    service = StellaService(
        runtime,
        provider,
        object(),
        config=StellaServiceConfig(
            model="startup-model",
            role_package=load_role_package("shiroha"),
            memory_extraction_enabled=False,
            belief_extraction_enabled=False,
            consolidation_enabled=False,
            retention_enabled=False,
            promotion_enabled=False,
            embedding_index_enabled=False,
        ),
        poller=SimpleNamespace(generator=generator),
    )
    return service, runtime, generator


def test_active_provider_switch_is_shared_by_service_and_background_consumers():
    startup = RecordingProvider("startup")
    service, runtime, generator = make_service(startup)
    active = RecordingProvider("active")

    service.set_active_text_provider(active, "selected-model", "provider-a")
    request = TextGenerationRequest(messages=({"role": "user", "content": "hello"},), model="stale-model")
    result, binding = service.complete_with_active_provider(request)

    assert result == "active"
    assert binding.provider_id == "provider-a" and binding.model == "selected-model"
    assert active.requests[0].model == "selected-model"
    assert service.provider is runtime.conversation_context.provider is generator.provider
    assert service.config.model == runtime.conversation_context.model == "selected-model"

    service.clear_active_text_provider()
    result, binding = service.complete_with_active_provider(request)
    assert result == "startup" and binding.provider_id is None and binding.model == "startup-model"
    assert startup.requests[0].model == "startup-model"


def test_inflight_generation_keeps_one_provider_model_pair_during_switch():
    entered = Event()
    release = Event()
    initial = RecordingProvider("initial", entered=entered, release=release)
    service, _runtime, _generator = make_service(initial)
    next_provider = RecordingProvider("next")
    request = TextGenerationRequest(messages=({"role": "user", "content": "hello"},), model="caller-model")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(service.complete_with_active_provider, request)
        assert entered.wait(2)
        service.set_active_text_provider(next_provider, "next-model", "provider-b")
        release.set()
        result, old_binding = first.result(timeout=2)

    assert result == "initial" and old_binding.provider_id is None and old_binding.model == "startup-model"
    assert initial.requests[0].model == "startup-model"
    assert next_provider.requests == []
    next_result, new_binding = service.complete_with_active_provider(request)
    assert next_result == "next" and new_binding.provider_id == "provider-b"
    assert next_provider.requests[0].model == "next-model"


def test_proactive_generation_retry_keeps_one_provider_model_pair_during_switch():
    entered = Event()
    release = Event()
    initial = RecordingProvider("bad output", entered=entered, release=release)
    service, _runtime, _generator = make_service(initial)

    class RetryOnceRole:
        def __init__(self):
            self.calls = 0

        def validate_reply(self, _output, *, state=None):
            self.calls += 1
            return ("retry",) if self.calls == 1 else ()

    generator = ProactiveMessageGenerator(
        service.provider, model="startup-model", role_package=RetryOnceRole(), role_prompt="persona",
    )
    event = ProactiveEvent(
        event_id="event-1", target=ProactiveTarget("scope", "entity"),
        kind=CandidateKind.MANUAL, occurred_at="2026-11-08T12:00:00Z", reason_code="manual",
    )
    next_provider = RecordingProvider("good output")

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(generator.generate, event, now=datetime.fromisoformat("2026-11-08T12:00:00+00:00"))
        if not entered.wait(2):
            first.result(timeout=1)
            raise AssertionError("initial provider was not called")
        service.set_active_text_provider(next_provider, "next-model", "provider-b")
        release.set()
        first.result(timeout=2)

    assert [request.model for request in initial.requests] == ["startup-model", "startup-model"]
    assert next_provider.requests == []
    generator.generate(event, now=datetime.fromisoformat("2026-11-08T12:01:00+00:00"))
    assert [request.model for request in next_provider.requests] == ["next-model"]


def test_inbound_persona_retry_keeps_one_provider_model_pair_during_switch():
    entered = Event()
    release = Event()
    initial = RecordingProvider("bad output", entered=entered, release=release)
    service, runtime, _generator = make_service(initial)
    next_provider = RecordingProvider("good output")

    class RetryOnceRole:
        def __init__(self):
            self.calls = 0

        def validate_reply(self, _output, *, state=None):
            self.calls += 1
            return ("retry",) if self.calls == 1 else ()

    service.role_package = RetryOnceRole()
    service._role_state = lambda *_args: None
    service._role_prompt = lambda *_args: "persona"
    service._suppress_document_fallback_if_recovered = lambda _inbound: False
    service.poller.record_inbound = lambda *_args, **_kwargs: None
    service._dispatcher = SimpleNamespace(dispatch=lambda *_args, **_kwargs: SimpleNamespace(
        delivered=True, status="sent", text_id="sent-1", sticker_id="", text="good output",
    ))
    service._finalize_document_fallback = lambda *_args, **_kwargs: None
    runtime.handle_turn = lambda _inputs: "context"
    runtime.history = SimpleNamespace(assign_turn=lambda *_args: None)
    runtime.build_generation_request = lambda *_args, model, **_kwargs: TextGenerationRequest(
        messages=({"role": "user", "content": "hello"},), model=model,
    )
    runtime.record_diagnostic = lambda *_args, **_kwargs: None
    runtime.record_outbound_part = lambda *_args, **_kwargs: None
    runtime.store = SimpleNamespace(list_commitments=lambda **_kwargs: [])
    inbound = NormalizedInbound(
        message_id="message-1", scope_id="scope", entity_id="entity", text="hello",
        received_at="2026-11-08T12:00:00Z", metadata={},
    )

    async def run_turn():
        return await service._process_inbound(inbound)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(asyncio.run, run_turn())
        if not entered.wait(2):
            first.result(timeout=1)
            raise AssertionError("initial provider was not called")
        service.set_active_text_provider(next_provider, "next-model", "provider-b")
        release.set()
        assert first.result(timeout=3) == "delivered"

    assert [request.model for request in initial.requests] == ["startup-model", "startup-model"]
    assert next_provider.requests == []
    assert asyncio.run(service._process_inbound(inbound)) == "delivered"
    assert [request.model for request in next_provider.requests] == ["next-model"]
