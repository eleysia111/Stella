"""N8 §7 (K4b): preview, confirm, follow and roll back a one-time ``D:\\stella`` import."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.data_import import FORMAT, DataImportManager, ImportError_, get_job, public_job
from app.desktop import envelope, runtime_for
from app.schemas import RoleId

router = APIRouter(prefix="/data-imports", tags=["data-imports"])
_JOB = r"^[0-9a-f]{32}$"
ChannelScope = Literal["wechatauto", "wechatauto-private", "wechatauto-group"]  # D24 §8


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_dir: str = Field(min_length=1, max_length=1024)
    format: Literal["stella-v1"] = FORMAT
    target_role_id: RoleId  # N13: no built-in default role
    target_scope_id: ChannelScope | None = None
    scope_mapping: dict[str, ChannelScope] | None = Field(None, max_length=16)


class ImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^imp_[0-9a-f]{24}$")
    confirm_token: str = Field(min_length=16, max_length=128)
    confirm_source_dir: str = Field(min_length=1, max_length=1024)


def manager_for(request: Request) -> DataImportManager:
    runtime_for(request)
    manager = getattr(request.app.state, "data_imports", None)
    if manager is None:
        raise HTTPException(503, detail={"code": "SERVICE_UNAVAILABLE"})
    return manager


@router.post("/preview")
async def preview(body: PreviewRequest, request: Request):
    """Read-only: snapshot, integrity and conflict counts; the target is not written."""
    manager = manager_for(request)
    try:
        value = await run_in_threadpool(manager.preview, body.model_dump())
    except ImportError_ as error:
        raise error.http() from None
    return envelope(request, value)


@router.post("", status_code=202)
async def start(body: ImportRequest, request: Request):
    manager = manager_for(request)
    try:
        job_id, preview_state = await run_in_threadpool(manager.start, body.model_dump())
    except ImportError_ as error:
        raise error.http() from None
    manager.launch(job_id, preview_state)
    return envelope(request, {"job_id": job_id, "status": "pending"})


@router.get("/{job_id}")
async def job(request: Request, job_id: str = Path(..., pattern=_JOB)):
    manager_for(request)
    value = await run_in_threadpool(get_job, runtime_for(request).store, job_id)
    if value is None:
        raise HTTPException(404, detail={"code": "NOT_FOUND"})
    return envelope(request, public_job(value))


@router.post("/{job_id}/rollback")
async def rollback(request: Request, job_id: str = Path(..., pattern=_JOB)):
    """N8 §7 rule 5: undo one successful import; rows that were deduplicated stay."""
    manager = manager_for(request)
    try:
        value = await run_in_threadpool(manager.rollback, job_id)
    except ImportError_ as error:
        raise error.http() from None
    return envelope(request, public_job(value))


__all__ = ["router"]
