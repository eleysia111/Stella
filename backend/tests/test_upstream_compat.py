"""K6 upstream compatibility layer: synthetic reply samples, never a real provider.

Each sample mimics one vendor's reply shape. The same layer serves real generation
(structured_reply / structured_for_app), the role-field stream and 测试生成.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from app import role_ai
from test_desktop_api import SECRET, baseline_runtime_database, client, provider, runtime  # noqa: F401 (fixtures)


SNAPSHOT = role_ai.ProviderSnapshot("sample", "sample-model", "https://fake.invalid/v1/chat/completions", SECRET)
ANSWER = {"name": "星见", "traits": ["安静"]}
TEXT = json.dumps(ANSWER, ensure_ascii=False)


def sse(*frames, done=True, ending="\n\n"):
    parts = [("data: " + (item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)) + ending)
             for item in frames]
    if done:
        parts.append("data: [DONE]" + ending)
    return "".join(parts).encode()


def delta(content=None, finish=None, **extra):
    body = {"delta": {**({"content": content} if content is not None else {}), **extra}}
    if finish is not None:
        body["finish_reason"] = finish
    return {"choices": [{"index": 0, **body}]}


def split(text, size=7):
    return [text[index:index + size] for index in range(0, len(text), size)]


def stream_response(raw, content_type="text/event-stream", drop_after=False):
    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield raw
            if drop_after:
                raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    return lambda _request: httpx.Response(200, headers={"content-type": content_type}, stream=Body())


def run(handler, *, timeout=5.0, shape=None):
    calls = []

    def record(request):
        calls.append(json.loads(request.content))
        return handler(request) if not isinstance(handler, list) else handler[len(calls) - 1](request)

    async def call():
        return await role_ai.structured_reply(SNAPSHOT, [{"role": "user", "content": "生成"}],
                                              httpx.MockTransport(record), timeout, shape=shape)
    return asyncio.run(call()), calls


def failure(handler):
    with pytest.raises(HTTPException) as caught:
        run(handler)
    return caught.value.status_code, caught.value.detail


# ---- samples that must be understood ---------------------------------------------------

DEEPSEEK = sse(*[delta(part) for part in split(TEXT)],
               {"choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 30}})
DEEPSEEK_REASONER = sse(delta(None, reasoning_content="先想一想"), delta(None, reasoning_content="再想"),
                        *[delta(part) for part in split(TEXT)], delta("", finish="stop"))
# OpenRouter: keep-alive comments, role-only first frame, usage-only frame after finish.
OPENROUTER = (b": OPENROUTER PROCESSING\n\n" + sse(
    {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
    *[delta(part) for part in split(TEXT)], delta("", finish="stop"),
    {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 9}}))
# one-api / new-api relaying Gemini: no [DONE], upper-case STOP, content as a text-block
# array, reasoning_content frames, and the connection closes right after the last frame.
ONEAPI_GEMINI = sse(delta(None, reasoning_content="**Thinking**"),
                    {"choices": [{"index": 0, "delta": {"content": [{"type": "text", "text": TEXT[:9]}]}}]},
                    {"choices": [{"index": 0, "delta": {"content": [{"type": "text", "text": TEXT[9:]}]},
                                  "finish_reason": "STOP"}]},
                    done=False)
ANTHROPIC_RELAY = sse(*[delta(part) for part in split(TEXT)], delta(None, finish="end_turn"), done=False, ending="\r\n\r\n")


@pytest.mark.parametrize("raw", [DEEPSEEK, DEEPSEEK_REASONER, OPENROUTER, ONEAPI_GEMINI, ANTHROPIC_RELAY],
                         ids=["deepseek", "deepseek-reasoner", "openrouter", "oneapi-gemini", "anthropic-relay"])
def test_vendor_stream_samples_are_understood(raw):
    shape = role_ai.ResponseShape()
    result, calls = run(stream_response(raw), shape=shape)
    assert result == ANSWER and len(calls) == 1
    assert calls[0]["stream"] is True and "max_tokens" not in calls[0]


def test_oneapi_gemini_shape_is_recorded_without_content():
    shape = role_ai.ResponseShape()
    run(stream_response(ONEAPI_GEMINI), shape=shape)
    assert shape.finish_reason == "STOP" and shape.done_received is False
    assert shape.content_kind == "array" and shape.has_reasoning is True and shape.streamed is True


def test_connection_closed_after_finish_counts_as_complete():
    result, _ = run(stream_response(sse(delta(TEXT, finish="stop"), done=False), drop_after=True))
    assert result == ANSWER


def test_final_frame_without_blank_line_is_kept():
    raw = sse(delta(TEXT[:5]), done=False) + b"data: " + json.dumps(delta(TEXT[5:], finish="stop"), ensure_ascii=False).encode()
    assert run(stream_response(raw))[0] == ANSWER


@pytest.mark.parametrize("body", [
    {"choices": [{"message": {"content": TEXT}, "finish_reason": "STOP"}]},
    {"choices": [{"message": {"content": [{"type": "text", "text": TEXT}]}, "finish_reason": "stop"}]},
    {"choices": [{"message": {"content": [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": TEXT}]},
                  "finish_reason": "eos"}]},
    {"choices": [{"message": {"content": TEXT, "reasoning_content": "想过了"}, "finish_reason": None}]},
], ids=["upper-stop", "text-array", "thinking-block", "null-finish"])
def test_stream_request_answered_with_plain_json_is_read_as_non_streaming(body):
    """Requested streaming, server replied application/json: parse it as one completion."""
    shape = role_ai.ResponseShape()
    result, _ = run(lambda _r: httpx.Response(200, json=body), shape=shape)
    assert result == ANSWER and shape.content_type == "application/json"


@pytest.mark.parametrize("text", [
    "```json\n" + TEXT + "\n```",
    "```\n" + TEXT + "\n```",
    "好的，以下是结果：\n" + TEXT + "\n希望有帮助。",
    "<think>先列出 {字段}</think>\n```json\n" + TEXT + "\n```",
], ids=["json-fence", "bare-fence", "chatter", "think-then-fence"])
def test_fenced_or_wrapped_json_is_unwrapped(text):
    assert run(stream_response(sse(delta(text, finish="stop"))))[0] == ANSWER


# ---- repair retry -------------------------------------------------------------------------

def test_invalid_json_is_retried_once_with_a_repair_hint():
    replies = [stream_response(sse(delta("我先说明一下：名字叫星见", finish="stop"))),
               stream_response(sse(delta(TEXT, finish="stop")))]
    result, calls = run(replies)
    assert result == ANSWER and len(calls) == 2
    assert calls[1]["messages"][-1] == {"role": "user", "content": role_ai.JSON_RETRY_HINT}
    assert calls[1]["messages"][:-1] == calls[0]["messages"]


def test_second_invalid_json_reports_json_parse(caplog):
    caplog.set_level("WARNING", logger="stella_desktop_api.provider.response")
    reply = stream_response(sse(delta("不是 JSON private-answer", finish="stop")))
    status, detail = failure([reply, stream_response(sse(delta("还是不是 private-answer", finish="stop")))])
    assert (status, detail["code"], detail["reason"]) == (502, "AI_OUTPUT_INVALID", "json_parse")
    record = [item for item in caplog.records if item.getMessage() == "provider_response_failed"][-1]
    assert record.reason == "json_parse" and record.content_kind == "string" and record.streamed is True
    assert "private-answer" not in caplog.text and SECRET not in caplog.text


# ---- samples that cannot be understood: specific reasons ---------------------------------

@pytest.mark.parametrize("handler,code,extra", [
    (stream_response(sse(delta(TEXT[:20]), delta(None, finish="length"))),
     "UPSTREAM_OUTPUT_TRUNCATED", {"finish_reason": "length"}),
    (lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": TEXT[:20]}, "finish_reason": "MAX_TOKENS"}]}),
     "UPSTREAM_OUTPUT_TRUNCATED", {"finish_reason": "MAX_TOKENS"}),
    (lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": None, "reasoning_content": "想了很久"},
                                                       "finish_reason": "length"}]}),
     "UPSTREAM_OUTPUT_TRUNCATED", {"finish_reason": "length"}),
    (lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": None, "reasoning_content": "只有思考"},
                                                       "finish_reason": "stop"}]}),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "empty_content"}),
    (stream_response(sse(delta(None, reasoning_content="只有思考"), delta(None, finish="stop"))),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "empty_content"}),
    (stream_response(sse(delta(TEXT[:20]), done=False)),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "stream_interrupted"}),
    (stream_response(sse(delta(TEXT[:20]), done=False), drop_after=True),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "stream_interrupted"}),
    (lambda _r: httpx.Response(200, json={"error": {"message": "private", "code": 429}}),
     "UPSTREAM_RATE_LIMITED", {"upstream_status": 429}),
    (lambda _r: httpx.Response(200, json={"error": {"message": "private", "status": "UNAUTHENTICATED"}}),
     "UPSTREAM_UNAUTHORIZED", {"upstream_status": 401}),
    (lambda _r: httpx.Response(200, json={"error": {"message": "private", "type": "server_error"}}),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "upstream_error"}),
    (stream_response(b'data: {"error":{"message":"private","code":"503"}}\n\n'),
     "UPSTREAM_SERVER_ERROR", {"upstream_status": 503}),
    (lambda _r: httpx.Response(200, json={"choices": []}), "UPSTREAM_INVALID_RESPONSE", {"reason": "no_choices"}),
    (lambda _r: httpx.Response(200, text="<html>private</html>", headers={"content-type": "application/json"}),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "not_json"}),
    (lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": 7}, "finish_reason": "stop"}]}),
     "UPSTREAM_INVALID_RESPONSE", {"reason": "content_type"}),
    (lambda _r: httpx.Response(400, text="private"), "UPSTREAM_INVALID_RESPONSE",
     {"reason": "http_status", "upstream_status": 400}),
], ids=["stream-length", "json-max-tokens", "reasoning-then-length", "reasoning-only", "stream-reasoning-only",
        "eof-without-finish", "drop-without-finish", "200-error-429", "200-error-gemini-status",
        "200-error-no-status", "sse-error-frame", "no-choices", "html-body", "numeric-content", "http-400"])
def test_unreadable_replies_name_a_specific_reason(handler, code, extra):
    status, detail = failure(handler)
    assert status == 502 and detail["code"] == code
    assert {key: detail[key] for key in extra} == extra
    if code == "UPSTREAM_INVALID_RESPONSE":
        assert detail["reason"] in role_ai.INVALID_REASONS
    assert "private" not in json.dumps(detail)


def test_unreadable_reply_does_not_trigger_the_json_retry():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "半"}, "finish_reason": "length"}]})

    with pytest.raises(HTTPException):
        asyncio.run(role_ai.structured_reply(SNAPSHOT, [{"role": "user", "content": "x"}],
                                             httpx.MockTransport(handler), 5.0))
    assert len(calls) == 1


# ---- 测试生成 and diagnostics -------------------------------------------------------------

def test_generation_probe_uses_the_compat_layer_and_failures_reach_diagnostics(client):  # noqa: F811
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="relay-model")).status_code == 201
    replies = {"raw": ONEAPI_GEMINI.replace(TEXT[:9].encode(), b'{"ok":tr').replace(TEXT[9:].encode(), b'ue}')}
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=replies["raw"])

    client.app.state.provider_test_transport = httpx.MockTransport(respond)
    ok = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert ok.status_code == 200, ok.text
    assert seen[0]["stream"] is True and "max_tokens" not in seen[0]
    assert seen[0]["messages"] == role_ai.PROBE_MESSAGES

    replies["raw"] = sse(delta(None, reasoning_content="private-thought"), delta(None, finish="STOP"), done=False)
    failed = client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "generation"})
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert failed.json()["error"]["details"]["reason"] == "empty_content"
    exported = client.get("/api/v1/diagnostics/export?source=runtime&format=json")
    assert exported.status_code == 200
    shapes = [item["detail"] for item in exported.json()["data"]["items"]
              if item["message"] == "provider_response_failed"]
    assert shapes
    detail = shapes[0]
    assert (detail["error_code"], detail["upstream_status"], detail["provider_id"], detail["model"]) == (
        "UPSTREAM_INVALID_RESPONSE", 200, "provider-1", "relay-model")
    assert (detail["streamed"], detail["content_type"], detail["frames"], detail["finish_reason"],
            detail["done_received"], detail["content_kind"], detail["has_reasoning"], detail["reason"]) == (
        True, "text/event-stream", 2, "STOP", False, "null", True, "empty_content")
    assert "private-thought" not in exported.text and SECRET not in exported.text
