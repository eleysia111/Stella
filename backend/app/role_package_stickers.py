"""D30 (K71): the sticker library travels inside a ``.sor`` role package.

The package gets an optional ``stickers/`` directory (``library.json`` plus the original
files). Stickers are counted apart from the role itself (D30 §3), the upload and the
export go through a temporary file instead of memory (§4.1, §2), every entry is checked
before anything is written (§4.2) and the write is staged so a failure leaves the
existing library untouched (§4.3).
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

from fastapi import HTTPException, Request

from app import stickers
from app.role_registry import issue, role_error, runtime_data_dir

logger = logging.getLogger("stella_desktop_api.role_package_stickers")

DIRECTORY = "stickers"
LIBRARY = f"{DIRECTORY}/library.json"
MAX_STICKERS = 500
MAX_STICKER_BYTES = 400 * 1024 * 1024
MAX_LIBRARY_BYTES = 2 * 1024 * 1024
MAX_PACKAGE_BYTES = 450 * 1024 * 1024
MAX_RATIO = 100
FREE_SPACE_MARGIN = 64 * 1024 * 1024
CHUNK = 1024 * 1024
TEMP_MAX_AGE_SECONDS = 3600
_IMAGE_NAME = re.compile(r"^stickers/(s-[0-9a-f]{12})\.(gif|png|jpg|webp)$")
_MD5 = re.compile(r"^[0-9a-f]{32}$")
# Carried with the package (D30 §1.1); format, size and send limits are recomputed from the bytes.
_CARRIED = ("name", "description", "emotions", "scenes", "tags", "enabled", "allow_image_send", "source",
            "name_edited", "trigger")


def _invalid(path: str, message: str) -> HTTPException:
    return role_error(422, "ROLE_PACKAGE_INVALID", issues=[issue("PACKAGE_STICKERS_INVALID", path, message)])


def _too_large() -> HTTPException:
    return HTTPException(413, "Role package exceeds archive limits")


# ---- temporary files ---------------------------------------------------------------

def temp_directory(runtime) -> Path:
    """``<data_dir>/tmp/role-packages``; stale files from an interrupted request are removed."""
    directory = runtime_data_dir(runtime) / "tmp" / "role-packages"
    directory.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - TEMP_MAX_AGE_SECONDS
    for item in directory.iterdir():
        try:
            if item.is_file() and item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError as exc:  # another request may be using it; the next sweep retries
            logger.info("role_package_temp_sweep_skipped", extra={"error_type": type(exc).__name__})
    return directory


def new_temp_path(runtime, prefix: str) -> Path:
    return temp_directory(runtime) / f"{prefix}-{secrets.token_hex(8)}.sor"


def remove(path: Path | None) -> None:
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("role_package_temp_remove_failed", extra={"error_type": type(exc).__name__})


async def receive_upload(request: Request, runtime, limit: int, multipart_overhead: int
                         ) -> tuple[Path, dict[str, bytes]]:
    """Write the uploaded package to a temporary file without holding it in memory.

    Returns the package path and the small form fields (multipart only). A raw
    ``application/zip`` body is the package itself.
    """
    content_type = request.headers.get("content-type", "")
    multipart = content_type.split(";", 1)[0].strip().casefold() == "multipart/form-data"
    target = new_temp_path(runtime, "import")
    try:
        if multipart:
            fields = await _receive_multipart(request, content_type, target, limit, limit + multipart_overhead)
        else:
            fields = {}
            size = 0
            with target.open("wb") as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, "Role upload exceeds size limit")
                    stream.write(chunk)
        return target, fields
    except BaseException:
        remove(target)
        raise


async def _receive_multipart(request: Request, content_type: str, target: Path, file_limit: int,
                             total_limit: int) -> dict[str, bytes]:
    from multipart.multipart import MultipartParser, parse_options_header

    _, params = parse_options_header(content_type)
    boundary = params.get(b"boundary")
    if not boundary:
        raise HTTPException(422, "Multipart request is invalid")
    fields: dict[str, bytes] = {}
    state = {"header_field": b"", "header_value": b"", "headers": {}, "name": None, "is_file": False,
             "buffer": None, "file_seen": False, "file_size": 0, "error": None}
    stream = target.open("wb")

    def on_part_begin():
        state.update(headers={}, name=None, is_file=False, buffer=None)

    def on_header_field(data, start, end):
        state["header_field"] += data[start:end]

    def on_header_value(data, start, end):
        state["header_value"] += data[start:end]

    def on_header_end():
        state["headers"][state["header_field"].strip().lower()] = state["header_value"].strip()
        state["header_field"] = state["header_value"] = b""

    def on_headers_finished():
        disposition = state["headers"].get(b"content-disposition", b"")
        kind, options = parse_options_header(disposition)
        name = options.get(b"name")
        if kind != b"form-data" or not name:
            return
        name = name.decode("utf-8", "replace")
        if name in fields or (name in {"file", "package"} and state["file_seen"]):
            state["error"] = HTTPException(422, "Multipart field is repeated")
            return
        state["name"] = name
        if name in {"file", "package"}:
            state["is_file"] = b"filename" in options
            state["file_seen"] = True
        else:
            state["buffer"] = bytearray()

    def on_part_data(data, start, end):
        if state["error"] is not None or state["name"] is None:
            return
        chunk = data[start:end]
        if state["buffer"] is not None:
            state["buffer"] += chunk
            if len(state["buffer"]) > 4096:
                state["error"] = HTTPException(422, "Multipart field is too long")
        else:
            state["file_size"] += len(chunk)
            if state["file_size"] > file_limit:
                state["error"] = HTTPException(413, "Role upload exceeds size limit")
                return
            stream.write(chunk)

    def on_part_end():
        if state["buffer"] is not None and state["name"] is not None:
            fields[state["name"]] = bytes(state["buffer"])

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished,
        "on_part_data": on_part_data, "on_part_end": on_part_end})
    total = 0
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > total_limit:
                raise HTTPException(413, "Role upload exceeds size limit")
            try:
                parser.write(chunk)
            except Exception:
                raise HTTPException(422, "Multipart request is invalid") from None
            if state["error"] is not None:
                raise state["error"]
        try:
            parser.finalize()
        except Exception:
            raise HTTPException(422, "Multipart request is invalid") from None
    finally:
        stream.close()
    if not state["file_seen"] or not state["is_file"] or state["file_size"] == 0:
        raise role_error(422, "INVALID_INPUT")
    return fields


# ---- reading a package -------------------------------------------------------------

def _read_entry(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    """Read by actual bytes, never trusting the size written in the central directory."""
    try:
        with archive.open(info) as source:
            data = source.read(limit + 1)
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, ValueError, NotImplementedError):
        raise _invalid(info.filename, "表情文件损坏") from None
    if len(data) > limit or len(data) != info.file_size:
        raise _too_large()
    return data


def split_package(path: Path, role_zip_limit: int, role_file_limit: int, role_expanded_limit: int
                  ) -> tuple[bytes, list[dict] | None, int]:
    """Return (the role part as ZIP bytes, validated stickers or None, file count).

    A package without ``stickers/`` is returned byte for byte and keeps the old 10 MB
    limit; only a package that carries stickers may use the larger one (D30 §3).
    """
    size = path.stat().st_size
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        if size > role_zip_limit:
            raise HTTPException(413, "Role package exceeds upload size limit") from None
        return path.read_bytes(), None, 0
    with archive:
        infos = archive.infolist()
        sticker_infos = [item for item in infos if item.filename.replace("\\", "/").startswith(f"{DIRECTORY}/")]
        role_infos = [item for item in infos if item not in sticker_infos]
        file_count = sum(1 for item in infos if not item.is_dir())
        if not sticker_infos:
            if size > role_zip_limit:
                raise HTTPException(413, "Role package exceeds upload size limit")
            return path.read_bytes(), None, file_count
        if size > MAX_PACKAGE_BYTES:
            raise HTTPException(413, "Role package exceeds upload size limit")
        if "manifest.json" not in archive.namelist():
            raise _invalid(DIRECTORY, "只有 .sor 角色包可以带表情包")
        if len(role_infos) > role_file_limit or sum(item.file_size for item in role_infos) > role_expanded_limit:
            raise _too_large()
        # The role part goes through the unchanged reader; it never sees stickers/.
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as role_part:
            for item in role_infos:
                try:
                    content = b"" if item.is_dir() else archive.read(item)
                except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error):
                    raise role_error(422, "ROLE_PACKAGE_INVALID", issues=[
                        issue("PACKAGE_ARCHIVE_INVALID", item.filename, "角色包格式无效")]) from None
                role_part.writestr(item, content)
        validated = _validate_stickers(archive, sticker_infos)
        return buffer.getvalue(), validated, file_count


def _validate_stickers(archive: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> list[dict]:
    images: dict[str, zipfile.ZipInfo] = {}
    library_info = None
    seen = set()
    total = 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        if name in seen:
            raise _invalid(name, "表情包里有重复的路径")
        seen.add(name)
        if info.flag_bits & 1:
            raise _invalid(name, "表情包里有加密的文件")
        if stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK:
            raise _invalid(name, "表情包里有链接")
        if info.is_dir():
            if name.rstrip("/") != DIRECTORY:
                raise _invalid(name, "表情包里不能有子目录")
            continue
        if info.file_size > MAX_RATIO * max(info.compress_size, 1):
            raise _too_large()
        if name == LIBRARY:
            if info.file_size > MAX_LIBRARY_BYTES:
                raise _too_large()
            library_info = info
            continue
        match = _IMAGE_NAME.match(name)
        if match is None:
            raise _invalid(name, "表情包里有不支持的文件")
        if info.file_size > stickers.MAX_FILE_BYTES:
            raise _too_large()
        total += info.file_size
        images[name.rsplit("/", 1)[1]] = info
    if len(images) > MAX_STICKERS or total > MAX_STICKER_BYTES:
        raise _too_large()
    if library_info is None:
        raise _invalid(LIBRARY, "表情包缺少 library.json")
    try:
        library = json.loads(_read_entry(archive, library_info, MAX_LIBRARY_BYTES))
    except (ValueError, UnicodeError, RecursionError):
        raise _invalid(LIBRARY, "library.json 无效") from None
    if not isinstance(library, dict) or library.get("schema_version") != 1 or not isinstance(library.get("stickers"), list):
        raise _invalid(LIBRARY, "library.json 无效")
    entries = library["stickers"]
    if len(entries) > MAX_STICKERS:
        raise _too_large()
    referenced = set()
    result = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _invalid(LIBRARY, "library.json 无效")
        slug, file_name, digest = entry.get("slug"), entry.get("file"), entry.get("md5")
        if not (isinstance(digest, str) and _MD5.match(digest) and slug == f"s-{digest[:12]}"
                and isinstance(file_name, str) and file_name in images and file_name.startswith(f"{slug}.")):
            raise _invalid(LIBRARY, "表情记录与文件对不上")
        if file_name in referenced:
            raise _invalid(LIBRARY, "表情记录重复")
        referenced.add(file_name)
        result.append({"slug": slug, "md5": digest, "info": images[file_name],
                       **{key: entry[key] for key in _CARRIED if key in entry}})
    if referenced != set(images):
        raise _invalid(DIRECTORY, "表情包里有没登记的图片")
    for item in result:
        data = _read_entry(archive, item["info"], stickers.MAX_FILE_BYTES)
        if hashlib.md5(data).hexdigest() != item["md5"]:
            raise _invalid(item["info"].filename, "表情文件与记录不一致")
    return result


def expanded_bytes(validated: list[dict] | None) -> int:
    return sum(item["info"].file_size for item in validated or [])


def ensure_space(runtime, needed: int) -> None:
    free = shutil.disk_usage(runtime_data_dir(runtime)).free
    if free < needed + FREE_SPACE_MARGIN:
        raise role_error(507, "STORAGE_INSUFFICIENT")


# ---- writing into a role -----------------------------------------------------------

def _labels(entry: dict) -> dict:
    labels = stickers.clean_labels({key: entry.get(key) for key in ("name", "description", "emotions", "scenes", "tags")})
    if not labels["name"]:
        labels["name"] = "表情"
    return labels


def write_into_role(app, runtime, role_id: str, path: Path, validated: list[dict]) -> dict:
    """Stage every new sticker, then move them in and write the library once (D30 §4.3)."""
    stickers.ensure_idle(app, role_id)
    directory = stickers.role_directory(runtime, role_id, create=True)
    counts = {"imported": 0, "duplicate": 0, "skipped": 0}
    skipped_reasons: dict[str, int] = {}
    with stickers._role_lock(role_id):
        library = stickers.load_library(directory, role_id)
        known = {item["md5"] for item in library["stickers"]}
        staging = Path(tempfile.mkdtemp(prefix=".import-", dir=directory))
        moved: list[Path] = []
        try:
            new_items = []
            with zipfile.ZipFile(path) as archive:
                for entry in validated:
                    if entry["md5"] in known:
                        counts["duplicate"] += 1  # the local labels win (D30 Q5)
                        continue
                    data = _read_entry(archive, entry["info"], stickers.MAX_FILE_BYTES)
                    if hashlib.md5(data).hexdigest() != entry["md5"]:
                        raise _invalid(entry["info"].filename, "表情文件与记录不一致")
                    try:
                        info = stickers.inspect_image(data)
                    except stickers.StickerRejected as exc:
                        counts["skipped"] += 1
                        skipped_reasons[exc.reason_code] = skipped_reasons.get(exc.reason_code, 0) + 1
                        continue
                    known.add(entry["md5"])
                    file_name = f"{entry['slug']}.{stickers.EXTENSION[info['format']]}"
                    (staging / file_name).write_bytes(data)
                    labels = _labels(entry)
                    item = {"slug": entry["slug"], "file": file_name, "md5": entry["md5"],
                            "mime_type": stickers.MIME[info["format"]],
                            **{key: info[key] for key in ("format", "animated", "frames", "width", "height", "bytes",
                                                          "collect_reason")},
                            **labels,
                            "enabled": entry.get("enabled") is not False,
                            "allow_image_send": None if info["animated"] else entry.get("allow_image_send") is not False,
                            "source": entry.get("source") if entry.get("source") in {"import", "ai_drawn"} else "import",
                            "imported_at": stickers._now(),
                            "tagging": "done" if labels["emotions"] or labels["scenes"] else "skipped"}
                    if entry.get("name_edited") is True:
                        item["name_edited"] = True
                    if entry.get("trigger") in {"manual", "companion"}:
                        item["trigger"] = entry["trigger"]
                    new_items.append(item)
            for item in new_items:
                target = directory / item["file"]
                os.replace(staging / item["file"], target)
                moved.append(target)
            if new_items:
                library["stickers"].extend(new_items)
                stickers.save_library(directory, library, role_id)
            counts["imported"] = len(new_items)
        except BaseException:
            for target in moved:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    logger.info("role_package_stickers_imported", extra={"role_id": role_id, **counts, "skipped_reasons": skipped_reasons})
    return {**counts, "skipped_reasons": skipped_reasons}


# ---- export ------------------------------------------------------------------------

def export_entries(app, runtime, role_id: str) -> list[dict]:
    """A snapshot of the library to put in the package; refuses a library over the limits."""
    stickers.ensure_idle(app, role_id)
    try:
        directory = stickers.role_directory(runtime, role_id, create=False)
    except HTTPException:
        return []
    if not directory.is_dir():
        return []
    with stickers._role_lock(role_id):
        library = stickers.load_library(directory, role_id)
    items = list(library["stickers"])
    total = sum(int(item.get("bytes") or 0) for item in items)
    if len(items) > MAX_STICKERS or total > MAX_STICKER_BYTES:
        raise role_error(413, "ROLE_PACKAGE_STICKERS_TOO_LARGE", count=len(items), bytes=total,
                         max_count=MAX_STICKERS, max_bytes=MAX_STICKER_BYTES)
    return [{"directory": directory, **item} for item in items]


def write_package(path: Path, role_files: dict[str, bytes], entries: list[dict]) -> int:
    """Role files deflated, sticker files stored (already compressed). Returns skipped count."""
    skipped = 0
    library = []
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in role_files.items():
            archive.writestr(name, content)
        for item in entries:
            source = item["directory"] / item["file"]
            try:
                if source.is_symlink() or not source.is_file():
                    raise OSError("missing")
                data = source.read_bytes()
            except OSError:
                skipped += 1
                continue
            if hashlib.md5(data).hexdigest() != item.get("md5") or item.get("slug") != f"s-{str(item.get('md5'))[:12]}":
                skipped += 1  # changed or damaged outside Stella (D30 §2)
                continue
            archive.writestr(zipfile.ZipInfo(f"{DIRECTORY}/{item['file']}", date_time=(2026, 1, 1, 0, 0, 0)), data,
                             compress_type=zipfile.ZIP_STORED)
            library.append({"slug": item["slug"], "file": item["file"], "md5": item["md5"],
                            **{key: item[key] for key in _CARRIED if key in item}})
        archive.writestr(LIBRARY, json.dumps({"schema_version": 1, "stickers": library}, ensure_ascii=False, indent=1))
    if skipped:
        logger.warning("role_package_stickers_skipped", extra={"count": skipped})
    return skipped


__all__ = ["DIRECTORY", "LIBRARY", "MAX_PACKAGE_BYTES", "MAX_STICKERS", "MAX_STICKER_BYTES", "ensure_space",
           "expanded_bytes", "export_entries", "new_temp_path", "receive_upload", "remove", "split_package",
           "write_into_role", "write_package"]
