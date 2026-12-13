"""N11 sticker library (v1.1.3): per-role storage, import jobs, tagging and the Core manifest.

Each role owns ``<data_dir>/stickers/<role_id>/``: ``library.json`` (every sticker, our
index), ``manifest.json`` (Core ``StickerCatalog`` format, sendable stickers only) and the
files themselves. Stickers are never shared between roles (§2.2 item 9).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.role_registry import SHANGHAI, _is_link, _lstat_or_none, _status_is_link, checked_role_id, role_error, runtime_data_dir

logger = logging.getLogger("stella_desktop_api.stickers")

EMOTIONS = ("happy", "shy", "sad", "angry", "surprised", "wronged", "coquettish", "sleepy",
            "smug", "speechless", "love", "comfort")
# 11 scenes (§2.2 item 7). The 11th, 「撒娇」, is acting_cute: the emotion list also has
# 「撒娇」 (coquettish); same Chinese word, different list and enum (N11 §12 item 4).
SCENES = ("greeting", "good_morning", "good_night", "thanks", "apology", "encourage", "celebrate",
          "meal", "waiting_reply", "praised", "acting_cute")
MAX_FILES = 50
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_DECODE_PIXELS = 50_000_000
BRIDGE_MAX_PIXELS = 16_000_000
MAX_LABELS = 3
MAX_TAGS = 8
TAG_TIMEOUT_SECONDS = 30.0
FRAME_EDGE = 512
JOB_RETENTION_SECONDS = 3600
# Mirrors Core DEFAULT_BLOCKED_STICKER_TAGS; only used to explain why a sticker is not sent.
try:
    from stella.media.stickers import DEFAULT_BLOCKED_STICKER_TAGS as BLOCKED_TAGS
except ImportError:  # pragma: no cover - Core is always importable in the sidecar
    BLOCKED_TAGS = frozenset()

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ROLE_LOCKS: dict[str, threading.Lock] = {}
_ROLE_LOCKS_GUARD = threading.Lock()


class StickerRejected(Exception):
    def __init__(self, reason_code: str):
        super().__init__(reason_code)
        self.reason_code = reason_code


def _now() -> str:
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _role_lock(role_id: str) -> threading.Lock:
    with _ROLE_LOCKS_GUARD:
        return _ROLE_LOCKS.setdefault(role_id, threading.Lock())


# ---- paths -------------------------------------------------------------------------

def _checked_directory(root: Path, role_id: str, *, create: bool) -> Path:
    """``<root>/stickers/<role_id>``: no links or junctions, always inside ``root``."""
    checked_role_id(role_id)
    root = Path(root).expanduser().resolve()
    base = root / "stickers"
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


def role_directory(runtime, role_id: str, *, create: bool = False) -> Path:
    return _checked_directory(runtime_data_dir(runtime), role_id, create=create)


def ensure_manifest(data_dir, role_id: str) -> Path:
    """For the sidecar: the role's Core manifest, created empty when missing."""
    directory = _checked_directory(Path(data_dir), role_id, create=True)
    manifest = directory / "manifest.json"
    if not manifest.exists():
        _atomic_json(manifest, {"assets": []})
    return manifest


def _atomic_json(path: Path, value) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# ---- library -----------------------------------------------------------------------

def _empty_library(role_id: str) -> dict:
    return {"schema_version": 1, "role_id": role_id, "import_preferences": {"auto_tag": True}, "stickers": []}


def load_library(directory: Path, role_id: str) -> dict:
    path = directory / "library.json"
    if not path.exists():
        return _empty_library(role_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("role_id") != role_id or not isinstance(value.get("stickers"), list):
            raise ValueError
    except (ValueError, OSError, UnicodeError):
        raise role_error(503, "STICKER_LIBRARY_UNREADABLE") from None
    value.setdefault("import_preferences", {"auto_tag": True})
    return value


def send_mode(item: dict) -> str:
    if item.get("collect_reason"):
        return "collect_only"
    if not item.get("emotions") and not item.get("scenes"):
        return "untagged"
    if item.get("animated"):
        return "sticker"
    return "image" if item.get("allow_image_send", True) else "image_disabled"


def send_stats(runtime, role_id: str) -> dict[str, tuple[int, str]]:
    """{slug: (count, last_sent_at)} from Core's sticker_sent audit, this role only."""
    try:
        with runtime.store.transaction() as tx:
            rows = tx.execute(
                "SELECT subject_id, COUNT(*), MAX(occurred_at) FROM audit_log "
                "WHERE action='sticker_sent' AND json_extract(detail_json, '$.role_id')=? GROUP BY subject_id",
                (role_id,)).fetchall()
    except Exception as exc:  # statistics are a convenience; the library still lists
        logger.warning("sticker_stats_unavailable", extra={"error_type": type(exc).__name__, "role_id": role_id})
        return {}
    result = {}
    for slug, count, last in rows:
        try:
            parsed = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
            last = parsed.astimezone(SHANGHAI).isoformat(timespec="seconds") if parsed.tzinfo else None
        except ValueError:
            last = None
        result[str(slug)] = (int(count), last)
    return result


def public(item: dict, stats: dict | None = None) -> dict:
    view = {key: item.get(key) for key in (
        "slug", "name", "description", "emotions", "scenes", "tags", "format", "animated", "frames",
        "width", "height", "bytes", "collect_reason", "enabled", "source", "imported_at", "trigger")}
    view["allow_image_send"] = None if item.get("animated") else bool(item.get("allow_image_send", True))
    view["send_mode"] = send_mode(item)
    view["blocked_by_policy"] = any(tag.casefold() in BLOCKED_TAGS for tag in item.get("tags") or [])
    count, last = (stats or {}).get(item["slug"], (0, None))
    view["last_sent_at"], view["sent_count"] = last, count
    return view


def _manifest(library: dict, role_id: str) -> dict:
    assets = []
    for item in library["stickers"]:
        mode = send_mode(item)
        if not item.get("enabled", True) or mode not in {"sticker", "image"}:
            continue
        assets.append({
            "slug": item["slug"], "path": item["file"], "mime_type": item["mime_type"],
            "name": item["name"], "description": item.get("description", ""),
            "tags": item.get("tags", []), "emotions": item.get("emotions", []), "scenes": item.get("scenes", []),
            # Not shared: only this role (§2.2 item 9); Core StickerPolicy filters by persona.
            "persona_tags": [role_id], "md5": item["md5"], "approved": True, "enabled": True,
            "metadata": {"delivery_mode": "paste_gif" if mode == "sticker" else "image",
                         "animated": bool(item.get("animated")), "source": item.get("source", "import")},
        })
    return {"assets": assets}


def save_library(directory: Path, library: dict, role_id: str) -> None:
    _atomic_json(directory / "library.json", library)
    _atomic_json(directory / "manifest.json", _manifest(library, role_id))


# ---- inspection --------------------------------------------------------------------

def _format_of(data: bytes) -> str | None:
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


MIME = {"gif": "image/gif", "png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}
EXTENSION = {"gif": "gif", "png": "png", "jpeg": "jpg", "webp": "webp"}


def inspect_image(data: bytes) -> dict:
    """Format from the file header (never the extension), size, frames and send limits."""
    if not data:
        raise StickerRejected("STICKER_EMPTY")
    if len(data) > MAX_FILE_BYTES:
        raise StickerRejected("STICKER_TOO_LARGE")
    kind = _format_of(data)
    if kind is None:
        raise StickerRejected("STICKER_FORMAT_UNSUPPORTED")
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width * height > MAX_DECODE_PIXELS:
                raise StickerRejected("STICKER_PIXELS_TOO_MANY")
            frames = int(getattr(image, "n_frames", 1) or 1)
            image.load()
    except StickerRejected:
        raise
    except Exception:
        raise StickerRejected("STICKER_DECODE_FAILED") from None
    animated = frames >= 2
    collect_reason = None
    if animated and kind == "webp":
        collect_reason = "animated_webp"
    elif animated and kind == "png":
        collect_reason = "animated_png"
    elif animated and width * height > BRIDGE_MAX_PIXELS:
        collect_reason = "animated_pixels_exceed_bridge_limit"
    return {"format": kind, "animated": animated, "frames": frames, "width": width, "height": height,
            "bytes": len(data), "collect_reason": collect_reason}


def frame_pngs(data: bytes) -> list[str]:
    """First and middle frame (one for still images), long edge <= 512, base64 PNG."""
    from PIL import Image
    result = []
    with Image.open(io.BytesIO(data)) as image:
        frames = int(getattr(image, "n_frames", 1) or 1)
        for index in dict.fromkeys((0, frames // 2)):
            image.seek(index)
            frame = image.convert("RGBA")
            frame.thumbnail((FRAME_EDGE, FRAME_EDGE))
            output = io.BytesIO()
            frame.save(output, format="PNG")
            result.append(base64.b64encode(output.getvalue()).decode("ascii"))
    return result


# ---- labels ------------------------------------------------------------------------

def _clean_text(value, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = _CONTROL.sub("", value).strip()
    return value[:limit] if value else None


def clean_labels(value: dict) -> dict:
    """Model output -> vocabulary: unknown emotions/scenes dropped, long text cut."""
    if not isinstance(value, dict):
        raise ValueError("labels must be an object")
    pick = lambda key, allowed: [item for item in dict.fromkeys(value.get(key) or []) if item in allowed][:MAX_LABELS]  # noqa: E731
    tags = []
    for tag in value.get("tags") or []:
        cleaned = _clean_text(tag, 12)
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
    return {"name": _clean_text(value.get("name"), 20), "description": _clean_text(value.get("description"), 80) or "",
            "emotions": pick("emotions", EMOTIONS), "scenes": pick("scenes", SCENES), "tags": tags[:MAX_TAGS]}


def name_from_filename(filename: str | None) -> str:
    stem = Path(filename or "").stem
    return _clean_text(stem, 20) or "表情"


# ---- provider image capability -----------------------------------------------------

def _active_provider(app):
    desktop = getattr(app.state, "desktop", None)
    if desktop is None:
        return None, None
    settings = desktop.settings()
    active = settings.get("active_provider_id")
    provider = next((item for item in settings.get("providers", []) if item.get("id") == active), None)
    if provider is None or provider.get("enabled") is False:
        return None, None
    return provider, desktop.provider_test_fingerprint(provider)


def record_image_input(app, supported: bool) -> None:
    """Remember whether the active provider configuration accepts image input."""
    try:
        _provider, fingerprint = _active_provider(app)
    except Exception as exc:
        logger.debug("sticker_capability_record_failed", extra={"error_type": type(exc).__name__})
        return
    if fingerprint:
        state = getattr(app.state, "provider_image_input", None)
        if state is None:
            state = app.state.provider_image_input = {}
        state[fingerprint] = "supported" if supported else "unsupported"


def tagging_capability(app) -> dict:
    provider, fingerprint = _active_provider(app)
    if provider is None:
        return {"provider_id": None, "provider_name": None, "image_input": "unsupported"}
    known = (getattr(app.state, "provider_image_input", None) or {}).get(fingerprint, "unknown")
    return {"provider_id": provider.get("id"), "provider_name": provider.get("name"), "image_input": known}


# K46: WeChat client versions on which Stella itself sent a still image and an animated sticker
# to the authorised test contact (the vendored bridge keeps its own, older list untouched).
# K46 (2026-12-10, direct bridge GUI): neither arrived on 4.2.0.53 (input box not found).
# K46b (2026-12-10, Stella's own send chain, UIA input box): both read back and the user
# confirmed both arrived, so 4.2.0.53 is verified for images and animated stickers.
STICKER_LIVE_VERIFIED_CLIENTS: frozenset[str] = frozenset({"4.2.0.53"})


def send_capability(app) -> dict:
    manager = getattr(app.state, "channel_manager", None)
    service = getattr(app.state, "stella_service", None)
    if manager is None or not manager.running():
        return {"channel": None, "client_version": None, "sticker_live_verified": False,
                "image_send_verified": False, "status": "no_channel"}
    capability = None
    try:
        capability = service.channel.capability_status().get("send_animated_emoji")
    except Exception as exc:
        logger.debug("sticker_capability_read_failed", extra={"error_type": type(exc).__name__})
    details = getattr(capability, "details", {}) or {}
    version = details.get("client_version")
    stella_verified = isinstance(version, str) and version in STICKER_LIVE_VERIFIED_CLIENTS
    verified = details.get("animated_emoji_live_acceptance") in {"single_multiframe_gif_verified",
                                                                  "single_asset_native_slot_verified"} or stella_verified
    return {"channel": "wechatauto", "client_version": version if isinstance(version, str) and version != "unknown" else None,
            "sticker_live_verified": verified, "image_send_verified": stella_verified,
            "status": "verified" if verified else "unverified"}


TAG_PROMPT = (
    "你在给一张表情包打标签。只根据图片里看得见的内容，不识别图里是谁，不推断敏感属性。"
    "只返回 JSON 对象，不要代码块，不要说明："
    '{"name": "≤20 字的名称", "description": "≤80 字，伴侣挑表情时会读", '
    '"emotions": [最多 3 个，只能从 ' + "/".join(EMOTIONS) + ' 里选], '
    '"scenes": [最多 3 个，只能从 ' + "/".join(SCENES) + ' 里选], '
    '"tags": ["最多 8 个，每个 ≤12 字"]}'
)


async def tag_image(app, data: bytes) -> dict:
    """One structured vision call through the K6 compat layer. Raises HTTPException."""
    from app import role_ai
    snapshot = await run_in_threadpool(role_ai._provider_snapshot, app.state.desktop)
    frames = await run_in_threadpool(frame_pngs, data)
    content = [{"type": "text", "text": "给这张表情打标签。"}] + [
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{frame}"}} for frame in frames]
    messages = [{"role": "system", "content": TAG_PROMPT}, {"role": "user", "content": content}]
    try:
        value = await role_ai.structured_reply(snapshot, messages, getattr(app.state, "role_ai_transport", None),
                                               getattr(app.state, "sticker_tag_timeout_seconds", TAG_TIMEOUT_SECONDS))
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if detail.get("upstream_status") in {400, 413, 415, 422}:
            await run_in_threadpool(record_image_input, app, False)
            raise role_error(409, "STICKER_TAGGING_UNAVAILABLE") from None
        raise
    await run_in_threadpool(record_image_input, app, True)
    try:
        return clean_labels(value)
    except ValueError:
        raise role_error(502, "AI_OUTPUT_INVALID", reason="json_parse") from None


def tagging_result(exc: BaseException) -> str:
    detail = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {}
    code = detail.get("code")
    if code == "STICKER_TAGGING_UNAVAILABLE":
        return "image_unsupported"
    if code == "NO_ACTIVE_PROVIDER":
        return "no_provider"
    if code == "UPSTREAM_TIMEOUT":
        return "timeout"
    return "failed"


# ---- hot reload --------------------------------------------------------------------

async def reload_if_active(app, role_id: str) -> None:
    """The running companion picks up library changes without a restart (N11 §6)."""
    service = getattr(app.state, "stella_service", None)
    config = getattr(getattr(service, "runtime", None), "config", None)
    reload = getattr(service, "reload_sticker_catalog", None)
    if config is None or getattr(config, "role_id", None) != role_id or not callable(reload):
        return
    if getattr(config, "sticker_manifest", None) is None:
        return
    try:
        await run_in_threadpool(reload)
    except Exception as exc:  # the library is saved; the next restart loads it
        logger.warning("sticker_reload_failed", extra={"error_type": type(exc).__name__, "role_id": role_id})


# ---- import jobs -------------------------------------------------------------------

def _jobs(app) -> dict:
    jobs = getattr(app.state, "sticker_jobs", None)
    if jobs is None:
        jobs = app.state.sticker_jobs = {}
    now = time.time()
    for job_id in [key for key, job in jobs.items() if job.get("finished_at") and now - job["finished_at"] > JOB_RETENTION_SECONDS]:
        jobs.pop(job_id, None)
    return jobs


def job_view(job: dict) -> dict:
    return {"job_id": job["job_id"], "status": job["status"], "total": len(job["items"]),
            "done": sum(item["status"] not in {"queued", "processing"} for item in job["items"]),
            "items": [{key: value for key, value in item.items() if not key.startswith("_") and value is not None}
                      for item in job["items"]]}


def start_job(app, runtime, role_id: str, staged: list[tuple[str | None, Path | None]], staging: Path,
              auto_tag: bool) -> dict:
    """``staged`` holds (display filename, staged file); None means the upload exceeded 32 MB."""
    jobs = _jobs(app)
    running = _running_job(app, role_id)
    if running is not None:
        shutil.rmtree(staging, ignore_errors=True)
        # K46: an import beside an import keeps its old code; beside a batch job it is busy.
        raise role_error(409, "STICKER_IMPORT_IN_PROGRESS" if running.get("kind", "import") == "import"
                         else "STICKER_JOB_BUSY")
    job_id = secrets.token_hex(16)
    job = {"job_id": job_id, "role_id": role_id, "kind": "import", "status": "running", "cancel": False,
           "finished_at": None, "items": [{"index": index, "filename": filename, "status": "queued", "_path": path}
                     for index, (filename, path) in enumerate(staged)]}
    jobs[job_id] = job
    job["_task"] = asyncio.create_task(_run_job(app, runtime, role_id, job, staging, auto_tag),
                                       name=f"stella-sticker-import-{job_id}")
    return job


def get_job(app, role_id: str, job_id: str) -> dict:
    job = _jobs(app).get(job_id)
    if job is None or job["role_id"] != role_id or job.get("kind", "import") != "import":
        raise role_error(404, "STICKER_IMPORT_NOT_FOUND")
    return job


def _running_job(app, role_id: str) -> dict | None:
    """K46: the role's running import or batch job; one at a time per role."""
    return next((job for job in _jobs(app).values() if job["role_id"] == role_id and job["status"] == "running"), None)


def _store_one(runtime, role_id: str, info: dict, data: bytes, filename: str | None, labels: dict | None,
               tagging: str, *, source: str = "import", trigger: str | None = None) -> tuple[str, str]:
    """Blocking: dedupe and write one sticker. Returns (status, slug)."""
    directory = role_directory(runtime, role_id, create=True)
    digest = hashlib.md5(data).hexdigest()
    with _role_lock(role_id):
        library = load_library(directory, role_id)
        existing = next((item for item in library["stickers"] if item["md5"] == digest), None)
        if existing is not None:
            return "duplicate", existing["slug"]
        slug = f"s-{digest[:12]}"
        file_name = f"{slug}.{EXTENSION[info['format']]}"
        target = directory / file_name
        descriptor, temporary = tempfile.mkstemp(prefix=".sticker-", dir=directory)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        labels = labels or {}
        item = {"slug": slug, "file": file_name, "md5": digest, "mime_type": MIME[info["format"]],
                **{key: info[key] for key in ("format", "animated", "frames", "width", "height", "bytes", "collect_reason")},
                "name": labels.get("name") or name_from_filename(filename),
                "description": labels.get("description", ""), "emotions": labels.get("emotions", []),
                "scenes": labels.get("scenes", []), "tags": labels.get("tags", []),
                "enabled": True, "allow_image_send": True, "source": source, "imported_at": _now(),
                "tagging": tagging}
        if trigger is not None:
            item["trigger"] = trigger  # N12 §5 Q11: manual | companion
        library["stickers"].append(item)
        save_library(directory, library, role_id)
        return ("collect_only" if info["collect_reason"] else "imported"), slug


async def _run_job(app, runtime, role_id: str, job: dict, staging: Path, auto_tag: bool) -> None:
    counts: dict[str, int] = {}
    capability_unsupported = False
    final_status = "failed"
    try:
        for item in job["items"]:
            if job["cancel"]:
                item["status"] = "cancelled"
                continue
            item["status"] = "processing"
            path = item.pop("_path")
            try:
                if path is None:
                    raise StickerRejected("STICKER_TOO_LARGE")
                data = await run_in_threadpool(path.read_bytes)
                info = await run_in_threadpool(inspect_image, data)
            except StickerRejected as rejected:
                item.update(status="rejected", reason_code=rejected.reason_code)
                counts["rejected"] = counts.get("rejected", 0) + 1
                continue
            labels, tagging = None, "skipped"
            if auto_tag and not capability_unsupported:
                try:
                    labels = await tag_image(app, data)
                    tagging = "done"
                except HTTPException as exc:
                    tagging = tagging_result(exc)
                    capability_unsupported = tagging in {"image_unsupported", "no_provider"}
                    detail = exc.detail if isinstance(exc.detail, dict) else {}
                    logger.warning("sticker_tagging_failed", extra={
                        "error_code": detail.get("code"), "reason": detail.get("reason"), "role_id": role_id})
            elif auto_tag:
                tagging = "image_unsupported"
            status, slug = await run_in_threadpool(_store_one, runtime, role_id, info, data, item.get("filename"),
                                                   labels, tagging)
            item.update(status=status, slug=slug)
            if status != "duplicate":
                item["tagging"] = tagging
                stored = {**info, "emotions": (labels or {}).get("emotions", []), "scenes": (labels or {}).get("scenes", [])}
                item["send_mode"] = send_mode(stored)
                if info["collect_reason"]:
                    item["collect_reason"] = info["collect_reason"]
            counts[status] = counts.get(status, 0) + 1
            if status != "duplicate" and item.get("send_mode") == "untagged":
                counts["untagged"] = counts.get("untagged", 0) + 1
        final_status = "cancelled" if job["cancel"] else "done"
    except Exception as exc:
        for item in job["items"]:
            if item["status"] in {"queued", "processing"}:
                item.update(status="rejected", reason_code="STICKER_IMPORT_FAILED")
        logger.warning("sticker_import_failed", extra={"error_type": type(exc).__name__, "role_id": role_id})
    finally:
        await run_in_threadpool(shutil.rmtree, staging, True)
        await reload_if_active(app, role_id)
        # Reported last: "done" means files, manifest and the running companion are all updated.
        job["finished_at"] = time.time()
        job["status"] = final_status
        logger.info("sticker_import_finished", extra={
            "role_id": role_id, "count": len(job["items"]),
            "imported_count": counts.get("imported", 0), "duplicate_count": counts.get("duplicate", 0),
            "rejected_count": counts.get("rejected", 0), "collect_only_count": counts.get("collect_only", 0),
            "untagged_count": counts.get("untagged", 0)})


# ---- K46 batch operations --------------------------------------------------------------

BATCH_MAX = 200
# Tries per sticker when the model answers 429 (the shared K41 cooldown is waited out between).
RETAG_RATE_LIMIT_TRIES = 3
RETAG_COOLDOWN_MAX_WAIT_SECONDS = 300.0


def _shared_cooldown():
    """K41's process-wide model cooldown, shared with Core's background requests."""
    from stella.rate_limit import SHARED_COOLDOWN
    return SHARED_COOLDOWN


def ensure_idle(app, role_id: str) -> None:
    if _running_job(app, role_id) is not None:
        raise role_error(409, "STICKER_JOB_BUSY")


def batch_delete(app, runtime, role_id: str, slugs: list[str]) -> dict:
    """Blocking: remove these stickers like the single DELETE does, with one library write."""
    ensure_idle(app, role_id)
    wanted = list(dict.fromkeys(slugs))
    directory = role_directory(runtime, role_id)
    removed: list[dict] = []
    with _role_lock(role_id):
        library = load_library(directory, role_id) if directory.exists() else _empty_library(role_id)
        by_slug = {item["slug"]: item for item in library["stickers"]}
        removed = [by_slug[slug] for slug in wanted if slug in by_slug]
        if removed:
            gone = {item["slug"] for item in removed}
            library["stickers"] = [item for item in library["stickers"] if item["slug"] not in gone]
            save_library(directory, library, role_id)
            for item in removed:
                target = directory / item["file"]
                if target.exists() and not _is_link(target):
                    target.unlink()
    for item in removed:
        if item.get("source") == "ai_drawn" and item.get("emotions") and item.get("scenes"):
            # N12 §5: the companion no longer draws this intent until the user lifts it.
            from app import companion_drawing
            companion_drawing.block(app.state.desktop, role_id, item["emotions"][0], item["scenes"][0])
    deleted = [item["slug"] for item in removed]
    logger.info("sticker_batch_deleted", extra={"role_id": role_id, "count": len(deleted)})
    return {"deleted": deleted, "missing": [slug for slug in wanted if slug not in set(deleted)]}


def untagged_slugs(runtime, role_id: str) -> list[str]:
    directory = role_directory(runtime, role_id)
    if not directory.exists():
        return []
    return [item["slug"] for item in load_library(directory, role_id)["stickers"] if send_mode(item) == "untagged"]


def retag_view(job: dict) -> dict:
    items = [{"slug": item["slug"], "tagging": item["tagging"]} for item in job["items"]]
    finished = [item for item in items if item["tagging"] not in {"queued", "processing"}]
    return {"job_id": job["job_id"], "status": job["status"], "total": len(items), "done": len(finished),
            "failed": sum(item["tagging"] != "done" for item in finished), "items": items}


def start_retag(app, runtime, role_id: str, slugs: list[str]) -> dict:
    ensure_idle(app, role_id)
    jobs = _jobs(app)
    job_id = secrets.token_hex(16)
    job = {"job_id": job_id, "role_id": role_id, "kind": "retag", "status": "running", "cancel": False,
           "finished_at": None, "items": [{"slug": slug, "tagging": "queued"} for slug in dict.fromkeys(slugs)]}
    jobs[job_id] = job
    job["_task"] = asyncio.create_task(_run_retag(app, runtime, role_id, job), name=f"stella-sticker-retag-{job_id}")
    return job


def get_retag(app, role_id: str, job_id: str) -> dict:
    job = _jobs(app).get(job_id)
    if job is None or job["role_id"] != role_id or job.get("kind") != "retag":
        raise role_error(404, "STICKER_JOB_NOT_FOUND")
    return job


def _save_labels(runtime, role_id: str, slug: str, labels: dict) -> bool:
    """Q25: the result is saved at once. The suggested name replaces the old one unless
    the user renamed the sticker by hand (``name_edited``)."""
    directory = role_directory(runtime, role_id)
    with _role_lock(role_id):
        library = load_library(directory, role_id)
        item = next((row for row in library["stickers"] if row["slug"] == slug), None)
        if item is None:
            return False
        if not item.get("name_edited") and labels.get("name"):
            item["name"] = labels["name"]
        for key in ("description", "emotions", "scenes", "tags"):
            if key in labels:
                item[key] = labels[key]
        item["tagging"] = "done"
        save_library(directory, library, role_id)
        return True


def _mark_tagging(runtime, role_id: str, slug: str, tagging: str) -> None:
    directory = role_directory(runtime, role_id)
    with _role_lock(role_id):
        library = load_library(directory, role_id)
        item = next((row for row in library["stickers"] if row["slug"] == slug), None)
        if item is not None and item.get("tagging") != "done":  # a failed retry never undoes earlier labels
            item["tagging"] = tagging
            save_library(directory, library, role_id)


def _read_sticker(runtime, role_id: str, slug: str) -> bytes | None:
    directory = role_directory(runtime, role_id)
    if not directory.exists():
        return None
    item = next((row for row in load_library(directory, role_id)["stickers"] if row["slug"] == slug), None)
    if item is None:
        return None
    path = directory / item["file"]
    if not path.is_file() or _is_link(path):
        return None
    return path.read_bytes()


async def _wait_cooldown(job: dict) -> None:
    """Wait out the shared K41 cooldown in short steps, so a cancel is seen at once."""
    cooldown = _shared_cooldown()
    waited = 0.0
    while not job["cancel"] and waited < RETAG_COOLDOWN_MAX_WAIT_SECONDS:
        remaining = cooldown.remaining()
        if remaining <= 0:
            return
        step = min(remaining, 0.5)
        await asyncio.sleep(step)
        waited += step


def _upstream_status(exc: HTTPException) -> int | None:
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    value = detail.get("upstream_status")
    return value if type(value) is int else None


async def _run_retag(app, runtime, role_id: str, job: dict) -> None:
    final_status = "failed"
    unavailable: str | None = None
    try:
        for item in job["items"]:
            if job["cancel"]:
                item["tagging"] = "cancelled"
                continue
            if unavailable is not None:
                item["tagging"] = unavailable
                continue
            item["tagging"] = "processing"
            data = await run_in_threadpool(_read_sticker, runtime, role_id, item["slug"])
            if data is None:
                item["tagging"] = "missing"  # deleted while queued
                continue
            result = "failed"
            for _try in range(RETAG_RATE_LIMIT_TRIES):
                await _wait_cooldown(job)
                if job["cancel"]:
                    result = "cancelled"
                    break
                try:
                    labels = await tag_image(app, data)
                except HTTPException as exc:
                    if _upstream_status(exc) == 429:
                        _shared_cooldown().note_rate_limited(None)
                        result = "rate_limited"
                        continue
                    result = tagging_result(exc)
                    if result in {"image_unsupported", "no_provider"}:
                        unavailable = result
                    detail = exc.detail if isinstance(exc.detail, dict) else {}
                    logger.warning("sticker_tagging_failed", extra={
                        "error_code": detail.get("code"), "reason": detail.get("reason"), "role_id": role_id})
                    break
                _shared_cooldown().note_success()
                result = "done" if await run_in_threadpool(_save_labels, runtime, role_id, item["slug"], labels) \
                    else "missing"
                break
            if result not in {"done", "missing", "cancelled"}:
                await run_in_threadpool(_mark_tagging, runtime, role_id, item["slug"], result)
            item["tagging"] = result
        final_status = "cancelled" if job["cancel"] else "done"
    except Exception as exc:
        for item in job["items"]:
            if item["tagging"] in {"queued", "processing"}:
                item["tagging"] = "failed"
        logger.warning("sticker_batch_retag_failed", extra={"error_type": type(exc).__name__, "role_id": role_id})
    finally:
        await reload_if_active(app, role_id)
        view = retag_view(job)
        job["finished_at"] = time.time()
        job["status"] = final_status
        logger.info("sticker_batch_retag_finished", extra={
            "role_id": role_id, "total": view["total"], "done": sum(item["tagging"] == "done" for item in job["items"]),
            "failed": sum(item["tagging"] not in {"done", "cancelled"} for item in job["items"])})
