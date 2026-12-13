"""N12 §3 sticker style card: per role, 1–4 reference pictures plus style text.

Stored at ``<data_dir>/sticker_style/<role_id>/`` (``style.json`` and ``ref-N.png``),
outside the role package directory so bundled roles never write into Core. It travels
with the role: export adds ``sticker_style/…`` to the ``.sor`` and import writes it back.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.role_registry import (_is_link, _lstat_or_none, _status_is_link, checked_role_id, role_error,
                               runtime_data_dir)

MAX_REFERENCES = 4
MAX_REFERENCE_BYTES = 5 * 1024 * 1024
MAX_TEXT = 300
REFERENCE_EDGE = 1536
REFERENCE_FILE = re.compile(r"^ref-[1-4]\.png$")
ARCHIVE_FILES = frozenset({"sticker_style/style.json", *(f"sticker_style/ref-{n}.png" for n in range(1, 5))})
SOURCES = ("user", "ai_turnaround")
_SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}


def role_lock(role_id: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(role_id, threading.Lock())


def _now() -> str:
    return datetime.now(_SHANGHAI).isoformat(timespec="seconds")


def style_directory(runtime, role_id: str, *, create: bool = False) -> Path:
    """``<data_dir>/sticker_style/<role_id>``: no links or junctions, always inside data_dir."""
    checked_role_id(role_id)
    root = Path(runtime_data_dir(runtime)).expanduser().resolve()
    base = root / "sticker_style"
    directory = base / role_id
    for path in (base, directory):
        status = _lstat_or_none(path)
        if status is not None and (_status_is_link(status) or not path.resolve().is_relative_to(root)):
            raise role_error(422, "INVALID_INPUT")
    if create:
        directory.mkdir(parents=True, exist_ok=True)
        for path in (base, directory):
            if _is_link(path) or not path.resolve().is_relative_to(root):
                raise role_error(422, "INVALID_INPUT")
    return directory


def empty_style() -> dict:
    return {"schema_version": 1, "status": "empty", "style_description": "", "appearance_points": "",
            "references": [], "confirmed_at": None}


def _clean(value: dict, *, present: set[str] | None = None) -> dict:
    """Normalize a stored or imported style; drops references whose file is missing."""
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("style_invalid")
    references = []
    for item in value.get("references") or []:
        if not isinstance(item, dict) or not REFERENCE_FILE.fullmatch(str(item.get("file") or "")):
            raise ValueError("style_invalid")
        if item.get("source") not in SOURCES:
            raise ValueError("style_invalid")
        if any(existing["file"] == item["file"] for existing in references):
            raise ValueError("style_invalid")
        if present is None or item["file"] in present:
            references.append({"file": item["file"], "source": item["source"]})
    if len(references) > MAX_REFERENCES:
        raise ValueError("style_invalid")
    texts = {}
    for name in ("style_description", "appearance_points"):
        text = value.get(name) or ""
        if not isinstance(text, str) or len(text) > MAX_TEXT:
            raise ValueError("style_invalid")
        texts[name] = text
    confirmed = value.get("confirmed_at")
    confirmed = confirmed if isinstance(confirmed, str) and confirmed else None
    status = value.get("status")
    if not references:
        status = "empty"
    elif status != "ready" or confirmed is None:
        status = "draft"
    return {"schema_version": 1, "status": status, **texts, "references": references,
            "confirmed_at": confirmed if status == "ready" else None}


def load(directory: Path) -> dict:
    path = directory / "style.json"
    if not path.is_file() or _is_link(path):
        return empty_style()
    present = {item.name for item in directory.iterdir() if REFERENCE_FILE.fullmatch(item.name)
               and item.is_file() and not _is_link(item)}
    try:
        return _clean(json.loads(path.read_text(encoding="utf-8")), present=present)
    except (OSError, ValueError, UnicodeError):
        raise role_error(503, "SERVICE_UNAVAILABLE") from None


def save(directory: Path, value: dict) -> dict:
    value = _clean(value)
    path = directory / "style.json"
    temporary = path.with_suffix(".json.part")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)
    return value


def reference_png(data: bytes) -> bytes:
    """Signature-checked like role assets, then always stored as PNG (long edge ≤ 1536)."""
    from app.api.v1.routes.roles import IMAGE_TYPES, _verify_image
    from app.image_provider import image_format
    kind = image_format(data)
    mime = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}.get(kind or "")
    if mime not in IMAGE_TYPES:
        raise role_error(415, "UNSUPPORTED_MEDIA_TYPE")
    try:
        _verify_image(data, mime)
    except Exception:
        raise role_error(422, "INVALID_INPUT", field="file") from None
    from app.sticker_drawing import to_png
    return to_png(data, edge=REFERENCE_EDGE)


def add_reference(directory: Path, png: bytes, source: str) -> dict:
    value = load(directory)
    if len(value["references"]) >= MAX_REFERENCES:
        raise role_error(422, "INVALID_INPUT", field="references")
    used = {item["file"] for item in value["references"]}
    name = next(f"ref-{n}.png" for n in range(1, 5) if f"ref-{n}.png" not in used)
    target = directory / name
    temporary = target.with_suffix(".png.part")
    temporary.write_bytes(png)
    os.replace(temporary, target)
    value["references"].append({"file": name, "source": source})
    # Any change to the pictures needs a new confirmation.
    value.update(status="draft", confirmed_at=None)
    return save(directory, value)


def remove_reference(directory: Path, name: str) -> dict:
    value = load(directory)
    if not REFERENCE_FILE.fullmatch(name) or all(item["file"] != name for item in value["references"]):
        raise role_error(404, "NOT_FOUND")
    value["references"] = [item for item in value["references"] if item["file"] != name]
    target = directory / name
    if target.is_file() and not _is_link(target):
        target.unlink()
    value.update(status="draft", confirmed_at=None)
    return save(directory, value)


def reference_bytes(directory: Path, name: str) -> bytes:
    value = load(directory)
    if not REFERENCE_FILE.fullmatch(name) or all(item["file"] != name for item in value["references"]):
        raise role_error(404, "NOT_FOUND")
    path = directory / name
    if not path.is_file() or _is_link(path):
        raise role_error(404, "NOT_FOUND")
    return path.read_bytes()


def references(directory: Path) -> list[bytes]:
    value = load(directory)
    return [(directory / item["file"]).read_bytes() for item in value["references"]]


def confirm(directory: Path, style_description: str, appearance_points: str, turnaround: bytes | None) -> dict:
    value = load(directory)
    if not value["references"]:
        raise role_error(422, "INVALID_INPUT", field="references")
    if turnaround is not None:
        value = add_reference(directory, turnaround, "ai_turnaround")
    value.update(style_description=style_description, appearance_points=appearance_points,
                 status="ready", confirmed_at=_now())
    return save(directory, value)


# ---- export / import ---------------------------------------------------------------

def export_files(runtime, role_id: str) -> dict[str, bytes]:
    directory = style_directory(runtime, role_id)
    if not directory.exists():
        return {}
    value = load(directory)
    if not value["references"]:
        return {}
    files = {"sticker_style/style.json": json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")}
    for item in value["references"]:
        files[f"sticker_style/{item['file']}"] = (directory / item["file"]).read_bytes()
    return files


def validate_archive(files: dict[str, bytes]) -> None:
    """``sticker_style/…`` from an imported archive: style.json schema and real PNG references."""
    if not files:
        return
    from app.api.v1.routes.roles import _verify_image
    try:
        value = json.loads(files["sticker_style/style.json"])
        names = {name.removeprefix("sticker_style/") for name in files if name != "sticker_style/style.json"}
        cleaned = _clean(value)
        if {item["file"] for item in cleaned["references"]} != names:
            raise ValueError("style_invalid")
    except (KeyError, ValueError, UnicodeError, RecursionError):
        raise role_error(422, "ROLE_PACKAGE_INVALID") from None
    for name, data in files.items():
        if name.endswith(".png"):
            if len(data) > MAX_REFERENCE_BYTES:
                raise role_error(422, "ROLE_PACKAGE_INVALID")
            try:
                _verify_image(data, "image/png")
            except Exception:
                raise role_error(422, "ROLE_PACKAGE_INVALID") from None


def import_files(runtime, role_id: str, files: dict[str, bytes]) -> None:
    """Replace this role's style card with the archive's (validated by ``validate_archive``)."""
    if not files:
        return
    directory = style_directory(runtime, role_id, create=True)
    with role_lock(role_id):
        for item in directory.iterdir():
            if REFERENCE_FILE.fullmatch(item.name) and item.is_file() and not _is_link(item):
                item.unlink()
        for name, data in files.items():
            if name != "sticker_style/style.json":
                (directory / name.removeprefix("sticker_style/")).write_bytes(data)
        save(directory, json.loads(files["sticker_style/style.json"]))


def public(value: dict) -> dict:
    return {key: value[key] for key in ("schema_version", "status", "style_description", "appearance_points",
                                        "references", "confirmed_at")}


__all__ = ["ARCHIVE_FILES", "MAX_REFERENCES", "add_reference", "confirm", "export_files", "import_files", "load",
           "public", "reference_bytes", "reference_png", "references", "remove_reference", "role_lock",
           "style_directory", "validate_archive"]
