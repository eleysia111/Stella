"""N11 sticker library routes: every path is per role (§2.2 item 9, N2 isolation)."""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import Field, StringConstraints, model_validator
from starlette.concurrency import run_in_threadpool

from app import stickers
from app.desktop import envelope
from app.role_registry import role_error
from app.schemas import Input

router = APIRouter(prefix="/roles", tags=["stickers"])
MAX_REQUEST_BYTES = stickers.MAX_FILES * stickers.MAX_FILE_BYTES + 4 * 1024 * 1024
Slug = Annotated[str, StringConstraints(pattern=r"^s-[0-9a-f]{12}$")]
Label = Annotated[str, StringConstraints(min_length=1, max_length=12)]


class StickerPatch(Input):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)] | None = None
    description: Annotated[str, Field(max_length=80)] | None = None
    emotions: Annotated[list[Literal[stickers.EMOTIONS]], Field(max_length=stickers.MAX_LABELS)] | None = None  # type: ignore[valid-type]
    scenes: Annotated[list[Literal[stickers.SCENES]], Field(max_length=stickers.MAX_LABELS)] | None = None  # type: ignore[valid-type]
    tags: Annotated[list[Label], Field(max_length=stickers.MAX_TAGS)] | None = None
    enabled: bool | None = None
    allow_image_send: bool | None = None


class BatchSlugs(Input):
    """K46: 1–200 stickers by slug."""
    slugs: Annotated[list[Slug], Field(min_length=1, max_length=stickers.BATCH_MAX)]


class BatchRetag(Input):
    """K46: either these slugs, or ``untagged: true`` for every sticker still waiting for labels."""
    slugs: Annotated[list[Slug], Field(min_length=1, max_length=stickers.BATCH_MAX)] | None = None
    untagged: bool | None = None

    @model_validator(mode="after")
    def _one_selection(self):
        if (self.slugs is None) == (self.untagged is not True):
            raise ValueError("give either slugs or untagged: true")
        return self


def _role_runtime(request: Request, role_id: str):
    """N2: the role must exist and be readable; draft roles (new-role wizard) are allowed."""
    from app.role_notebook import accessible_record, registry_for_request
    from app.api.v1.routes.roles import runtime_for
    registry = registry_for_request(request)
    accessible_record(registry, role_id)
    return runtime_for(request)


async def _context(request: Request, role_id: str):
    return await run_in_threadpool(_role_runtime, request, role_id)


def _find(library: dict, slug: str) -> dict:
    item = next((row for row in library["stickers"] if row["slug"] == slug), None)
    if item is None:
        raise role_error(404, "STICKER_NOT_FOUND")
    return item


@router.post("/{role_id}/stickers/import", status_code=202)
async def import_stickers(role_id: str, request: Request):
    runtime = await _context(request, role_id)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().casefold() != "multipart/form-data":
        raise HTTPException(415, "Sticker import must use multipart/form-data")
    try:
        declared = int(request.headers.get("content-length", "0"))
    except ValueError:
        declared = 0
    if declared > MAX_REQUEST_BYTES:
        raise role_error(413, "PAYLOAD_TOO_LARGE")
    form = await request.form(max_files=1000, max_fields=20)
    try:
        uploads = [value for key, value in form.multi_items() if key == "files" and hasattr(value, "read")]
        if not uploads:
            raise role_error(422, "INVALID_INPUT", field="files")
        if len(uploads) > stickers.MAX_FILES:
            # §2.2 item 4: the whole batch does not start; nothing is dropped silently.
            raise role_error(422, "STICKER_IMPORT_TOO_MANY", count=len(uploads))
        auto_raw = form.get("auto_tag")
        directory = await run_in_threadpool(stickers.role_directory, runtime, role_id, create=True)
        library = await run_in_threadpool(stickers.load_library, directory, role_id)
        if auto_raw is None:
            auto_tag = bool(library.get("import_preferences", {}).get("auto_tag", True))
        elif auto_raw in {"true", "false"}:
            auto_tag = auto_raw == "true"
        else:
            raise role_error(422, "INVALID_INPUT", field="auto_tag")
        staging = Path(await run_in_threadpool(tempfile.mkdtemp, ".import-", None, str(directory)))
        staged = []
        for index, upload in enumerate(uploads):
            target = staging / f"{index:03d}.bin"
            size = 0
            with target.open("wb") as stream:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > stickers.MAX_FILE_BYTES:
                        break  # recorded as STICKER_TOO_LARGE by the job; never kept whole
                    stream.write(chunk)
            if size > stickers.MAX_FILE_BYTES:
                target.unlink()
                staged.append((upload.filename, None))  # the job reports STICKER_TOO_LARGE
            else:
                staged.append((upload.filename, target))
    finally:
        await form.close()

    def remember():
        with stickers._role_lock(role_id):
            current = stickers.load_library(directory, role_id)
            if current.get("import_preferences", {}).get("auto_tag") != auto_tag:
                current["import_preferences"] = {"auto_tag": auto_tag}
                stickers.save_library(directory, current, role_id)
    await run_in_threadpool(remember)
    job = stickers.start_job(request.app, runtime, role_id, staged, staging, auto_tag)
    return JSONResponse(envelope(request, {"job_id": job["job_id"], "total": len(staged)}), status_code=202)


@router.get("/{role_id}/stickers/import/{job_id}")
async def import_status(role_id: str, job_id: str, request: Request):
    await _context(request, role_id)
    return envelope(request, stickers.job_view(stickers.get_job(request.app, role_id, job_id)))


@router.post("/{role_id}/stickers/import/{job_id}/cancel")
async def cancel_import(role_id: str, job_id: str, request: Request):
    await _context(request, role_id)
    job = stickers.get_job(request.app, role_id, job_id)
    if job["status"] == "running":
        job["cancel"] = True
    return envelope(request, stickers.job_view(job))


@router.post("/{role_id}/stickers/batch-delete")
async def batch_delete_stickers(role_id: str, payload: BatchSlugs, request: Request):
    """K46: delete several stickers (files, manifest and library) with one library write."""
    runtime = await _context(request, role_id)
    result = await run_in_threadpool(stickers.batch_delete, request.app, runtime, role_id, payload.slugs)
    if result["deleted"]:
        await stickers.reload_if_active(request.app, role_id)
    return envelope(request, result)


@router.post("/{role_id}/stickers/batch-retag", status_code=202)
async def batch_retag_stickers(role_id: str, payload: BatchRetag, request: Request):
    """K46: tag stickers one by one in the background and save each result at once (Q25)."""
    runtime = await _context(request, role_id)
    capability = await run_in_threadpool(stickers.tagging_capability, request.app)
    if capability["provider_id"] is None:
        raise role_error(503, "NO_ACTIVE_PROVIDER")
    if capability["image_input"] == "unsupported":
        raise role_error(409, "STICKER_TAGGING_UNAVAILABLE")
    stickers.ensure_idle(request.app, role_id)
    if payload.untagged:
        slugs = await run_in_threadpool(stickers.untagged_slugs, runtime, role_id)
        slugs = slugs[:stickers.BATCH_MAX]
    else:
        slugs = list(payload.slugs or [])
    job = stickers.start_retag(request.app, runtime, role_id, slugs)
    return JSONResponse(envelope(request, {"job_id": job["job_id"], "total": len(job["items"])}), status_code=202)


@router.get("/{role_id}/stickers/batch-retag/{job_id}")
async def batch_retag_status(role_id: str, job_id: str, request: Request):
    await _context(request, role_id)
    return envelope(request, stickers.retag_view(stickers.get_retag(request.app, role_id, job_id)))


@router.post("/{role_id}/stickers/batch-retag/{job_id}/cancel")
async def cancel_batch_retag(role_id: str, job_id: str, request: Request):
    await _context(request, role_id)
    job = stickers.get_retag(request.app, role_id, job_id)
    if job["status"] == "running":
        job["cancel"] = True
    return envelope(request, stickers.retag_view(job))


@router.get("/{role_id}/stickers")
async def list_stickers(role_id: str, request: Request,
                        emotion: Literal[stickers.EMOTIONS] | None = None,  # type: ignore[valid-type]
                        scene: Literal[stickers.SCENES] | None = None,  # type: ignore[valid-type]
                        send_mode: Literal["sticker", "image", "image_disabled", "untagged", "collect_only"] | None = None,
                        enabled: bool | None = None,
                        trigger: Literal["manual", "companion"] | None = None,
                        sort: Literal["imported", "last_sent", "name"] = Query("imported")):
    runtime = await _context(request, role_id)

    def read():
        directory = stickers.role_directory(runtime, role_id)
        return stickers.load_library(directory, role_id) if directory.exists() else stickers._empty_library(role_id)
    library = await run_in_threadpool(read)
    stats = await run_in_threadpool(stickers.send_stats, runtime, role_id)
    items = [stickers.public(item, stats) for item in library["stickers"]]
    # D30 §2: the export dialog shows how big the sticker part of a package would be.
    counts = {"total": len(items), "total_bytes": sum(int(item["bytes"] or 0) for item in items), **{mode: sum(item["send_mode"] == mode for item in items)
                                      for mode in ("sticker", "image", "image_disabled", "untagged", "collect_only")}}
    items = [item for item in items
             if (emotion is None or emotion in item["emotions"]) and (scene is None or scene in item["scenes"])
             and (send_mode is None or item["send_mode"] == send_mode)
             and (enabled is None or item["enabled"] is enabled)
             # N12 §5 Q11: 「伴侣现画」 filter.
             and (trigger is None or item.get("trigger") == trigger)]
    if sort == "name":
        items.sort(key=lambda item: (item["name"] or "", item["slug"]))
    elif sort == "last_sent":
        # Never-sent stickers last, then newest import first.
        items.sort(key=lambda item: (item["imported_at"] or "", item["slug"]), reverse=True)
        items.sort(key=lambda item: item["last_sent_at"] or "", reverse=True)
    else:
        items.sort(key=lambda item: (item["imported_at"] or "", item["slug"]), reverse=True)
    capability = await run_in_threadpool(stickers.tagging_capability, request.app)
    return envelope(request, {"items": items, "counts": counts, "send_capability": stickers.send_capability(request.app),
                              "tagging_capability": capability,
                              "import_preferences": {"auto_tag": bool(library["import_preferences"].get("auto_tag", True))}})


@router.patch("/{role_id}/stickers/{slug}")
async def update_sticker(role_id: str, slug: Slug, payload: StickerPatch, request: Request):
    runtime = await _context(request, role_id)
    changes = payload.model_dump(exclude_unset=True)

    def write():
        directory = stickers.role_directory(runtime, role_id)
        with stickers._role_lock(role_id):
            library = stickers.load_library(directory, role_id)
            item = _find(library, slug)
            if "allow_image_send" in changes and item.get("animated"):
                raise role_error(422, "INVALID_INPUT", field="allow_image_send")
            for key, value in changes.items():
                if value is None:
                    raise role_error(422, "INVALID_INPUT", field=key)
                item[key] = list(dict.fromkeys(value)) if isinstance(value, list) else value
            if "name" in changes:
                item["name_edited"] = True  # K46: batch retag keeps a name the user chose
            stickers.save_library(directory, library, role_id)
            return stickers.public(item, stickers.send_stats(runtime, role_id))
    result = await run_in_threadpool(write)
    await stickers.reload_if_active(request.app, role_id)
    return envelope(request, result)


@router.delete("/{role_id}/stickers/{slug}")
async def delete_sticker(role_id: str, slug: Slug, request: Request):
    runtime = await _context(request, role_id)

    def remove():
        directory = stickers.role_directory(runtime, role_id)
        with stickers._role_lock(role_id):
            library = stickers.load_library(directory, role_id)
            item = _find(library, slug)
            library["stickers"].remove(item)
            stickers.save_library(directory, library, role_id)
            target = directory / item["file"]
            if target.exists() and not stickers._is_link(target):
                target.unlink()
        if item.get("source") == "ai_drawn" and item.get("emotions") and item.get("scenes"):
            # N12 §5: the companion no longer draws this intent until the user lifts it.
            from app import companion_drawing
            companion_drawing.block(request.app.state.desktop, role_id, item["emotions"][0], item["scenes"][0])
    await run_in_threadpool(remove)
    await stickers.reload_if_active(request.app, role_id)
    return envelope(request, {"slug": slug, "deleted": True})


@router.get("/{role_id}/stickers/{slug}/file")
async def sticker_file(role_id: str, slug: Slug, request: Request):
    runtime = await _context(request, role_id)

    def locate():
        directory = stickers.role_directory(runtime, role_id)
        item = _find(stickers.load_library(directory, role_id), slug)
        path = directory / item["file"]
        if not path.is_file() or stickers._is_link(path):
            raise role_error(404, "STICKER_NOT_FOUND")
        return path, item["mime_type"]
    path, media_type = await run_in_threadpool(locate)
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@router.post("/{role_id}/stickers/{slug}/retag")
async def retag_sticker(role_id: str, slug: Slug, request: Request):
    runtime = await _context(request, role_id)
    capability = await run_in_threadpool(stickers.tagging_capability, request.app)
    if capability["provider_id"] is None:
        raise role_error(503, "NO_ACTIVE_PROVIDER")
    if capability["image_input"] == "unsupported":
        raise role_error(409, "STICKER_TAGGING_UNAVAILABLE")

    def read():
        directory = stickers.role_directory(runtime, role_id)
        item = _find(stickers.load_library(directory, role_id), slug)
        return (directory / item["file"]).read_bytes()
    data = await run_in_threadpool(read)
    labels = await stickers.tag_image(request.app, data)
    return envelope(request, {"suggestion": labels, "saved": False})
