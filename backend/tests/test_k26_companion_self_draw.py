"""K26 (D22): she writes [draw_sticker: 画面描述|情绪|场景] herself, in replies and proactive
messages. Real Core, fake bridge and fake upstreams only."""
from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx

from app import companion_drawing
from test_desktop_api import SECRET, provider  # noqa: F401
from test_k19b_sticker_style import png
from test_k19c_draw_one import white_backed
from test_wechat_channel import PRIMARY, _connect, env, inbound  # noqa: F401 (fixture)

ROLE = "shiroha"
STYLE = f"/roles/{ROLE}/sticker-style"
DRAWING = f"/roles/{ROLE}/sticker-drawing"
PRIVATE_PROMPT = "抱着枕头打哈欠的私密画面"


def image_provider(env, *, delay=0.0):
    store = env.app.state.desktop
    assert env.post("/settings/providers", json=provider(
        id="img-1", kind="image", endpoint="https://images.invalid/v1", selected_model="gpt-image-test")).status_code == 201
    stored = next(item for item in store.settings()["providers"] if item["id"] == "img-1")
    assert store.record_provider_test("img-1", store.provider_test_fingerprint(stored), {
        "reachable": True, "tested": "image", "checked_at": "2026-11-30T10:00:00+08:00", "latency_ms": 5,
        "generations_ok": True, "edits_ok": True, "transparent": True})
    store.set_active_image_provider("img-1")
    calls = []

    async def image(request):
        calls.append(request)
        if delay:
            await asyncio.sleep(delay)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(white_backed((400, 400))).decode()}]})

    env.app.state.image_transport = httpx.MockTransport(image)
    return calls


def ready_style(env):
    assert env.client.post(f"/api/v1{STYLE}/references", files={"file": ("r.png", png(), "image/png")}).status_code == 200
    assert env.client.put(f"/api/v1{STYLE}", json={"style_description": "Q 版", "appearance_points": "粉发"}).status_code == 200


def enable(env, limit=1):
    assert env.client.put(f"/api/v1{DRAWING}", json={"enabled": True, "daily_limit": limit}).status_code == 200


def settings(env):
    return env.get(DRAWING).json()["data"]


def prompt_of(request: httpx.Request) -> str:
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    for part in request.content.split(b"--" + boundary):
        if b'name="prompt"' in part:
            return part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n").decode()
    return ""


def test_settings_availability_and_validation(env):
    assert settings(env) == {"enabled": False, "daily_limit": 3, "drawn_today": 0, "available": False,
                             "unavailable_reason": "style_not_ready"}
    refused = env.client.put(f"/api/v1{DRAWING}", json={"enabled": True, "daily_limit": 3})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "STICKER_STYLE_NOT_READY"
    ready_style(env)
    assert settings(env)["unavailable_reason"] == "no_image_provider"
    image_provider(env)
    assert env.client.put(f"/api/v1{DRAWING}", json={"enabled": True, "daily_limit": 11}).status_code == 422
    enable(env, 1)
    assert settings(env) == {"enabled": True, "daily_limit": 1, "drawn_today": 0, "available": True,
                             "unavailable_reason": None}


def test_a_reply_with_her_directive_sends_text_first_then_her_picture(env, caplog):
    caplog.set_level("INFO")
    _connect(env)
    ready_style(env)
    calls = image_provider(env)
    enable(env, 1)
    requests = []
    def complete(request):
        requests.append(request)
        return f"好呀[draw_sticker: {PRIVATE_PROMPT}|困|晚安]" if request.purpose == "reply" else '{"beliefs": [], "memories": []}'

    env.provider.complete = complete
    adapter = env.bridge.components[-1].adapter
    images = []
    adapter.send_image = lambda scope, entity, path: images.append(path) or f"img-{len(images)}"
    env.inject(inbound("今天好困", message_id="msg-k26-draw"))
    env.wait(lambda: len(images) == 1, timeout=15)
    assert [item[2] for item in adapter.sent] == ["好呀"]  # the directive never reaches the chat
    # She was told how to draw (the guidance is in her prompt while drawing is possible).
    # Background extraction shares the fake provider; the reply request is the one to check.
    reply = next(item for item in requests if item.purpose == "reply")
    assert "[draw_sticker:" in repr(reply.messages) and "今天最多还能画 1 张" in repr(reply.messages)
    # Her own description fills 「画面内容」 under the fixed frame.
    assert prompt_of(calls[0]).split("【画面内容】", 1)[1].strip() == PRIVATE_PROMPT
    listed = env.get(f"/roles/{ROLE}/stickers", params={"trigger": "companion"}).json()["data"]["items"]
    assert len(listed) == 1 and listed[0]["emotions"] == ["sleepy"] and listed[0]["scenes"] == ["good_night"]
    assert settings(env)["drawn_today"] == 1
    # Limit reached: no guidance any more, and a proactive directive only sends text.
    assert companion_drawing.guidance_text(env.app, env.app.state.stella_runtime, ROLE) == ""
    result = env.service.poller.dispatcher.dispatch("wechatauto-private", PRIMARY, "晚安[draw_sticker: 挥手|开心|晚安]")
    assert result.drawn == "failed" and len(calls) == 1 and len(images) == 1
    logs = json.dumps(env.app.state.runtime_log_buffer.tail(300), ensure_ascii=False)
    assert "STICKER_DRAW_LIMIT_REACHED" in logs and "sticker_draw_finished" in logs
    for secret in (SECRET, PRIVATE_PROMPT, "Q 版", "粉发"):
        assert secret not in logs and secret not in caplog.text


def test_switched_off_the_directive_is_removed_and_nothing_is_drawn(env):
    _connect(env)
    ready_style(env)
    calls = image_provider(env)
    assert companion_drawing.guidance_text(env.app, env.app.state.stella_runtime, ROLE) == ""
    result = env.service._dispatcher.dispatch("wechatauto-private", PRIMARY, "晚安[draw_sticker: 打哈欠|困|晚安]")
    assert result.text == "晚安" and result.drawn == "failed" and calls == []


def test_blocked_labels_and_unparseable_labels(env):
    _connect(env)
    ready_style(env)
    calls = image_provider(env)
    enable(env, 5)
    runtime = env.app.state.stella_runtime

    def attempt(prompt, emotion="", scene=""):
        return env.call(lambda: companion_drawing.companion_draw(env.app, runtime, ROLE, prompt, emotion, scene))

    assert attempt("") is None and calls == []
    asset = attempt("挥手", "开心", "打招呼")
    assert asset is not None and asset.metadata["delivery_mode"] == "image" and len(calls) == 1
    slug = env.get(f"/roles/{ROLE}/stickers").json()["data"]["items"][0]["slug"]
    assert env.client.delete(f"/api/v1/roles/{ROLE}/stickers/{slug}").status_code == 200
    assert attempt("挥手", "happy", "greeting") is None and len(calls) == 1  # blocked
    assert env.client.delete(f"/api/v1{DRAWING}/blocked/happy/greeting").status_code == 200
    assert attempt("挥手", "开心", "打招呼") is not None and len(calls) == 2
    # Labels she could not name are left to the tagger; the drawing still happens.
    assert attempt("挥手", "超级开心", "随便") is not None and len(calls) == 3


def test_a_slow_drawing_gives_up_and_text_stands(env):
    _connect(env)
    ready_style(env)
    image_provider(env, delay=3.0)
    enable(env, 3)
    adapter = env.bridge.components[-1].adapter
    adapter.send_image = lambda *args: "img"
    env.service._dispatcher.draw_timeout_seconds = 0.3
    started = time.monotonic()
    result = env.service._dispatcher.dispatch("wechatauto-private", PRIMARY, "在吗[draw_sticker: 挥手|开心|打招呼]")
    assert time.monotonic() - started < 2.0
    assert result.drawn == "failed" and result.status == "sent" and adapter.sent[-1][2] == "在吗"


def test_labels():
    assert companion_drawing.label("困", companion_drawing.sticker_drawing.EMOTION_CN) == "sleepy"
    assert companion_drawing.label("good night", companion_drawing.sticker_drawing.SCENE_CN) == "good_night"
    assert companion_drawing.label("超级开心", companion_drawing.sticker_drawing.EMOTION_CN) is None
