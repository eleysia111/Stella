"""N11 sticker library (v1.1.3 K17): per-role storage, import pipeline, tagging, manifest, reload.

Only fake upstreams; images are generated in memory.
"""
from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import httpx
from PIL import Image

from app import stickers
from test_role_ai_stream import activate
from test_role_drafts import create
from test_role_notebook import env  # noqa: F401 (fixture reuse)

LABELS = {"name": "挥手打招呼", "description": "笑着挥手", "emotions": ["happy", "not-a-word"],
          "scenes": ["greeting", "good_morning", "praised", "thanks"], "tags": ["挥手", "x" * 30, "挥手"]}


def gif(frames=2, size=(16, 16), color=0):
    images = [Image.new("RGB", size, (color, i * 60, 0)) for i in range(frames)]
    output = io.BytesIO()
    images[0].save(output, format="GIF", save_all=frames > 1, append_images=images[1:], duration=100, loop=0)
    return output.getvalue()


def still(kind="PNG", color="red"):
    output = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(output, format=kind)
    return output.getvalue()


def animated(kind):
    output = io.BytesIO()
    frames = [Image.new("RGB", (16, 16), (i * 80, 0, 0)) for i in range(3)]
    frames[0].save(output, format=kind, save_all=True, append_images=frames[1:], duration=100, loop=0)
    return output.getvalue()


def tagger(app, calls, *, status=200, body=None):
    def respond(request):
        calls.append(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "secret upstream"}})
        content = json.dumps(body or LABELS, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
    app.state.role_ai_transport = httpx.MockTransport(respond)


def upload(client, files, role="wizard", **form):
    return client.post(f"/api/v1/roles/{role}/stickers/import", data=form,
                       files=[("files", (name, data, "application/octet-stream")) for name, data in files])


def wait(client, job_id, role="wizard"):
    for _ in range(200):
        view = client.get(f"/api/v1/roles/{role}/stickers/import/{job_id}").json()["data"]
        if view["status"] != "running":
            return view
        time.sleep(0.02)
    raise AssertionError("import did not finish")


def listing(client, role="wizard", **query):
    response = client.get(f"/api/v1/roles/{role}/stickers", params=query)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def manifest(runtime, role="wizard"):
    return json.loads((runtime.data_dir / "stickers" / role / "manifest.json").read_text(encoding="utf-8"))


def test_import_pipeline_sorts_every_kind_of_file(env, monkeypatch):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    calls = []
    tagger(app, calls)
    monkeypatch.setattr(stickers, "MAX_FILE_BYTES", 40_000)
    wave, png = gif(), still("PNG")
    files = [("早上好呀.gif", wave), ("脸红.png", png), ("单帧.gif", gif(frames=1)), ("照片.jpg", still("JPEG")),
             ("得意(1).gif", wave), ("愣住.webp", animated("WEBP")), ("动图.png", animated("PNG")),
             ("报告.png", b"%PDF-1.7 not an image"), ("伪装.gif", png), ("空.gif", b""), ("超大.gif", b"GIF89a" + b"x" * 50_000)]
    accepted = upload(client, files)
    assert accepted.status_code == 202, accepted.text
    view = wait(client, accepted.json()["data"]["job_id"])
    items = {item["filename"]: item for item in view["items"]}
    assert view["status"] == "done" and view["total"] == len(files) == view["done"]
    assert (items["早上好呀.gif"]["status"], items["早上好呀.gif"]["send_mode"], items["早上好呀.gif"]["tagging"]) == ("imported", "sticker", "done")
    for name in ("脸红.png", "单帧.gif", "照片.jpg"):
        assert (items[name]["status"], items[name]["send_mode"]) == ("imported", "image"), name
    assert items["得意(1).gif"]["status"] == "duplicate" and items["得意(1).gif"]["slug"] == items["早上好呀.gif"]["slug"]
    assert items["伪装.gif"]["status"] == "duplicate"  # a PNG named .gif is recognised by its header
    assert (items["愣住.webp"]["status"], items["愣住.webp"]["collect_reason"]) == ("collect_only", "animated_webp")
    assert (items["动图.png"]["status"], items["动图.png"]["collect_reason"]) == ("collect_only", "animated_png")
    assert {name: items[name]["reason_code"] for name in ("报告.png", "空.gif", "超大.gif")} == {
        "报告.png": "STICKER_FORMAT_UNSUPPORTED", "空.gif": "STICKER_EMPTY", "超大.gif": "STICKER_TOO_LARGE"}
    # Tagging went out as image blocks and the output was held to the vocabulary.
    assert calls and calls[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    sticker = next(item for item in listing(client)["items"] if item["slug"] == items["早上好呀.gif"]["slug"])
    assert (sticker["emotions"], sticker["scenes"], sticker["tags"]) == (["happy"], ["greeting", "good_morning", "praised"], ["挥手", "x" * 12])
    assert sticker["last_sent_at"] is None and sticker["sent_count"] == 0
    # The Core manifest holds only what may be sent automatically, for this role only.
    assets = manifest(runtime)["assets"]
    modes = {asset["slug"]: asset["metadata"]["delivery_mode"] for asset in assets}
    assert modes[items["早上好呀.gif"]["slug"]] == "paste_gif" and modes[items["脸红.png"]["slug"]] == "image"
    assert items["愣住.webp"]["slug"] not in modes
    assert all(asset["persona_tags"] == ["wizard"] for asset in assets)
    text = json.dumps(app.state.runtime_log_buffer.snapshot(), ensure_ascii=False)
    assert "早上好呀" not in text and "挥手打招呼" not in text and "secret upstream" not in text


def test_provider_that_cannot_see_images_leaves_stickers_untagged(env):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    calls = []
    tagger(app, calls, status=400)
    view = wait(client, upload(client, [("a.gif", gif()), ("b.png", still())]).json()["data"]["job_id"])
    assert [(item["status"], item["send_mode"], item["tagging"]) for item in view["items"]] == [
        ("imported", "untagged", "image_unsupported"), ("imported", "untagged", "image_unsupported")]
    assert len(calls) == 1  # the second file does not ask again
    data = listing(client)
    assert data["tagging_capability"]["image_input"] == "unsupported" and data["counts"]["untagged"] == 2
    assert data["tagging_capability"]["provider_name"] == "AI"
    assert manifest(runtime)["assets"] == []  # untagged stickers are never sent
    slug = view["items"][0]["slug"]
    retag = client.post(f"/api/v1/roles/wizard/stickers/{slug}/retag")
    assert (retag.status_code, retag.json()["error"]["code"]) == (409, "STICKER_TAGGING_UNAVAILABLE")
    # Tagging the sticker by hand makes it sendable.
    patched = client.patch(f"/api/v1/roles/wizard/stickers/{slug}", json={"emotions": ["shy"]})
    assert patched.status_code == 200 and patched.json()["data"]["send_mode"] == "sticker"
    assert [asset["slug"] for asset in manifest(runtime)["assets"]] == [slug]


def test_auto_tag_choice_is_remembered_and_batches_over_fifty_are_refused(env):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    calls = []
    tagger(app, calls)
    view = wait(client, upload(client, [("a.gif", gif())], auto_tag="false").json()["data"]["job_id"])
    assert view["items"][0]["tagging"] == "skipped" and calls == []
    assert listing(client)["import_preferences"] == {"auto_tag": False}
    view = wait(client, upload(client, [("b.gif", gif(color=200))]).json()["data"]["job_id"])
    assert view["items"][0]["tagging"] == "skipped" and calls == []  # omitted -> last choice
    too_many = upload(client, [(f"{i}.png", still()) for i in range(51)])
    assert (too_many.status_code, too_many.json()["error"]["code"]) == (422, "STICKER_IMPORT_TOO_MANY")
    assert too_many.json()["error"]["details"]["count"] == 51
    app.state.sticker_jobs["busy"] = {"job_id": "busy", "role_id": "wizard", "status": "running", "items": [], "finished_at": None}
    busy = upload(client, [("c.png", still())])
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "STICKER_IMPORT_IN_PROGRESS")


def test_libraries_are_per_role_and_never_shared(env):  # noqa: F811
    runtime, app, client = env
    create(client); create(client, "other"); activate(app)
    tagger(app, [])
    job = upload(client, [("a.gif", gif())]).json()["data"]["job_id"]
    slug = wait(client, job)["items"][0]["slug"]
    assert listing(client, "other")["items"] == []
    for method, path in (("get", f"stickers/{slug}/file"), ("get", f"stickers/import/{job}"),
                         ("patch", f"stickers/{slug}"), ("delete", f"stickers/{slug}"), ("post", f"stickers/{slug}/retag")):
        response = getattr(client, method)(f"/api/v1/roles/other/{path}", **({"json": {"enabled": False}} if method == "patch" else {}))
        assert response.status_code == 404, (method, path, response.text)
    assert client.get(f"/api/v1/roles/wizard/stickers/{slug}/file").content == gif()
    assert not (runtime.data_dir / "stickers" / "other" / "manifest.json").exists()
    assert client.get("/api/v1/roles/missing/stickers").status_code == 404


def test_edit_disable_delete_and_hot_reload(env):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    tagger(app, [])
    view = wait(client, upload(client, [("a.gif", gif()), ("b.png", still())]).json()["data"]["job_id"])
    animated_slug, still_slug = view["items"][0]["slug"], view["items"][1]["slug"]
    reloads = []
    app.state.stella_service = SimpleNamespace(
        runtime=SimpleNamespace(config=SimpleNamespace(role_id="wizard", sticker_manifest="x")),
        reload_sticker_catalog=lambda: reloads.append(1) or 0)
    base = "/api/v1/roles/wizard/stickers/"
    assert client.patch(base + animated_slug, json={"allow_image_send": False}).status_code == 422
    assert client.patch(base + animated_slug, json={"emotions": ["joy"]}).status_code == 422
    assert client.patch(base + animated_slug, json={"tags": ["暴力"]}).json()["data"]["blocked_by_policy"] is True
    off = client.patch(base + still_slug, json={"allow_image_send": False}).json()["data"]
    assert off["send_mode"] == "image_disabled"
    assert still_slug not in {asset["slug"] for asset in manifest(runtime)["assets"]}
    assert client.patch(base + animated_slug, json={"enabled": False}).json()["data"]["enabled"] is False
    assert manifest(runtime)["assets"] == []
    assert client.delete(base + still_slug).status_code == 200
    assert not list((runtime.data_dir / "stickers" / "wizard").glob(f"{still_slug}.*"))
    assert client.get(base + still_slug + "/file").status_code == 404
    assert len(reloads) == 4  # each successful change (not the two 422s) reloads the running companion
    before = listing(client)["items"]
    tagger(app, [], body={**LABELS, "name": "另一个名字", "emotions": ["sad"]})
    suggestion = client.post(base + animated_slug + "/retag").json()["data"]
    assert suggestion["saved"] is False and suggestion["suggestion"]["emotions"] == ["sad"]
    assert listing(client)["items"] == before  # a retag suggestion is never saved by itself


def test_deleting_a_draft_role_removes_its_library(env):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    tagger(app, [])
    wait(client, upload(client, [("a.gif", gif())], auto_tag="false").json()["data"]["job_id"])
    assert (runtime.data_dir / "stickers" / "wizard").exists()
    deleted = client.delete("/api/v1/roles/wizard")
    assert deleted.status_code == 200, deleted.text
    assert not (runtime.data_dir / "stickers" / "wizard").exists()


def test_sidecar_manifest_is_created_per_role(tmp_path):
    path = stickers.ensure_manifest(tmp_path, "shiroha")
    assert path == tmp_path.resolve() / "stickers" / "shiroha" / "manifest.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"assets": []}
    assert stickers.ensure_manifest(tmp_path, "shiroha") == path


def test_recently_sent_sort_uses_only_this_roles_sticker_sent_records(env):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    tagger(app, [])
    view = wait(client, upload(client, [("a.gif", gif()), ("b.gif", gif(color=120)), ("c.png", still())]).json()["data"]["job_id"])
    a, b, c = (item["slug"] for item in view["items"])
    runtime.store.audit("sticker_sent", a, {"role_id": "wizard", "delivery_mode": "paste_gif"})
    runtime.store.audit("sticker_sent", a, {"role_id": "wizard", "delivery_mode": "paste_gif"})
    time.sleep(1.1)  # audit timestamps have one-second resolution
    runtime.store.audit("sticker_sent", b, {"role_id": "wizard", "delivery_mode": "paste_gif"})
    runtime.store.audit("sticker_sent", c, {"role_id": "other", "delivery_mode": "image"})  # another role's record
    items = listing(client, sort="last_sent")["items"]
    assert [item["slug"] for item in items] == [b, a, c]
    by_slug = {item["slug"]: item for item in items}
    assert (by_slug[a]["sent_count"], by_slug[b]["sent_count"], by_slug[c]["sent_count"]) == (2, 1, 0)
    assert by_slug[c]["last_sent_at"] is None and by_slug[b]["last_sent_at"].endswith("+08:00")
    assert "acting_cute" in stickers.SCENES and "daily" not in stickers.SCENES
    assert client.patch(f"/api/v1/roles/wizard/stickers/{a}", json={"scenes": ["acting_cute"]}).json()["data"]["sent_count"] == 2
