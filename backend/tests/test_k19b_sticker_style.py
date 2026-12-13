"""K19b (N12 §3): sticker style card. Fake chat and image upstreams only."""
from __future__ import annotations

import base64
import io
import json
import zipfile

import httpx
import pytest

from app import sticker_drawing
from test_desktop_api import SECRET, baseline_runtime_database, client, provider, runtime  # noqa: F401 (fixtures)

ROLE = "shiroha"
BASE = f"/api/v1/roles/{ROLE}/sticker-style"


def png(color=(250, 120, 160, 255), size=(80, 80)) -> bytes:
    from PIL import Image
    image = Image.new("RGBA", size, (0, 0, 0, 0))
    for x in range(10, size[0] - 10):
        for y in range(10, size[1] - 10):
            image.putpixel((x, y), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def jpeg() -> bytes:
    from PIL import Image
    output = io.BytesIO()
    Image.new("RGB", (60, 40), (30, 90, 200)).save(output, format="JPEG")
    return output.getvalue()


def upload(client, data, role=ROLE, name="ref.png"):
    return client.post(f"/api/v1/roles/{role}/sticker-style/references", files={"file": (name, data, "image/png")})


def files_of(request: httpx.Request) -> list[bytes]:
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    found = []
    for part in request.content.split(b"--" + boundary):
        if b"\r\n\r\n" in part and b"filename=" in part.split(b"\r\n\r\n", 1)[0]:
            found.append(part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n"))
    return found


def setup_providers(client, *, edits_ok=True, vision_status=200):
    """A chat provider that can see pictures and an image provider in use, both fake."""
    store = client.app.state.desktop
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="chat-model")).status_code == 201
    store.set_active_provider("provider-1")
    assert client.post("/api/v1/settings/providers", json=provider(
        id="img-1", kind="image", endpoint="https://images.invalid/v1", selected_model="gpt-image-test")).status_code == 201
    stored = next(item for item in store.settings()["providers"] if item["id"] == "img-1")
    assert store.record_provider_test("img-1", store.provider_test_fingerprint(stored), {
        "reachable": True, "tested": "image", "checked_at": "2026-11-29T10:00:00+08:00", "latency_ms": 5,
        "generations_ok": True, "edits_ok": edits_ok, "transparent": True})
    store.set_active_image_provider("img-1")
    chat_calls, image_calls = [], []

    def chat(request):
        chat_calls.append(request)
        if vision_status != 200:
            return httpx.Response(vision_status, json={"error": {"message": "image input not supported"}})
        answer = json.dumps({"style_description": "日系 Q 版，两头身，粗线描边", "appearance_points": "粉色长发；浅紫眼睛"},
                            ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]})

    def image(request):
        image_calls.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png((90, 90, 250, 255), (192, 64))).decode()}]})

    client.app.state.role_ai_transport = httpx.MockTransport(chat)
    client.app.state.image_transport = httpx.MockTransport(image)
    return chat_calls, image_calls


def test_references_one_to_four_with_preview_and_delete(client):
    empty = client.get(BASE).json()["data"]
    assert empty == {"schema_version": 1, "status": "empty", "style_description": "", "appearance_points": "",
                     "references": [], "confirmed_at": None}
    for data in (png(), jpeg(), png((1, 2, 3, 255)), png((4, 5, 6, 255))):
        response = upload(client, data)
        assert response.status_code == 200, response.text
    style = client.get(BASE).json()["data"]
    assert style["status"] == "draft"
    assert [item["file"] for item in style["references"]] == ["ref-1.png", "ref-2.png", "ref-3.png", "ref-4.png"]
    fifth = upload(client, png())
    assert fifth.status_code == 422 and fifth.json()["error"]["details"]["field"] == "references"
    picture = client.get(f"{BASE}/references/ref-2.png")
    assert picture.status_code == 200 and picture.content.startswith(b"\x89PNG")  # JPEG stored as PNG
    assert client.delete(f"{BASE}/references/ref-2.png").json()["data"]["references"][1]["file"] == "ref-3.png"
    assert [item["file"] for item in upload(client, png()).json()["data"]["references"]][-1] == "ref-2.png"
    assert client.get(f"{BASE}/references/ref-9.png").status_code == 404
    assert client.delete(f"{BASE}/references/../x.png").status_code in {404, 405}
    assert upload(client, b"not an image").status_code in {415, 422}


def test_limits_and_pick_from_role_assets(client):
    big = upload(client, b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024 + 10))
    assert big.status_code == 413
    picked = client.post(f"{BASE}/references", json={"from_asset": "avatar"})
    assert picked.status_code == 200, picked.text
    assert picked.json()["data"]["references"] == [{"file": "ref-1.png", "source": "user"}]
    assert client.post(f"{BASE}/references", json={"from_asset": "logo"}).status_code == 422


def test_completion_describes_draws_turnaround_and_confirm_makes_it_ready(client, caplog):
    caplog.set_level("INFO")
    chat_calls, image_calls = setup_providers(client)
    reference = upload(client, png()).json()["data"]
    assert reference["status"] == "draft"
    stored = client.get(f"{BASE}/references/ref-1.png").content
    completed = client.post(f"{BASE}/complete")
    assert completed.status_code == 200, completed.text
    data = completed.json()["data"]
    assert data["style_description"].startswith("日系") and data["appearance_points"] == "粉色长发；浅紫眼睛"
    assert len(chat_calls) == 1 and "image_url" in chat_calls[0].content.decode()
    # The one reference goes to images/edits byte for byte; the key only as the bearer token.
    [edit] = image_calls
    assert edit.url.path.endswith("/images/edits") and files_of(edit) == [stored]
    assert edit.headers["Authorization"] == f"Bearer {SECRET}"
    preview = client.get(f"{BASE}/complete/{data['turnaround_token']}/image")
    assert preview.status_code == 200 and preview.content.startswith(b"\x89PNG")
    # Not saved until confirmed.
    assert client.get(BASE).json()["data"]["status"] == "draft"
    confirmed = client.put(BASE, json={"style_description": data["style_description"],
                                       "appearance_points": data["appearance_points"],
                                       "turnaround_token": data["turnaround_token"]})
    assert confirmed.status_code == 200, confirmed.text
    style = confirmed.json()["data"]
    assert style["status"] == "ready" and style["confirmed_at"].endswith("+08:00")
    assert style["references"] == [{"file": "ref-1.png", "source": "user"}, {"file": "ref-2.png", "source": "ai_turnaround"}]
    # A used token is gone; a second reference resets to draft.
    assert client.get(f"{BASE}/complete/{data['turnaround_token']}/image").status_code == 404
    assert upload(client, png()).json()["data"]["status"] == "draft"
    logs = client.app.state.runtime_log_buffer.tail(100)
    assert any(item["message"] == "sticker_style_completed" for item in logs)
    assert SECRET not in json.dumps(logs, ensure_ascii=False) and "粉色长发" not in json.dumps(logs, ensure_ascii=False)


def test_completion_needs_exactly_one_reference_and_the_right_providers(client):
    assert client.post(f"{BASE}/complete").status_code == 422
    upload(client, png())
    assert client.post(f"{BASE}/complete").json()["error"]["code"] == "NO_ACTIVE_PROVIDER"
    setup_providers(client, vision_status=400)
    unavailable = client.post(f"{BASE}/complete")
    assert unavailable.status_code == 409 and unavailable.json()["error"]["code"] == "STICKER_TAGGING_UNAVAILABLE"
    upload(client, png())
    assert client.post(f"{BASE}/complete").status_code == 422  # two references


def test_completion_refuses_without_image_provider_or_edits_and_when_busy(client):
    upload(client, png())
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="chat-model")).status_code == 201
    client.app.state.desktop.set_active_provider("provider-1")
    missing = client.post(f"{BASE}/complete")
    assert missing.status_code == 503 and missing.json()["error"]["code"] == "NO_IMAGE_PROVIDER"


def test_edits_unsupported_and_busy(client):
    upload(client, png())
    _chat, image_calls = setup_providers(client, edits_ok=False)
    refused = client.post(f"{BASE}/complete")
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "IMAGE_PROVIDER_EDITS_UNSUPPORTED"
    assert image_calls == []


def test_busy_role_returns_409(client):
    upload(client, png())
    setup_providers(client)
    slot = sticker_drawing.DrawSlot(client.app, ROLE)
    assert slot.try_acquire()
    try:
        busy = client.post(f"{BASE}/complete")
        assert busy.status_code == 409 and busy.json()["error"]["code"] == "STICKER_DRAW_BUSY"
    finally:
        slot.release()


def test_confirm_validation(client):
    assert client.put(BASE, json={"style_description": "a", "appearance_points": "b"}).json()["error"]["details"]["field"] == "references"
    upload(client, png())
    too_long = client.put(BASE, json={"style_description": "长" * 301, "appearance_points": "b"})
    assert too_long.status_code == 422
    assert client.put(BASE, json={"style_description": "a", "appearance_points": "b",
                                  "turnaround_token": "0" * 24}).status_code == 404
    ready = client.put(BASE, json={"style_description": "画风", "appearance_points": "要点"}).json()["data"]
    assert ready["status"] == "ready"


def test_style_travels_with_export_and_import_and_tokens_are_per_role(client):
    upload(client, png())
    assert client.put(BASE, json={"style_description": "画风", "appearance_points": "要点"}).status_code == 200
    exported = client.get(f"/api/v1/roles/{ROLE}/export")
    assert exported.status_code == 200
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        names = set(archive.namelist())
        assert {"sticker_style/style.json", "sticker_style/ref-1.png"} <= names
        assert json.loads(archive.read("sticker_style/style.json"))["status"] == "ready"
    imported = client.post("/api/v1/roles/import?on_conflict=new_role", content=exported.content,
                           headers={"Content-Type": "application/zip"})
    assert imported.status_code == 201, imported.text
    other = imported.json()["data"]["role_id"]
    assert other != ROLE
    style = client.get(f"/api/v1/roles/{other}/sticker-style").json()["data"]
    assert style["status"] == "ready" and style["style_description"] == "画风"
    assert client.get(f"/api/v1/roles/{other}/sticker-style/references/ref-1.png").content == \
        client.get(f"{BASE}/references/ref-1.png").content
    # A preview token of one role is not visible through another role's path.
    token = sticker_drawing.put_preview(client.app, ROLE, "turnaround", png())
    assert client.get(f"{BASE}/complete/{token}/image").status_code == 200
    assert client.get(f"/api/v1/roles/{other}/sticker-style/complete/{token}/image").status_code == 404


def test_import_rejects_a_broken_style_card(client):
    exported = client.get(f"/api/v1/roles/{ROLE}/export").content
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(exported)) as source, zipfile.ZipFile(buffer, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item))
        target.writestr("sticker_style/style.json", json.dumps({"schema_version": 1, "status": "ready",
                                                                "references": [{"file": "ref-1.png", "source": "user"}]}))
        target.writestr("sticker_style/ref-1.png", b"not a png")
    rejected = client.post("/api/v1/roles/import?on_conflict=new_role", content=buffer.getvalue(),
                           headers={"Content-Type": "application/zip"})
    assert rejected.status_code == 422


@pytest.mark.parametrize("path", ["/api/v1/roles/nobody/sticker-style"])
def test_unknown_role_is_404(client, path):
    assert client.get(path).status_code == 404
