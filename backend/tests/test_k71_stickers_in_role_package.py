"""K71 (D30): the sticker library travels inside a .sor role package."""
from __future__ import annotations

import hashlib
import io
import json
import os
import time
import zipfile
from collections import namedtuple

import pytest
from PIL import Image

from app import role_package_stickers as package_stickers
from app import stickers
from test_desktop_api import SECRET, baseline_runtime_database, client, runtime  # noqa: F401 (fixtures)

ROLE = "shiroha"


def gif(color=0) -> bytes:
    frames = [Image.new("RGB", (16, 16), (color, index * 60, 0)) for index in range(2)]
    output = io.BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    return output.getvalue()


def png(color="red") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (20, 20), color).save(output, format="PNG")
    return output.getvalue()


def add_stickers(runtime, files, role=ROLE):
    """Straight into the library (the N11 import job is covered by test_stickers.py)."""
    for name, data in files:
        stickers._store_one(runtime, role, stickers.inspect_image(data), data, name, None, "skipped")


def listing(client, role=ROLE):
    return client.get(f"/api/v1/roles/{role}/stickers").json()["data"]


def label(client, slug, role=ROLE, **fields):
    response = client.patch(f"/api/v1/roles/{role}/stickers/{slug}", json=fields)
    assert response.status_code == 200, response.text


def export(client, include=True, role=ROLE):
    response = client.get(f"/api/v1/roles/{role}/export", params={"include_stickers": "true" if include else "false"})
    assert response.status_code == 200, response.text
    return response


def import_package(client, raw):
    return client.post("/api/v1/roles/import?on_conflict=new_role", content=raw,
                       headers={"Content-Type": "application/zip"})


def rewrite(raw, *, drop=(), add=None, change=None):
    """Copy a package, dropping, replacing or adding entries."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(buffer, "w") as target:
        for item in source.infolist():
            if item.filename in drop:
                continue
            content = source.read(item)
            if change and item.filename in change:
                content = change[item.filename](content)
            target.writestr(item, content)
        for name, content in (add or {}).items():
            target.writestr(name, content)
    return buffer.getvalue()


def role_ids(client):
    return {item["role_id"] for item in client.get("/api/v1/roles", params={"pageSize": 100}).json()["data"]["items"]}


@pytest.fixture
def library(client, runtime):
    add_stickers(runtime, [("hi.gif", gif()), ("red.png", png())])
    items = listing(client)["items"]
    animated = next(item for item in items if item["animated"])
    still = next(item for item in items if not item["animated"])
    label(client, animated["slug"], name="早上好", emotions=["happy"], scenes=["good_morning"], tags=["挥手"])
    label(client, still["slug"], name="红色", allow_image_send=False, enabled=False)
    return {"animated": animated["slug"], "still": still["slug"]}


def test_export_without_stickers_is_unchanged(client, library):
    plain = client.get(f"/api/v1/roles/{ROLE}/export")
    explicit = export(client, include=False)
    with zipfile.ZipFile(io.BytesIO(plain.content)) as first, zipfile.ZipFile(io.BytesIO(explicit.content)) as second:
        assert sorted(first.namelist()) == sorted(second.namelist())
        assert not any(name.startswith("stickers/") for name in first.namelist())
        for name in first.namelist():
            if name == "manifest.json":  # a bundled role's manifest is stamped with the export time
                strip = lambda raw: {k: v for k, v in json.loads(raw).items() if k != "created_at"}  # noqa: E731
                assert strip(first.read(name)) == strip(second.read(name))
            else:
                assert first.read(name) == second.read(name)


def test_list_counts_total_bytes(client, library):
    data = listing(client)
    assert data["counts"]["total_bytes"] == sum(item["bytes"] for item in data["items"]) > 0


def test_round_trip_into_a_new_role(client, library):
    response = export(client)
    assert response.headers["X-Stella-Stickers-Skipped"] == "0"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = set(archive.namelist())
        packed = json.loads(archive.read("stickers/library.json"))
        stored = [item for item in archive.infolist() if item.filename.startswith("stickers/s-")]
    assert "stickers/manifest.json" not in names
    assert len(stored) == 2 and all(item.compress_type == zipfile.ZIP_STORED for item in stored)
    for entry in packed["stickers"]:
        # Sending statistics, import time and local preferences stay on this machine.
        assert not {"imported_at", "last_sent_at", "sent_count", "tagging", "role_id"} & set(entry)

    imported = import_package(client, response.content)
    assert imported.status_code == 201, imported.text
    body = imported.json()["data"]
    other = body["role_id"]
    assert other != ROLE
    assert body["stickers"] == {"imported": 2, "duplicate": 0, "skipped": 0}
    source = {item["slug"]: item for item in listing(client)["items"]}
    copied = {item["slug"]: item for item in listing(client, other)["items"]}
    assert copied.keys() == source.keys()
    for slug, item in copied.items():
        for key in ("name", "description", "emotions", "scenes", "tags", "enabled", "allow_image_send", "source",
                    "format", "animated", "send_mode"):
            assert item[key] == source[slug][key], key
        assert item["sent_count"] == 0 and item["last_sent_at"] is None
        assert client.get(f"/api/v1/roles/{other}/stickers/{slug}/file").content == \
            client.get(f"/api/v1/roles/{ROLE}/stickers/{slug}/file").content
    manifest = json.loads((_sticker_dir(client, other) / "manifest.json").read_text(encoding="utf-8"))
    assert [asset["slug"] for asset in manifest["assets"]] == [library["animated"]]
    assert manifest["assets"][0]["persona_tags"] == [other]


def _sticker_dir(client, role):
    from app.role_registry import runtime_data_dir
    from app.desktop import runtime_for

    class Request:
        app = client.app
    return runtime_data_dir(runtime_for(Request)) / "stickers" / role


def test_multipart_upload_with_stickers(client, library):
    raw = export(client).content
    response = client.post("/api/v1/roles/import", params={"on_conflict": "new_role"},
                           files={"file": ("role.sor", raw, "application/zip")}, data={"restore_retained_data": "false"})
    assert response.status_code == 201, response.text
    assert response.json()["data"]["stickers"]["imported"] == 2


def test_local_labels_win_on_merge(client, library):
    raw = export(client).content
    other = import_package(client, raw).json()["data"]["role_id"]
    label(client, library["animated"], role=other, name="本机改过")
    path = _sticker_dir(client, other).parent.parent / "k71-merge.sor"
    path.write_bytes(raw)
    _, validated, _ = package_stickers.split_package(path, 10 * 1024 * 1024, 32, 20 * 1024 * 1024)
    from app.desktop import runtime_for

    class Request:
        app = client.app
    counts = package_stickers.write_into_role(client.app, runtime_for(Request), other, path, validated)
    assert counts["imported"] == 0 and counts["duplicate"] == 2
    names = {item["slug"]: item["name"] for item in listing(client, other)["items"]}
    assert names[library["animated"]] == "本机改过"


@pytest.mark.parametrize("tamper", ["byte", "slug", "exe", "subdir", "unreferenced", "missing", "traversal", "library"])
def test_tampered_package_is_rejected_and_nothing_is_written(client, library, tamper):
    raw = export(client).content
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        packed = json.loads(archive.read("stickers/library.json"))
    first = packed["stickers"][0]
    name = f"stickers/{first['file']}"
    if tamper == "byte":
        raw = rewrite(raw, change={name: lambda content: content[:-1] + bytes([content[-1] ^ 1])})
    elif tamper == "slug":
        packed["stickers"][0]["slug"] = "s-000000000000"
        raw = rewrite(raw, change={"stickers/library.json": lambda _: json.dumps(packed).encode()})
    elif tamper == "exe":
        raw = rewrite(raw, add={"stickers/run.exe": b"MZ"})
    elif tamper == "subdir":
        raw = rewrite(raw, add={"stickers/more/s-000000000000.png": png()})
    elif tamper == "unreferenced":
        extra = png("blue")
        raw = rewrite(raw, add={f"stickers/s-{hashlib.md5(extra).hexdigest()[:12]}.png": extra})
    elif tamper == "missing":
        raw = rewrite(raw, drop={name})
    elif tamper == "traversal":
        raw = rewrite(raw, add={"stickers/../evil.png": png()})
    else:
        raw = rewrite(raw, change={"stickers/library.json": lambda _: b"{not json"})
    before = role_ids(client)
    response = import_package(client, raw)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "ROLE_PACKAGE_INVALID"
    assert role_ids(client) == before


def test_broken_image_is_skipped_not_the_package(client, library):
    raw = export(client).content
    broken = b"\x89PNG\r\n\x1a\n" + b"broken" * 10
    digest = hashlib.md5(broken).hexdigest()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        packed = json.loads(archive.read("stickers/library.json"))
    packed["stickers"].append({"slug": f"s-{digest[:12]}", "file": f"s-{digest[:12]}.png", "md5": digest, "name": "坏"})
    raw = rewrite(raw, change={"stickers/library.json": lambda _: json.dumps(packed).encode()},
                  add={f"stickers/s-{digest[:12]}.png": broken})
    response = import_package(client, raw)
    assert response.status_code == 201, response.text
    body = response.json()["data"]
    assert body["stickers"] == {"imported": 2, "duplicate": 0, "skipped": 1}
    warning = next(item for item in body["details"]["warnings"] if item["code"] == "STICKER_SKIPPED")
    assert warning["reasons"] == {"STICKER_DECODE_FAILED": 1}


def test_labels_are_cleaned_on_import(client, library):
    raw = export(client).content
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        packed = json.loads(archive.read("stickers/library.json"))
    for entry in packed["stickers"]:
        entry.update(name="名" * 40, emotions=["happy", "made_up"], scenes=["nowhere"], source="elsewhere",
                     allow_image_send=True)
    raw = rewrite(raw, change={"stickers/library.json": lambda _: json.dumps(packed).encode()})
    other = import_package(client, raw).json()["data"]["role_id"]
    for item in listing(client, other)["items"]:
        assert len(item["name"]) == 20 and item["emotions"] == ["happy"] and item["scenes"] == []
        assert item["source"] == "import"
        assert item["allow_image_send"] is (None if item["animated"] else True)


def test_limits(client, library, monkeypatch):
    raw = export(client).content
    monkeypatch.setattr(package_stickers, "MAX_STICKERS", 1)
    assert import_package(client, raw).status_code == 413
    exported = client.get(f"/api/v1/roles/{ROLE}/export", params={"include_stickers": "true"})
    assert exported.status_code == 413
    assert exported.json()["error"]["code"] == "ROLE_PACKAGE_STICKERS_TOO_LARGE"
    monkeypatch.setattr(package_stickers, "MAX_STICKERS", 500)
    monkeypatch.setattr(package_stickers, "MAX_PACKAGE_BYTES", len(raw) - 1)
    assert import_package(client, raw).status_code == 413


def test_package_without_stickers_keeps_the_old_size_limit(client):
    assert import_package(client, os.urandom(11 * 1024 * 1024)).status_code == 413


def test_zip_bomb_ratio_is_refused(client, library):
    raw = export(client).content
    zeros = b"\0" * (2 * 1024 * 1024)
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as source, zipfile.ZipFile(buffer, "w") as target:
        for item in source.infolist():
            target.writestr(item, source.read(item))
        target.writestr("stickers/s-aaaaaaaaaaaa.png", zeros, compress_type=zipfile.ZIP_DEFLATED)
    assert import_package(client, buffer.getvalue()).status_code == 413


def test_export_refuses_while_a_sticker_job_runs(client, library, monkeypatch):
    monkeypatch.setattr(stickers, "_running_job", lambda app, role_id: {"status": "running"})
    response = client.get(f"/api/v1/roles/{ROLE}/export", params={"include_stickers": "true"})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "STICKER_JOB_BUSY"


def test_damaged_local_file_is_skipped_on_export(client, library):
    directory = _sticker_dir(client, ROLE)
    target = next(directory.glob(f"{library['still']}.*"))
    target.write_bytes(png("green"))
    response = export(client)
    assert response.headers["X-Stella-Stickers-Skipped"] == "1"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        packed = json.loads(archive.read("stickers/library.json"))
    assert [entry["slug"] for entry in packed["stickers"]] == [library["animated"]]


def test_not_enough_disk_space(client, library, monkeypatch):
    raw = export(client).content
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(package_stickers.shutil, "disk_usage", lambda path: usage(1, 1, 1024))
    before = role_ids(client)
    response = import_package(client, raw)
    assert response.status_code == 507
    assert response.json()["error"]["code"] == "STORAGE_INSUFFICIENT"
    assert role_ids(client) == before


def test_sticker_write_failure_keeps_the_role(client, library, monkeypatch):
    raw = export(client).content

    def fail(*args, **kwargs):
        raise OSError("disk went away")
    monkeypatch.setattr(package_stickers.stickers, "save_library", fail)
    response = import_package(client, raw)
    assert response.status_code == 201, response.text
    body = response.json()["data"]
    assert body["stickers"] is None
    assert any(item["code"] == "STICKERS_NOT_IMPORTED" for item in body["details"]["warnings"])
    directory = _sticker_dir(client, body["role_id"])
    monkeypatch.undo()
    # Files moved in before the failure are removed again; no library was written.
    assert not list(directory.glob("s-*")) and not (directory / "library.json").exists()
    assert not list(directory.glob(".import-*"))


def test_temporary_files_are_removed(client, library):
    raw = export(client).content
    assert import_package(client, raw).status_code == 201
    temp = _sticker_dir(client, ROLE).parent.parent / "tmp" / "role-packages"
    deadline = time.time() + 2
    while list(temp.glob("*.sor")) and time.time() < deadline:
        time.sleep(0.02)
    assert not list(temp.glob("*.sor"))
