"""K46 (v1.2): batch delete and batch retag of a role's sticker library.

Only fake upstreams; images are generated in memory."""
from __future__ import annotations

import json
import time

import httpx

from app import stickers
from test_role_ai_stream import activate
from test_role_drafts import create
from test_role_notebook import env  # noqa: F401 (fixture reuse)
from test_stickers import LABELS, gif, listing, manifest, still, upload, wait

BASE = "/api/v1/roles/wizard/stickers"


def _untagged(client, count):
    files = [(f"{index}.gif", gif(color=index * 10)) for index in range(count)]
    view = wait(client, upload(client, files, auto_tag="false").json()["data"]["job_id"])
    return [item["slug"] for item in view["items"]]


def _retag_wait(client, job_id):
    for _ in range(300):
        view = client.get(f"{BASE}/batch-retag/{job_id}").json()["data"]
        if view["status"] != "running":
            return view
        time.sleep(0.02)
    raise AssertionError("batch retag did not finish")


def _logs(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


class FakeCooldown:
    """Stands in for K41's shared cooldown so a test never waits seconds."""

    def __init__(self):
        self.noted = 0
        self.successes = 0

    def remaining(self):
        return 0.0

    def note_rate_limited(self, retry_after=None):
        self.noted += 1
        return 0.0

    def note_success(self):
        self.successes += 1


def scripted(app, calls, statuses):
    """Answers with the next status from ``statuses`` (200 = labels), then 200 forever."""
    def respond(request):
        calls.append(json.loads(request.content))
        status = statuses.pop(0) if statuses else 200
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "secret upstream"}})
        content = json.dumps(LABELS, ensure_ascii=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}, "finish_reason": "stop"}]})
    app.state.role_ai_transport = httpx.MockTransport(respond)


def test_batch_delete_removes_files_and_both_records_in_one_write(env):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    scripted(app, [], [])
    slugs = _untagged(client, 3)
    missing = "s-000000000000"
    response = client.post(f"{BASE}/batch-delete", json={"slugs": [slugs[0], slugs[1], slugs[0], missing]})
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"deleted": slugs[:2], "missing": [missing]}
    assert [item["slug"] for item in listing(client)["items"]] == [slugs[2]]
    directory = runtime.data_dir / "stickers" / "wizard"
    assert not any(directory.glob(f"{slugs[0]}.*")) and any(directory.glob(f"{slugs[2]}.*"))
    assert _logs(app, "sticker_batch_deleted")[-1]["detail"]["count"] == 2
    assert client.post(f"{BASE}/batch-delete", json={"slugs": []}).status_code == 422
    assert client.post(f"{BASE}/batch-delete", json={"slugs": ["../x"]}).status_code == 422
    too_many = [f"s-{index:012x}" for index in range(201)]
    assert client.post(f"{BASE}/batch-delete", json={"slugs": too_many}).status_code == 422


def test_batch_retag_saves_each_result_at_once(env, monkeypatch):  # noqa: F811
    runtime, app, client = env
    create(client); activate(app)
    monkeypatch.setattr(stickers, "_shared_cooldown", lambda: FakeCooldown())
    scripted(app, [], [])
    slugs = _untagged(client, 3)
    client.patch(f"{BASE}/{slugs[2]}", json={"name": "我自己起的名", "emotions": ["shy"]})  # tagged by hand
    calls: list = []
    scripted(app, calls, [])
    started = client.post(f"{BASE}/batch-retag", json={"untagged": True})
    assert started.status_code == 202, started.text
    assert started.json()["data"]["total"] == 2  # only the two still waiting for labels
    view = _retag_wait(client, started.json()["data"]["job_id"])
    assert (view["status"], view["total"], view["done"], view["failed"]) == ("done", 2, 2, 0)
    assert {item["slug"]: item["tagging"] for item in view["items"]} == {slugs[0]: "done", slugs[1]: "done"}
    items = {item["slug"]: item for item in listing(client)["items"]}
    assert items[slugs[0]]["name"] == LABELS["name"] and items[slugs[0]]["send_mode"] == "sticker"
    library = json.loads((runtime.data_dir / "stickers" / "wizard" / "library.json").read_text(encoding="utf-8"))
    assert {row["slug"]: row["tagging"] for row in library["stickers"]}[slugs[0]] == "done"
    assert len(calls) == 2
    # A name the user typed is kept; the labels are replaced.
    view = _retag_wait(client, client.post(f"{BASE}/batch-retag", json={"slugs": [slugs[2]]}).json()["data"]["job_id"])
    assert view["items"] == [{"slug": slugs[2], "tagging": "done"}]
    item = next(row for row in listing(client)["items"] if row["slug"] == slugs[2])
    assert item["name"] == "我自己起的名" and item["emotions"] == ["happy"]
    assert {asset["slug"] for asset in manifest(runtime)["assets"]} == set(slugs)
    finished = _logs(app, "sticker_batch_retag_finished")[-1]["detail"]
    assert (finished["total"], finished["done"], finished["failed"]) == (1, 1, 0)
    text = json.dumps(app.state.runtime_log_buffer.snapshot(), ensure_ascii=False)
    assert LABELS["name"] not in text and "secret upstream" not in text


def test_failures_keep_their_reason_and_429_waits_the_shared_cooldown(env, monkeypatch):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    cooldown = FakeCooldown()
    monkeypatch.setattr(stickers, "_shared_cooldown", lambda: cooldown)
    scripted(app, [], [])
    slugs = _untagged(client, 3)
    # 1st sticker: 429 then fine; 2nd: 429 three times; 3rd: a server error.
    scripted(app, [], [429, 200, 429, 429, 429, 500, 500])
    view = _retag_wait(client, client.post(f"{BASE}/batch-retag", json={"slugs": slugs}).json()["data"]["job_id"])
    assert [item["tagging"] for item in view["items"]] == ["done", "rate_limited", "failed"]
    assert (view["done"], view["failed"]) == (3, 2)
    assert cooldown.noted == 4 and cooldown.successes == 1
    items = {item["slug"]: item for item in listing(client)["items"]}
    assert items[slugs[1]]["send_mode"] == "untagged"


def test_a_provider_that_cannot_see_images_is_refused_up_front(env):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    scripted(app, [], [])
    slugs = _untagged(client, 2)
    calls: list = []
    scripted(app, calls, [400])  # learns that the provider cannot see images, stops asking
    view = _retag_wait(client, client.post(f"{BASE}/batch-retag", json={"slugs": slugs}).json()["data"]["job_id"])
    assert [item["tagging"] for item in view["items"]] == ["image_unsupported", "image_unsupported"]
    assert len(calls) == 1
    refused = client.post(f"{BASE}/batch-retag", json={"slugs": slugs})
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "STICKER_TAGGING_UNAVAILABLE")


def test_one_job_per_role_and_cancel(env, monkeypatch):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    scripted(app, [], [])
    slugs = _untagged(client, 2)
    app.state.sticker_jobs["busy"] = {"job_id": "busy", "role_id": "wizard", "kind": "retag", "status": "running",
                                      "cancel": False, "items": [], "finished_at": None}
    for response in (client.post(f"{BASE}/batch-retag", json={"slugs": slugs}),
                     client.post(f"{BASE}/batch-delete", json={"slugs": slugs}),
                     upload(client, [("c.png", still())])):
        assert (response.status_code, response.json()["error"]["code"]) == (409, "STICKER_JOB_BUSY")
    app.state.sticker_jobs["busy"]["kind"] = "import"
    response = client.post(f"{BASE}/batch-delete", json={"slugs": slugs})
    assert (response.status_code, response.json()["error"]["code"]) == (409, "STICKER_JOB_BUSY")
    app.state.sticker_jobs.pop("busy")

    monkeypatch.setattr(stickers, "_shared_cooldown", lambda: FakeCooldown())
    gate = {"open": False}

    async def slow(_app, _data):
        import asyncio
        while not gate["open"]:
            await asyncio.sleep(0.01)
        return {"name": "x", "description": "", "emotions": ["happy"], "scenes": [], "tags": []}
    monkeypatch.setattr(stickers, "tag_image", slow)
    job_id = client.post(f"{BASE}/batch-retag", json={"slugs": slugs}).json()["data"]["job_id"]
    cancelled = client.post(f"{BASE}/batch-retag/{job_id}/cancel").json()["data"]
    assert cancelled["job_id"] == job_id
    gate["open"] = True
    view = _retag_wait(client, job_id)
    assert view["status"] == "cancelled" and view["items"][-1]["tagging"] == "cancelled"
    assert client.get(f"{BASE}/batch-retag/nope").json()["error"]["code"] == "STICKER_JOB_NOT_FOUND"
    assert client.get(f"/api/v1/roles/wizard/stickers/import/{job_id}").json()["error"]["code"] == "STICKER_IMPORT_NOT_FOUND"


def test_selection_must_be_slugs_or_untagged(env):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    for body in ({}, {"untagged": False}, {"slugs": ["s-000000000000"], "untagged": True}, {"slugs": []}):
        assert client.post(f"{BASE}/batch-retag", json=body).status_code == 422, body


def test_a_version_verified_by_stella_clears_the_unverified_hint(monkeypatch):
    from types import SimpleNamespace

    from stella.capabilities import CapabilityStatus

    def app_for(version, acceptance="pending"):
        status = CapabilityStatus("send_animated_emoji", "degraded", "pending",
                                  {"client_version": version, "animated_emoji_live_acceptance": acceptance})
        channel = SimpleNamespace(capability_status=lambda: {"send_animated_emoji": status})
        return SimpleNamespace(state=SimpleNamespace(channel_manager=SimpleNamespace(running=lambda: True),
                                                     stella_service=SimpleNamespace(channel=channel)))
    monkeypatch.setattr(stickers, "STICKER_LIVE_VERIFIED_CLIENTS", frozenset({"9.9.9.9"}))
    assert stickers.send_capability(app_for("9.9.9.9"))["status"] == "verified"
    unverified = stickers.send_capability(app_for("4.0.0.1"))
    assert (unverified["status"], unverified["sticker_live_verified"]) == ("unverified", False)
    assert stickers.send_capability(app_for("4.0.0.1", "single_multiframe_gif_verified"))["status"] == "verified"
    # K46b: Stella's own live run also verifies image sends; the bridge's flag alone does not.
    assert stickers.send_capability(app_for("9.9.9.9"))["image_send_verified"] is True
    assert stickers.send_capability(app_for("4.0.0.1", "single_multiframe_gif_verified"))["image_send_verified"] is False


def test_k46b_4_2_0_53_is_verified_after_the_live_run():
    from app import stickers
    assert "4.2.0.53" in stickers.STICKER_LIVE_VERIFIED_CLIENTS
