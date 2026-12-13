"""K19a (N12 §2): image providers, tested only against a fake image upstream."""
from __future__ import annotations

import asyncio
import base64
import io
import json

import httpx
import pytest
from fastapi import HTTPException

from test_desktop_api import SECRET, baseline_runtime_database, client, provider, runtime  # noqa: F401 (fixtures)

PRIVATE_PROMPT_MARK = "连接测试"


def png(*, transparent=True, size=(64, 64)) -> bytes:
    from PIL import Image
    if transparent:
        image = Image.new("RGBA", size, (0, 0, 0, 0))
        for x in range(16, 48):
            for y in range(16, 48):
                image.putpixel((x, y), (250, 200, 0, 255))
    else:
        image = Image.new("RGB", size, (255, 255, 255))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def b64_body(data: bytes) -> dict:
    return {"created": 1, "data": [{"b64_json": base64.b64encode(data).decode()}]}


def image_provider(**patch):
    return provider(id="img-1", name="画图", kind="image", endpoint="https://images.invalid/v1",
                    selected_model="gpt-image-test", **patch)


class Upstream:
    """Records every request; ``routes`` maps (method, path) to a list of responders."""

    def __init__(self, **routes):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request):
        self.calls.append(request)
        queue = self.routes[request.url.path.rsplit("/", 1)[-1]]
        responder = queue.pop(0) if len(queue) > 1 else queue[0]
        return responder(request) if callable(responder) else responder

    def by(self, name):
        return [call for call in self.calls if call.url.path.endswith("/" + name)]


def install(client, upstream):
    client.app.state.provider_test_transport = httpx.MockTransport(upstream)


def create_image_provider(client, **patch):
    response = client.post("/api/v1/settings/providers", json=image_provider(**patch))
    assert response.status_code == 201, response.text
    assert response.json()["data"]["kind"] == "image"
    return response


def run_test(client):
    return client.post("/api/v1/settings/providers/img-1/test", json={"mode": "image"})


def multipart_files(request: httpx.Request) -> dict[str, list[bytes]]:
    """Field name → file bodies of a multipart/form-data request."""
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    files: dict[str, list[bytes]] = {}
    for part in request.content.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, body = part.split(b"\r\n\r\n", 1)
        if b"filename=" not in head:
            continue
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        files.setdefault(name, []).append(body.removesuffix(b"\r\n"))
    return files


def multipart_fields(request: httpx.Request) -> dict[str, str]:
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    fields = {}
    for part in request.content.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, body = part.split(b"\r\n\r\n", 1)
        if b"filename=" in head or b'name="' not in head:
            continue
        name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
        fields[name] = body.removesuffix(b"\r\n").decode()
    return fields


def stored_image_test(runtime):
    with runtime.store.transaction() as tx:
        row = tx.execute("SELECT payload_json FROM desktop_documents WHERE kind='provider_test' "
                         "AND scope_id='desktop' AND role_id='' AND id='img-1'").fetchone()
    return json.loads(row[0])["image"]


def test_b64_test_passes_reference_to_edits_and_stores_last_tests_image(client, runtime, caplog):
    caplog.set_level("DEBUG")
    create_image_provider(client)
    first, second = png(), png()
    upstream = Upstream(generations=[httpx.Response(200, json=b64_body(first))],
                        edits=[httpx.Response(200, json=b64_body(second))])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["mode"] == "image" and data["ok"] is True
    assert (data["generations_ok"], data["edits_ok"], data["transparent"]) == (True, True, True)
    assert type(data["latency_ms"]) is int and "error_code" not in data

    [generation] = upstream.by("generations")
    assert str(generation.url) == "https://images.invalid/v1/images/generations"
    assert generation.headers["Authorization"] == f"Bearer {SECRET}"
    body = json.loads(generation.content)
    assert body["model"] == "gpt-image-test" and body["size"] == "256x256"
    assert body["background"] == "transparent" and body["output_format"] == "png"
    [edit] = upstream.by("edits")
    assert edit.headers["Authorization"] == f"Bearer {SECRET}"
    # The image from step 1 is the reference of step 2, byte for byte.
    assert multipart_files(edit) == {"image": [first]}
    assert multipart_fields(edit)["model"] == "gpt-image-test"

    record = stored_image_test(runtime)
    assert record["tested"] == "image" and record["edits_ok"] is True and record["transparent"] is True
    public = client.get("/api/v1/settings/providers/img-1").json()["data"]
    assert public["last_tests"]["image"]["ok"] is True
    assert public["last_tests"]["image"]["edits_ok"] is True
    log = next(item for item in reversed(client.app.state.runtime_log_buffer.tail(50))
               if item["message"] == "image_provider_test_finished")
    assert log["detail"]["provider_id"] == "img-1" and log["detail"]["edits_ok"] is True
    assert log["detail"]["content_kind"] == "b64"
    encoded = base64.b64encode(first).decode()
    for text in (response.text, caplog.text, json.dumps(log, ensure_ascii=False)):
        assert SECRET not in text and encoded[:40] not in text and PRIVATE_PROMPT_MARK not in text


def test_url_response_is_downloaded_without_the_key(client):
    create_image_provider(client)
    image = png()
    upstream = Upstream(
        generations=[httpx.Response(200, json={"data": [{"url": "https://cdn.invalid/out/a.png"}]})],
        edits=[httpx.Response(200, json={"data": [{"url": "https://cdn.invalid/out/b.png"}]})],
        **{"a.png": [httpx.Response(200, content=image)], "b.png": [httpx.Response(200, content=image)]},
    )
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["ok"] is True
    downloads = [call for call in upstream.calls if call.url.host == "cdn.invalid"]
    assert len(downloads) == 2 and all("Authorization" not in call.headers for call in downloads)
    assert multipart_files(upstream.by("edits")[0]) == {"image": [image]}


@pytest.mark.parametrize("url,extra,reason", [
    ("http://cdn.invalid/a.png", {}, "image_url"),
    ("https://cdn.invalid/a.png", {"a.png": [httpx.Response(302, headers={"location": "https://evil.invalid/x.png"})]},
     "image_redirect"),
])
def test_url_must_be_https_and_redirects_stay_on_origin(client, runtime, url, extra, reason):
    create_image_provider(client)
    upstream = Upstream(generations=[httpx.Response(200, json={"data": [{"url": url}]})], **extra)
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "UPSTREAM_INVALID_RESPONSE" and error["details"]["reason"] == reason
    assert error["details"]["generations_ok"] is False
    assert not [call for call in upstream.calls if call.url.host == "evil.invalid"]
    assert stored_image_test(runtime)["generations_ok"] is False


def test_unknown_parameter_is_retried_once_without_optional_fields_and_opaque_is_not_transparent(client):
    create_image_provider(client)
    opaque = png(transparent=False)
    unknown = httpx.Response(400, json={"error": {"code": "unknown_parameter", "message": "background"}})
    upstream = Upstream(generations=[unknown, httpx.Response(200, json=b64_body(opaque))],
                        edits=[unknown, httpx.Response(200, json=b64_body(opaque))])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["generations_ok"], data["edits_ok"], data["transparent"]) == (True, True, False)
    assert data["ok"] is False
    first, retry = [json.loads(call.content) for call in upstream.by("generations")]
    assert {"background", "output_format"} <= set(first)
    assert not {"background", "output_format"} & set(retry)
    assert len(upstream.by("edits")) == 2
    assert "background" not in multipart_fields(upstream.by("edits")[1])


def test_a_second_400_is_not_retried_again(client):
    create_image_provider(client)
    upstream = Upstream(generations=[httpx.Response(400, json={"error": {"code": "bad_request"}})])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "UPSTREAM_INVALID_RESPONSE"
    assert len(upstream.by("generations")) == 2


def test_moderation_refusal_maps_to_rejected_without_retry(client):
    create_image_provider(client)
    upstream = Upstream(generations=[httpx.Response(
        400, json={"error": {"code": "moderation_blocked", "message": "private refusal text"}})])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "IMAGE_GENERATION_REJECTED"
    assert len(upstream.calls) == 1 and "private refusal text" not in response.text


def test_edits_unsupported_still_allows_in_use_and_reports_it(client, runtime):
    create_image_provider(client)
    upstream = Upstream(generations=[httpx.Response(200, json=b64_body(png()))],
                        edits=[httpx.Response(404, json={"error": {"message": "no edits"}})])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert (data["ok"], data["generations_ok"], data["edits_ok"]) == (False, True, False)
    assert data["error_code"] == "UPSTREAM_NOT_FOUND" and data["transparent"] is True
    active = client.put("/api/v1/settings/active-image-provider", json={"provider_id": "img-1"})
    assert active.status_code == 200, active.text
    assert active.json()["data"] == {"provider_id": "img-1", "model": "gpt-image-test", "generations_ok": True,
                                     "edits_ok": False, "applied": True, "requires_restart": False}
    settings = client.get("/api/v1/settings").json()["data"]
    assert settings["active_image_provider_id"] == "img-1" and settings["active_provider_id"] is None
    stored, test = client.app.state.desktop.active_image_provider()
    assert stored["id"] == "img-1" and test["edits_ok"] is False


def test_failed_generation_is_recorded_and_blocks_in_use(client, runtime):
    create_image_provider(client)
    install(client, Upstream(generations=[httpx.Response(401, json={"error": {"message": "bad key"}})]))
    response = run_test(client)
    assert response.status_code == 502 and response.json()["error"]["code"] == "UPSTREAM_UNAUTHORIZED"
    assert stored_image_test(runtime)["code"] == "UPSTREAM_UNAUTHORIZED"
    rejected = client.put("/api/v1/settings/active-image-provider", json={"provider_id": "img-1"})
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "CONFLICT"
    assert rejected.json()["error"]["details"]["reason"] == "image_test_required"
    public = client.get("/api/v1/settings/providers/img-1").json()["data"]["last_tests"]["image"]
    assert public["ok"] is False and public["generations_ok"] is False
    assert public["error_code"] == "UPSTREAM_UNAUTHORIZED"


def test_untested_image_provider_cannot_be_put_in_use(client):
    create_image_provider(client)
    rejected = client.put("/api/v1/settings/active-image-provider", json={"provider_id": "img-1"})
    assert rejected.status_code == 409 and rejected.json()["error"]["details"]["reason"] == "image_test_required"


def test_timeout_maps_to_upstream_timeout(client):
    create_image_provider(client)

    async def slow(_request):
        await asyncio.sleep(2)
        return httpx.Response(200, json=b64_body(png()))

    client.app.state.image_provider_test_timeout_seconds = 0.2
    install(client, Upstream(generations=[slow]))
    response = run_test(client)
    assert response.status_code == 504 and response.json()["error"]["code"] == "UPSTREAM_TIMEOUT"


def test_kind_is_fixed_after_creation(client):
    create_image_provider(client)
    changed = client.put("/api/v1/settings/providers/img-1", json={"kind": "chat"})
    assert changed.status_code == 422 and changed.json()["error"]["code"] == "INVALID_INPUT"
    same = client.put("/api/v1/settings/providers/img-1", json={"kind": "image", "name": "改名"})
    assert same.status_code == 200 and same.json()["data"]["kind"] == "image"
    listed = client.get("/api/v1/settings").json()["data"]["providers"]
    payload = [{key: value for key, value in item.items()
                if key not in {"apiKey", "apiKeyConfigured", "active", "last_test", "last_tests", "kind"}}
               for item in listed]
    # The bulk form without ``kind`` keeps the stored kind…
    kept = client.post("/api/v1/settings", json={"providers": payload})
    assert kept.status_code == 200, kept.text
    assert kept.json()["data"]["providers"][0]["kind"] == "image"
    # …and with a different one it is refused.
    payload[0]["kind"] = "chat"
    assert client.post("/api/v1/settings", json={"providers": payload}).status_code == 422
    assert client.app.state.desktop.settings()["providers"][0]["kind"] == "image"


def test_chat_and_image_in_use_slots_never_mix(client):
    from app.desktop import provider_kind
    create_image_provider(client)
    assert client.post("/api/v1/settings/providers", json=provider(selected_model="chat-model")).status_code == 201
    store = client.app.state.desktop
    with pytest.raises(HTTPException) as caught:
        store.set_active_provider("img-1")
    assert caught.value.status_code == 422 and caught.value.detail["code"] == "INVALID_INPUT"
    wrong = client.put("/api/v1/settings/active-image-provider", json={"provider_id": "provider-1"})
    assert wrong.status_code == 422 and wrong.json()["error"]["code"] == "INVALID_INPUT"
    # Test modes belong to their kind; listing models works for both.
    assert client.post("/api/v1/settings/providers/img-1/test", json={"mode": "generation"}).status_code == 422
    assert client.post("/api/v1/settings/providers/provider-1/test", json={"mode": "image"}).status_code == 422
    assert provider_kind(store.settings()["providers"][1]) == "chat"

    install(client, Upstream(generations=[httpx.Response(200, json=b64_body(png()))],
                             edits=[httpx.Response(200, json=b64_body(png()))]))
    assert run_test(client).status_code == 200
    assert client.put("/api/v1/settings/active-image-provider", json={"provider_id": "img-1"}).status_code == 200
    providers = {item["id"]: item for item in client.get("/api/v1/settings").json()["data"]["providers"]}
    assert providers["img-1"]["active"] is True and providers["provider-1"]["active"] is False
    # The chat path never sees the image provider.
    from app import role_ai
    with pytest.raises(HTTPException) as caught:
        role_ai._provider_snapshot(store)
    assert caught.value.detail["code"] == "NO_ACTIVE_PROVIDER"
    # The image provider in use cannot be deleted or disabled.
    deleted = client.delete("/api/v1/settings/providers/img-1")
    assert deleted.status_code == 409 and deleted.json()["error"]["code"] == "PROVIDER_IN_USE"
    disabled = client.put("/api/v1/settings/providers/img-1", json={"enabled": False})
    assert disabled.status_code == 409 and disabled.json()["error"]["code"] == "PROVIDER_IN_USE"
    cleared = client.delete("/api/v1/settings/active-image-provider")
    assert cleared.status_code == 200
    assert store.settings()["active_image_provider_id"] is None
    assert client.delete("/api/v1/settings/providers/img-1").status_code == 200


def test_legacy_providers_without_kind_are_chat_and_keep_their_tests(client, runtime):
    store = client.app.state.desktop
    legacy = {"api": {"baseUrl": "http://localhost:8765/api", "apiKey": "", "timeout": 30000, "retryAttempts": 3},
              "providers": [{"id": "old", "name": "旧", "type": "openai", "endpoint": "https://models.invalid/v1",
                             "apiKey": "", "enabled": True, "selected_model": "m"}],
              "active_provider_id": None,
              "advanced": {"logLevel": "info", "enableCache": True, "cacheTTL": 3600,
                           "enableMetrics": True, "autoBackup": False}}
    with runtime.store.transaction() as tx:
        store._schema(tx)
        store._save(tx, "settings", "desktop", "settings", legacy)
    fingerprint = store.provider_test_fingerprint(legacy["providers"][0])
    assert store.record_provider_test("old", fingerprint, {
        "reachable": True, "tested": "generation", "generation_ok": True, "model": "m",
        "checked_at": "2026-11-20T10:00:00+08:00", "latency_ms": 5})
    data = client.get("/api/v1/settings").json()["data"]
    assert data["active_image_provider_id"] is None
    assert data["providers"][0]["kind"] == "chat"
    assert data["providers"][0]["last_tests"]["generation"]["ok"] is True
    assert client.get("/api/v1/settings/providers/old").json()["data"]["kind"] == "chat"
    # A legacy provider is a chat provider: no image test, and it cannot become the image one.
    assert client.post("/api/v1/settings/providers/old/test", json={"mode": "image"}).status_code == 422
    assert client.put("/api/v1/settings/providers/old", json={"kind": "image"}).status_code == 422


def test_edits_step_uses_the_drawing_size_and_names_a_dropped_connection(client, runtime):
    """K19a field test: a relay dropped 256×256 edits but draws 1024×1024 edits fine."""
    create_image_provider(client)

    def dropped(request):
        raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=request)

    upstream = Upstream(generations=[httpx.Response(200, json=b64_body(png()))], edits=[dropped])
    install(client, upstream)
    response = run_test(client)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["edits_ok"] is False and data["error_code"] == "UPSTREAM_UNREACHABLE"
    assert multipart_fields(upstream.by("edits")[0])["size"] == "1024x1024"
    assert json.loads(upstream.by("generations")[0].content)["size"] == "256x256"
    assert stored_image_test(runtime)["reason"] == "remote_protocol"
