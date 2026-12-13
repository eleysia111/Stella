"""K19c (N12 §4): draw one sticker, preview, save into the role's library. Fake upstreams only."""
from __future__ import annotations

import base64
import io
import json

import httpx

from app import sticker_drawing
from test_desktop_api import SECRET, baseline_runtime_database, client, provider, runtime  # noqa: F401 (fixtures)
from test_k19b_sticker_style import BASE, ROLE, files_of, png, setup_providers, upload

DRAW = f"/api/v1/roles/{ROLE}/stickers/draw"


def white_backed(size=(1024, 1024)) -> bytes:
    from PIL import Image
    image = Image.new("RGB", size, (255, 255, 255))
    for x in range(size[0] // 4, 3 * size[0] // 4):
        for y in range(size[1] // 4, 3 * size[1] // 4):
            image.putpixel((x, y), (200, 60, 90))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def all_white() -> bytes:
    from PIL import Image
    output = io.BytesIO()
    Image.new("RGB", (300, 300), (255, 255, 255)).save(output, format="PNG")
    return output.getvalue()


def ready_style(client):
    upload(client, png())
    upload(client, png((10, 200, 10, 255)))
    assert client.put(BASE, json={"style_description": "Q 版两头身", "appearance_points": "粉色长发"}).status_code == 200


def answer_with(client, picture: bytes):
    calls = []

    def image(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(picture).decode()}]})

    client.app.state.image_transport = httpx.MockTransport(image)
    return calls


def fields_of(request: httpx.Request) -> dict[str, str]:
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    found = {}
    for part in request.content.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, body = part.split(b"\r\n\r\n", 1)
        if b"filename=" in head or b'name="' not in head:
            continue
        found[head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()] = body.removesuffix(b"\r\n").decode()
    return found


def test_draw_preview_and_save(client, caplog):
    caplog.set_level("INFO")
    setup_providers(client)
    ready_style(client)
    references = [client.get(f"{BASE}/references/ref-{n}.png").content for n in (1, 2)]
    calls = answer_with(client, white_backed())
    drawn = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting", "caption": "早上好"})
    assert drawn.status_code == 200, drawn.text
    data = drawn.json()["data"]
    assert data["preview_url"] == f"/api/v1/roles/{ROLE}/stickers/draw/{data['draw_token']}/image"
    assert data["background_removed"] is True
    [edit] = calls
    assert edit.url.path.endswith("/images/edits")
    assert files_of(edit) == references  # every reference goes along
    prompt = fields_of(edit)["prompt"]
    # n12-sticker-v2: the fixed frame first, the user's words only under 「画面内容」.
    frame, content = prompt.split("【画面内容】", 1)
    assert frame.startswith("【固定要求") and "图中写上文字：早上好" in frame and "粉色长发" in frame
    assert content.strip() == "挥手打招呼"
    assert fields_of(edit)["size"] == "1024x1024"
    preview = client.get(data["preview_url"])
    assert preview.status_code == 200
    from PIL import Image
    with Image.open(io.BytesIO(preview.content)) as image:
        assert max(image.size) <= 512 and image.mode == "RGBA"
        assert image.getpixel((0, 0))[3] == 0 and image.getpixel((256, 256))[3] == 255
    saved = client.post(f"{data['preview_url'].rsplit('/', 1)[0]}/save")
    assert saved.status_code == 200, saved.text
    item = saved.json()["data"]
    assert item["source"] == "ai_drawn" and item["trigger"] == "manual"
    assert item["emotions"] == ["happy"] and item["scenes"] == ["greeting"] and item["send_mode"] == "image"
    assert "开心" in item["name"] and "早上好" in item["name"] and len(item["name"]) <= 20
    listed = client.get(f"/api/v1/roles/{ROLE}/stickers").json()["data"]["items"]
    assert [row["slug"] for row in listed] == [item["slug"]]
    assert client.get(data["preview_url"]).status_code == 404  # saved previews are gone
    logs = json.dumps(client.app.state.runtime_log_buffer.tail(100), ensure_ascii=False)
    assert "sticker_draw_finished" in logs
    for secret in (SECRET, "早上好", "Q 版两头身", "粉色长发"):
        assert secret not in logs and secret not in caplog.text


def test_no_caption_means_no_text_and_failed_background_removal_still_previews(client):
    setup_providers(client)
    ready_style(client)
    calls = answer_with(client, all_white())
    drawn = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "sleepy", "scene": "good_night"})
    assert drawn.status_code == 200, drawn.text
    assert drawn.json()["data"]["background_removed"] is False
    assert "不要出现任何文字" in fields_of(calls[0])["prompt"]


def test_input_and_availability_errors(client):
    long_caption = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting", "caption": "一二三四五六七八九"})
    assert client.post(DRAW, json={"prompt": "长" * 501}).status_code == 422
    assert client.post(DRAW, json={"prompt": "  "}).status_code == 422
    assert client.post(DRAW, json={"emotion": "happy", "scene": "greeting"}).status_code == 422
    assert long_caption.status_code == 422
    assert client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "joy", "scene": "greeting"}).status_code == 422
    assert client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "party"}).status_code == 422
    not_ready = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting"})
    assert not_ready.status_code == 409 and not_ready.json()["error"]["code"] == "STICKER_STYLE_NOT_READY"
    ready_style(client)
    missing = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting"})
    assert missing.status_code == 503 and missing.json()["error"]["code"] == "NO_IMAGE_PROVIDER"


def test_edits_unsupported_draws_nothing(client):
    _chat, image_calls = setup_providers(client, edits_ok=False)
    ready_style(client)
    refused = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting"})
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "IMAGE_PROVIDER_EDITS_UNSUPPORTED"
    assert image_calls == []  # neither edits nor a prompt-only generations call


def test_busy_and_upstream_rejection(client):
    setup_providers(client)
    ready_style(client)
    slot = sticker_drawing.DrawSlot(client.app, ROLE)
    assert slot.try_acquire()
    try:
        busy = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting"})
        assert busy.status_code == 409 and busy.json()["error"]["code"] == "STICKER_DRAW_BUSY"
    finally:
        slot.release()
    client.app.state.image_transport = httpx.MockTransport(lambda request: httpx.Response(
        400, json={"error": {"code": "moderation_blocked"}}))
    rejected = client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "angry", "scene": "apology"})
    assert rejected.status_code == 502 and rejected.json()["error"]["code"] == "IMAGE_GENERATION_REJECTED"
    # The lock is released after a failure.
    answer_with(client, white_backed())
    assert client.post(DRAW, json={"prompt": "挥手打招呼", "emotion": "happy", "scene": "greeting"}).status_code == 200


def test_preview_tokens_are_bound_to_the_role(client):
    token = sticker_drawing.put_preview(client.app, "someone-else", "draw", png(), emotion="happy",
                                        scene="greeting", caption="")
    assert client.get(f"{DRAW}/{token}/image").status_code == 404
    assert client.post(f"{DRAW}/{token}/save").status_code == 404
