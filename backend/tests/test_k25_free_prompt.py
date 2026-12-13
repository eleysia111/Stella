"""K25 (D20, D21, D23): free picture description, AI polish, 180 s budget. Fake upstreams only."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from app import image_provider, sticker_drawing
from test_desktop_api import SECRET, baseline_runtime_database, client, provider, runtime  # noqa: F401 (fixtures)
from test_k19b_sticker_style import ROLE, setup_providers
from test_k19c_draw_one import DRAW, answer_with, ready_style, white_backed

POLISH = f"/api/v1/roles/{ROLE}/stickers/prompt-polish"


def chat_answer(client, answer: dict | None = None, status: int = 200):
    calls = []

    def chat(request):
        calls.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "no vision"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)},
                                                      "finish_reason": "stop"}]})

    client.app.state.role_ai_transport = httpx.MockTransport(chat)
    return calls


def test_labels_are_optional_and_filled_by_the_tagger(client):
    setup_providers(client)
    ready_style(client)
    answer_with(client, white_backed())
    token = client.post(DRAW, json={"prompt": "拿着键盘喊 token 来"}).json()["data"]["draw_token"]
    chat_answer(client, {"name": "催更", "description": "举着键盘", "emotions": ["smug"], "scenes": ["waiting_reply"],
                         "tags": ["键盘"]})
    saved = client.post(f"{DRAW}/{token}/save").json()["data"]
    assert saved["emotions"] == ["smug"] and saved["scenes"] == ["waiting_reply"] and saved["tags"] == ["键盘"]
    assert saved["send_mode"] == "image" and "得意" in saved["name"]


def test_without_vision_the_drawing_waits_for_tags(client):
    setup_providers(client)
    ready_style(client)
    answer_with(client, white_backed())
    token = client.post(DRAW, json={"prompt": "趴在桌上睡觉"}).json()["data"]["draw_token"]
    chat_answer(client, status=400)
    saved = client.post(f"{DRAW}/{token}/save").json()["data"]
    assert saved["emotions"] == [] and saved["send_mode"] == "untagged"


def test_polish_uses_style_card_and_persona_summary(client):
    setup_providers(client)
    ready_style(client)
    calls = chat_answer(client, {"prompt": "她双手举起键盘，眯眼大喊，身后飘着小小的 token 字样气泡" + "。" * 400})
    polished = client.post(POLISH, json={"prompt": "拿着键盘喊 token 来"})
    assert polished.status_code == 200, polished.text
    assert len(polished.json()["data"]["prompt"]) <= 300
    sent = json.loads(calls[0]["messages"][1]["content"])
    assert sent["user_words"] == "拿着键盘喊 token 来"
    assert sent["style_description"] == "Q 版两头身" and sent["appearance_points"] == "粉色长发"
    assert sent["role_name"] and "persona_summary" in sent and len(sent["persona_summary"]) <= 400
    assert client.post(POLISH, json={}).status_code == 200  # empty is allowed: she invents one
    assert client.post(POLISH, json={"prompt": "长" * 501}).status_code == 422


def test_polish_without_a_chat_provider(client):
    assert client.post(POLISH, json={"prompt": "x"}).json()["error"]["code"] == "NO_ACTIVE_PROVIDER"


def test_manual_drawing_has_a_180_second_budget(client, monkeypatch):
    setup_providers(client)
    ready_style(client)
    seen = {}
    original = image_provider.generate_image

    async def recording(snapshot, prompt, *, deadline, **kwargs):
        seen["budget"] = deadline - time.monotonic()
        return await original(snapshot, prompt, deadline=deadline, **kwargs)

    monkeypatch.setattr(sticker_drawing, "generate_image", recording)
    answer_with(client, white_backed())
    assert client.post(DRAW, json={"prompt": "挥手"}).status_code == 200
    assert 178 <= seen["budget"] <= 180
    assert sticker_drawing.COMPANION_TIMEOUT_SECONDS == 120.0


@pytest.mark.parametrize("respond,code,reason", [
    ("slow", "UPSTREAM_TIMEOUT", "deadline"),
    ("gateway", "UPSTREAM_TIMEOUT", "upstream_timeout"),
    ("dropped", "UPSTREAM_UNREACHABLE", "remote_protocol"),
])
def test_failures_say_which_kind_of_timeout_or_drop(client, monkeypatch, caplog, respond, code, reason):
    caplog.set_level("INFO")
    setup_providers(client)
    ready_style(client)
    monkeypatch.setattr(sticker_drawing, "MANUAL_TIMEOUT_SECONDS", 0.3)

    async def upstream(request):
        if respond == "slow":
            await asyncio.sleep(2)
        if respond == "gateway":
            return httpx.Response(504, text="gateway timeout")
        if respond == "dropped":
            raise httpx.RemoteProtocolError("Server disconnected", request=request)
        return httpx.Response(200, json={"data": []})

    client.app.state.image_transport = httpx.MockTransport(upstream)
    failed = client.post(DRAW, json={"prompt": "私密的画面描述"})
    assert failed.json()["error"]["code"] == code
    assert failed.json()["error"]["details"]["reason"] == reason
    log = next(item for item in reversed(client.app.state.runtime_log_buffer.tail(50))
               if item["message"] == "sticker_draw_failed")
    assert log["detail"]["reason"] == reason and log["detail"]["error_code"] == code
    assert "私密的画面描述" not in json.dumps(client.app.state.runtime_log_buffer.tail(50), ensure_ascii=False)
    assert "私密的画面描述" not in caplog.text and SECRET not in caplog.text
