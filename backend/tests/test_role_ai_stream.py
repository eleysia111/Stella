"""R11 uses fake async transports and bounded ASGI I/O, never buffered SSE TestClient."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient as _TestClient

from app import role_ai
from app.api.v1.routes.roles import _world_validation
from app.role_studio import _validate_document
from app.main import create_app
from stella.memory.store import MemoryStore
from test_role_registry_api import API_KEY, package_files


URL = "/api/v1/roles/studio/ai-complete"
SECRET = "synthetic-role-ai-secret-never-return"
PAYLOAD = {"role_name": "星见", "brief_description": "天文台学姐", "target_field": "persona"}
VALID_SCHEDULE = "timezone_name: Asia/Shanghai\nslot_definition:\n  - id: all_day\n    start: '00:00'\n    end: '00:00'\n"


@pytest.fixture(scope="module")
def ai_environment(tmp_path_factory):
    # Reuse the temporary schema/app across the error matrix, not the provider state.
    # Recreating the whole Core SQLite schema for each fake HTTP status obscures slow tests.
    from app.api.v1.routes import roles
    directory = tmp_path_factory.mktemp("role-ai")
    bundled = directory / "bundled"
    for name, content in package_files("original").items():
        target = bundled / "original" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    runtime = SimpleNamespace(data_dir=directory / "data", config=SimpleNamespace(role_id="original"))
    runtime.data_dir.mkdir()
    runtime.store = MemoryStore(runtime.data_dir / "ai.sqlite3", default_role_id="original").open()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(roles, "ROLE_ROOT", bundled)
        app = create_app(stella_service=SimpleNamespace(runtime=runtime), api_key=API_KEY,
                         desktop_encryption_key=base64.urlsafe_b64encode(b"A" * 32))
        with _TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}) as client:
            yield runtime, app, client
    runtime.store.close()


@pytest.fixture
def setup(ai_environment):
    runtime, app, client = ai_environment
    with runtime.store.transaction() as tx:
        tx.execute("DELETE FROM desktop_documents WHERE kind='settings'")
    app.state.role_ai_transport = None
    app.state.role_ai_timeout_seconds = 90.0
    return runtime, app, client


def activate(app, provider_id="ai-one", model="model-one"):
    desktop = app.state.desktop
    desktop.provider(provider_id, {"id": provider_id, "name": "AI", "type": "openai", "enabled": True,
        "endpoint": "https://fake.invalid/v1", "apiKey": SECRET, "selected_model": model}, create=True)
    desktop.set_active_provider(provider_id)


def frame(content):
    return ("data: " + json.dumps({"choices": [{"delta": {"content": content}}]}, ensure_ascii=False) + "\n\n").encode()


class AsyncChunks(httpx.AsyncByteStream):
    def __init__(self, chunks=(), *, hang=False, interval=0, repeat=False):
        self.chunks = chunks
        self.hang = hang
        self.interval = interval
        self.repeat = repeat
        self.closed = False
        self.started = False
        self.pulls = 0

    async def __aiter__(self):
        self.started = True
        while True:
            for chunk in self.chunks:
                self.pulls += 1
                if self.interval:
                    await asyncio.sleep(self.interval)
                yield chunk
            if not self.repeat:
                break
        if self.hang:
            await asyncio.Event().wait()

    async def aclose(self):
        await asyncio.sleep(0)
        self.closed = True


async def asgi_request(app, payload, *, disconnect_on_delta=False, disconnect_when=None, block_send=False,
                       on_delta=None):
    body = json.dumps(payload).encode()
    delivered = False
    disconnected = asyncio.Event()
    messages = []

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        if disconnect_when is not None:
            while not disconnect_when():
                await asyncio.sleep(0.005)
            disconnected.set()
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)
        assert len(messages) < 1000
        if on_delta is not None and b"event: delta" in message.get("body", b""):
            await on_delta()
        if disconnect_on_delta and b"event: delta" in message.get("body", b""):
            disconnected.set()
            if block_send:
                async def wait_for_close():
                    while not block_send():
                        await asyncio.sleep(0.005)
                # Keep send blocked until upstream closes, then simulate the socket releasing it.
                await asyncio.wait_for(wait_for_close(), timeout=1)

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": URL, "raw_path": URL.encode(), "query_string": b"",
        "root_path": "", "headers": [(b"host", b"127.0.0.1"), (b"content-type", b"application/json"),
                                      (b"x-api-key", app.state.api_key.encode()), (b"x-request-id", b"ai-test-request")],
        "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1234)}
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    raw = b"".join(message.get("body", b"") for message in messages)
    start = next((message for message in messages if message["type"] == "http.response.start"), {})
    return start.get("status"), raw


def events(raw):
    return [(lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
            for block in raw.decode().split("\n\n") if (lines := block.splitlines())]


def test_stream_deltas_done_snapshot_and_no_write(setup):
    runtime, app, client = setup
    activate(app)
    seen = []
    stream = AsyncChunks([frame("我是"), frame("星见。"), b"data: [DONE]\n\n"])

    async def handler(request):
        seen.append((json.loads(request.content), request.headers["authorization"]))
        # Change active configuration while this request is already in flight.
        await asyncio.to_thread(activate, app, "ai-two", "model-two")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    app.state.role_ai_transport = httpx.MockTransport(handler)
    before = app.state.desktop.pending_restarts()
    status, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True,
        "existing_text": "原有文本", "instruction": "更简短", "role_id": "original"}))
    result = events(raw)
    assert status == 200 and [name for name, _ in result] == ["delta", "delta", "done"]
    assert [value["text"] for name, value in result if name == "delta"] == ["我是", "星见。"]
    assert result[-1][1] == {"candidate_text": "我是星见。", "target_field": "persona", "source": "llm",
                            "saved": False, "provider_id": "ai-one", "model": "model-one"}
    assert seen[0][0]["model"] == "model-one" and seen[0][1] == "Bearer " + SECRET
    assert "原有文本" in seen[0][0]["messages"][1]["content"]
    assert stream.closed and app.state.desktop.pending_restarts() == before
    assert SECRET not in raw.decode()


@pytest.mark.parametrize("target,content", [("persona", "自然的人设"), ("description", "一句简介"),
    ("speaking_style", "rules: 自然表达"), ("schedule", VALID_SCHEDULE)])
def test_nonstream_all_targets_are_unsaved_candidates(setup, target, content):
    _runtime, app, client = setup
    activate(app)
    stream = AsyncChunks([json.dumps({"choices": [{"message": {"content": content}}]}).encode()])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))
    response = client.post(URL, json={**PAYLOAD, "target_field": target})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["candidate_text"] == content and data["saved"] is False
    assert (data["provider_id"], data["model"]) == ("ai-one", "model-one")
    assert stream.closed


@pytest.mark.parametrize("target,content", [("speaking_style", "rules: [\n"), ("speaking_style", "rules: []"),
    ("schedule", "slot_definition: [\n"), ("schedule", "slot_definition: [wrong]"),
    ("schedule", "timezone_name: America/Los_Angeles\nslot_definition: []"),
    ("speaking_style", "\n\nrules: [\n")])
@pytest.mark.parametrize("streaming", [False, True])
def test_invalid_structured_output_matches_studio_issues(setup, target, content, streaming):
    _runtime, app, client = setup
    activate(app)
    if streaming:
        stream = AsyncChunks([frame(content), b"data: [DONE]\n\n"])
    else:
        stream = AsyncChunks([json.dumps({"choices": [{"message": {"content": content}}]}).encode()])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    payload = {**PAYLOAD, "target_field": target, "stream": streaming}
    if streaming:
        status, raw = asyncio.run(asgi_request(app, payload))
        result = events(raw)
        assert [name for name, _ in result] == ["delta", "error"]
        failure = result[-1][1]
    else:
        response = client.post(URL, json=payload)
        assert response.status_code == 422
        failure = response.json()
    expected = (_validate_document("speaking-style", content) if target == "speaking_style" else
                _world_validation(content, "schedule", "candidate"))["errors"]
    assert failure["error"]["code"] == "AI_OUTPUT_INVALID"
    assert failure["error"]["details"]["issues"] == expected
    assert failure["meta"]["request_id"] and failure["meta"]["timestamp"].endswith("+08:00")
    assert stream.closed


@pytest.mark.parametrize("streaming", [False, True])
def test_invalid_schedule_semantics_reject_candidate(setup, streaming):
    _runtime, app, client = setup
    activate(app)
    invalid = [
        VALID_SCHEDULE + "  - id: all_day\n    start: '00:00'\n    end: '00:00'\n",
        VALID_SCHEDULE.replace("start: '00:00'", "start: '25:00'"),
        VALID_SCHEDULE.replace("start: '00:00'", "start: 0"),
        VALID_SCHEDULE + "day_boundary_minute: true\n",
        VALID_SCHEDULE + "day_boundary_minute: 1440\n",
        "timezone_name: Asia/Shanghai\nslot_definition: []\n",
        VALID_SCHEDULE.replace("end: '00:00'", "end: '23:00'"),
        VALID_SCHEDULE + "weather: {}\n",
        VALID_SCHEDULE + "school:\n  calendar: [1]\n",
        VALID_SCHEDULE + "seasons:\n  list:\n    - id: incomplete\n      months: [1]\n",
    ]
    for content in invalid:
        chunks = ([frame(content), b"data: [DONE]\n\n"] if streaming else
                  [json.dumps({"choices": [{"message": {"content": content}}]}).encode()])
        stream = AsyncChunks(chunks)
        app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
            headers={"content-type": "text/event-stream"}, stream=stream))
        payload = {**PAYLOAD, "target_field": "schedule", "stream": streaming}
        if streaming:
            _, raw = asyncio.run(asgi_request(app, payload))
            result = events(raw)
            assert [name for name, _ in result] == ["delta", "error"]
            failure = result[-1][1]
        else:
            response = client.post(URL, json=payload)
            assert response.status_code == 422, content
            failure = response.json()
        assert failure["error"]["code"] == "AI_OUTPUT_INVALID", content
        assert [issue["code"] for issue in failure["error"]["details"]["issues"]] == ["WORLD_SCHEDULE_INVALID"]
        assert stream.closed


@pytest.mark.parametrize("status,code", [(401, "UPSTREAM_UNAUTHORIZED"), (403, "UPSTREAM_UNAUTHORIZED"),
    (404, "UPSTREAM_NOT_FOUND"), (429, "UPSTREAM_RATE_LIMITED"), (500, "UPSTREAM_SERVER_ERROR"),
    (503, "UPSTREAM_SERVER_ERROR"), (302, "UPSTREAM_INVALID_RESPONSE"), (400, "UPSTREAM_INVALID_RESPONSE")])
@pytest.mark.parametrize("streaming", [False, True])
def test_upstream_http_errors_are_safe_and_close_response(setup, status, code, streaming):
    _runtime, app, client = setup
    activate(app)
    stream = AsyncChunks([SECRET.encode()])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(status, stream=stream))
    if streaming:
        _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
        failure = events(raw)[0][1]
    else:
        response = client.post(URL, json=PAYLOAD)
        assert response.status_code == 502
        raw = response.content
        failure = response.json()
    assert failure["error"]["code"] == code
    assert failure["error"]["details"]["upstream_status"] == status
    assert SECRET not in raw.decode() and stream.closed and not stream.started


@pytest.mark.parametrize("chunks,reason", [
    ([b"data: not-json\n\n"], "malformed_frame"), ([b"data: {}\n\n"], "stream_interrupted"),
    ([b"data: []\n\n"], "malformed_frame"),
    ([b"data: {\"choices\":[{\"delta\":{\"content\":9}}]}\n\n"], "content_type"),
    ([frame("truncated")], "stream_interrupted"), ([b"data: [DONE]\n\n"], "empty_content"),
    ([b"garbage\n\n"], "stream_interrupted"), ([b"data: \xff\n\n"], "encoding"),
    ([b"data: " + b"x" * (role_ai.MAX_EVENT_BYTES + 1)], "too_large"),
    ([b"event: error\ndata: {\"message\":\"private\"}\n\n"], "upstream_error"),
    ([b"data: {\"choices\":[{\"delta\":{\"content\":\"x\"},\"finish_reason\":\"content_filter\"}]}\n\n"], "content_filter"),
    ([b"data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"tool_calls\"}]}\n\n"], "finish_reason"),
])
def test_malformed_or_interrupted_sse_never_sends_done(setup, chunks, reason):
    """K6: every rejection names a concrete details.reason, never upstream text."""
    _runtime, app, client = setup
    activate(app)
    stream = AsyncChunks(chunks)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
    result = events(raw)
    assert "done" not in [name for name, _ in result]
    assert result[-1][1]["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert result[-1][1]["error"]["details"]["reason"] == reason
    assert "private" not in raw.decode()
    assert stream.closed


@pytest.mark.parametrize("finish", ["length", "max_tokens", "MAX_TOKENS"])
def test_length_finish_is_reported_as_truncated_output(setup, finish):
    """D8: a length-like finish_reason is UPSTREAM_OUTPUT_TRUNCATED carrying the raw value."""
    _runtime, app, client = setup
    activate(app)
    body = json.dumps({"choices": [{"delta": {"content": "半句"}, "finish_reason": finish}]}).encode()
    stream = AsyncChunks([b"data: " + body + b"\n\n", b"data: [DONE]\n\n"])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
    result = events(raw)
    assert "done" not in [name for name, _ in result]
    failure = result[-1][1]["error"]
    assert failure["code"] == "UPSTREAM_OUTPUT_TRUNCATED"
    assert failure["details"]["finish_reason"] == finish and failure["details"]["upstream_status"] == 200


@pytest.mark.parametrize("limit", ["MAX_RESPONSE_BYTES", "MAX_EVENTS", "MAX_CANDIDATE_CHARS"])
def test_stream_limits_bound_output(setup, monkeypatch, limit):
    _runtime, app, client = setup
    activate(app)
    monkeypatch.setattr(role_ai, limit, 4 if limit != "MAX_RESPONSE_BYTES" else 100)
    stream = AsyncChunks([frame("123"), frame("456"), b":comment\n\n" * 5, b"data: [DONE]\n\n"])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
    assert events(raw)[-1][1]["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert stream.closed


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("trickle", [False, True])
def test_total_timeout_closes_hanging_and_trickling_upstream(setup, streaming, trickle):
    _runtime, app, client = setup
    activate(app)
    app.state.role_ai_timeout_seconds = 0.06
    stream = AsyncChunks([b":keepalive\n\n"] if streaming else [b" "], hang=not trickle,
                          interval=0.015, repeat=trickle)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    started = time.monotonic()
    if streaming:
        _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
        failure = events(raw)[-1][1]
    else:
        response = client.post(URL, json=PAYLOAD)
        assert response.status_code == 504
        failure = response.json()
    assert failure["error"]["code"] == "UPSTREAM_TIMEOUT"
    assert stream.closed and time.monotonic() - started < 2


@pytest.mark.parametrize("send_mode", ["delayed", "blocked"])
def test_deadline_during_downstream_send_closes_upstream_without_cancelling_send(setup, send_mode):
    _runtime, app, _client = setup
    activate(app)
    app.state.role_ai_timeout_seconds = 0.06
    chunks = [frame("first")] + [frame("queued") for _ in range(20)]
    stream = AsyncChunks(chunks, hang=True)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))

    async def on_delta():
        if send_mode == "delayed":
            await asyncio.sleep(0.12)
        else:
            async def closed():
                while not stream.closed:
                    await asyncio.sleep(0.005)
            # The upstream must close while send remains blocked, without a disconnect.
            await asyncio.wait_for(closed(), timeout=1)
        assert stream.closed and not asyncio.current_task().cancelling()

    async def run():
        before = set(asyncio.all_tasks())
        status, raw = await asgi_request(app, {**PAYLOAD, "stream": True}, on_delta=on_delta)
        result = events(raw)
        # ASGI middleware may already have accepted a few deltas before send blocks.
        assert status == 200 and result[0] == ("delta", {"text": "first"})
        assert all(name == "delta" for name, _ in result[:-1]) and result[-1][0] == "error"
        assert result[-1][1]["error"]["code"] == "UPSTREAM_TIMEOUT"
        assert stream.closed and stream.pulls < len(chunks)
        await asyncio.sleep(0)
        assert not (set(asyncio.all_tasks()) - before)
    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
def test_disconnect_cancels_and_closes_upstream(setup, streaming):
    _runtime, app, _client = setup
    activate(app)
    stream = AsyncChunks([frame("first")], hang=True)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    async def run():
        before = set(asyncio.all_tasks())
        _, raw = await asgi_request(app, {**PAYLOAD, "stream": streaming},
            disconnect_on_delta=streaming, disconnect_when=None if streaming else lambda: stream.started)
        assert b"event: done" not in raw
        assert stream.closed
        await asyncio.sleep(0)
        assert not (set(asyncio.all_tasks()) - before)
    asyncio.run(run())


def test_preflight_and_no_default_provider(setup):
    _runtime, app, client = setup
    response = client.post(URL, json={**PAYLOAD, "stream": True})
    assert response.status_code == 503 and response.json()["error"]["code"] == "NO_ACTIVE_PROVIDER"
    assert response.headers["content-type"].startswith("application/json")
    activate(app)
    missing = client.post(URL, json={**PAYLOAD, "role_id": "does-not-exist", "stream": True})
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "ROLE_NOT_FOUND"


@pytest.mark.parametrize("key", ["secret-星见", "secret\nprivate", "secret\rprivate", "secret\x00private",
                               "secret\tprivate", "secret\x7fprivate", "secret "])
@pytest.mark.parametrize("streaming", [False, True])
def test_unusable_provider_key_is_safe_json_before_stream_starts(setup, caplog, key, streaming):
    _runtime, app, client = setup
    activate(app)
    app.state.desktop.provider("ai-one", {"apiKey": key})
    def unexpected(_request):
        pytest.fail("Invalid provider credentials must not reach the upstream transport")
    app.state.role_ai_transport = httpx.MockTransport(unexpected)
    response = client.post(URL, json={**PAYLOAD, "stream": streaming})
    assert response.status_code == 503 and response.json()["error"]["code"] == "NO_ACTIVE_PROVIDER"
    assert response.headers["content-type"].startswith("application/json")
    assert key not in response.text and key not in caplog.text


def test_disconnect_during_backpressure_closes_suspended_generator(setup):
    _runtime, app, _client = setup
    activate(app)
    stream = AsyncChunks([frame("first"), frame("second")], hang=True)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}, disconnect_on_delta=True, block_send=lambda: stream.closed))
    assert stream.closed


def test_fragmented_utf8_and_crlf_stream(setup):
    _runtime, app, _client = setup
    activate(app)
    raw = frame("你好").replace(b"\n", b"\r\n") + b"data: [DONE]\r\n\r\n"
    stream = AsyncChunks([raw[index:index + 1] for index in range(len(raw))])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    _, output = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
    assert events(output)[-1][1]["candidate_text"] == "你好" and stream.closed


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b"\r"])
def test_sse_bom_extensions_and_final_delimiter_are_accepted(setup, ending):
    _runtime, app, _client = setup
    activate(app)
    raw = (b"\xef\xbb\xbf:comment\ncustom: ignored\nfield-without-colon\n\n" + frame("你好")
           + b"vendor-extension: ignored\ndata: [DONE]\n\n").replace(b"\n", ending)
    stream = AsyncChunks([raw[index:index + 1] for index in range(len(raw))])
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    _, output = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
    assert [name for name, _ in events(output)] == ["delta", "done"]
    assert events(output)[-1][1]["candidate_text"] == "你好" and stream.closed


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("content", ["\ud800", "\udfff", "prefix\ud800suffix"])
def test_escaped_lone_surrogate_is_rejected_before_delta(setup, streaming, content):
    _runtime, app, client = setup
    activate(app)
    if streaming:
        encoded = json.dumps({"choices": [{"delta": {"content": content}}]}).encode()
        chunks = [b"data: " + encoded + b"\n\n", b"data: [DONE]\n\n"]
    else:
        chunks = [json.dumps({"choices": [{"message": {"content": content}}]}).encode()]
    stream = AsyncChunks(chunks)
    app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200,
        headers={"content-type": "text/event-stream"}, stream=stream))
    if streaming:
        _, raw = asyncio.run(asgi_request(app, {**PAYLOAD, "stream": True}))
        result = events(raw)
        assert [name for name, _ in result] == ["error"]
        failure = result[0][1]
    else:
        response = client.post(URL, json=PAYLOAD)
        assert response.status_code == 502
        failure = response.json()
    assert failure["error"]["code"] == "UPSTREAM_INVALID_RESPONSE" and stream.closed


def test_nonstream_bad_json_and_oversize_response_are_safe(setup, caplog):
    _runtime, app, client = setup
    activate(app)
    for raw in (b"not-json " + SECRET.encode(), b"x" * (role_ai.MAX_RESPONSE_BYTES + 1), b'{"choices":[]}'):
        stream = AsyncChunks([raw])
        app.state.role_ai_transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))
        response = client.post(URL, json={**PAYLOAD, "existing_text": "private-prompt-canary", "instruction": "private-instruction-canary"})
        assert response.status_code == 502 and response.json()["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
        assert SECRET not in response.text and stream.closed
    assert all(value not in caplog.text for value in (SECRET, "private-prompt-canary", "private-instruction-canary"))


@pytest.mark.parametrize("error,code,http_status", [(httpx.ConnectError("private"), "UPSTREAM_UNREACHABLE", 502),
    (httpx.ReadTimeout("private"), "UPSTREAM_TIMEOUT", 504),
    (httpx.RemoteProtocolError("private"), "UPSTREAM_INVALID_RESPONSE", 502)])
def test_upstream_transport_errors(setup, error, code, http_status):
    _runtime, app, client = setup
    activate(app)
    async def fail(_request):
        raise error
    app.state.role_ai_transport = httpx.MockTransport(fail)
    response = client.post(URL, json=PAYLOAD)
    assert response.status_code == http_status and response.json()["error"]["code"] == code
    assert "private" not in response.text


@pytest.mark.parametrize("value", ["59", "601", "nan", "infinity", "bad"])
def test_production_timeout_configuration_rejects_out_of_range(monkeypatch, value):
    monkeypatch.setenv("STELLA_ROLE_AI_TIMEOUT_SECONDS", value)
    with pytest.raises(ValueError, match="between 60 and 600"):
        role_ai.configured_timeout()
