from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Query, Request
from starlette.concurrency import run_in_threadpool

from app.channel_identity import IdentityResolver
from app.desktop import envelope, page_items
from app.role_context import require_role_context, role_error
from app.schemas import RoleId, Scope


router = APIRouter(prefix="/beliefs", tags=["beliefs"])


@router.get("")
async def list_beliefs(
    request: Request,
    scope_id: Annotated[Scope, Query()],
    role_id: Annotated[RoleId, Query()],
    page: int = Query(1, ge=1, le=10_000),
    pageSize: int = Query(20, ge=1, le=100),
):
    runtime = await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    read_beliefs = getattr(runtime.store, "list_beliefs", None)
    if not callable(read_beliefs):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Belief read service is unavailable")
    try:
        states = await run_in_threadpool(
            read_beliefs,
            scope_id=scope_id,
            observer_role_id=role_id,
        )
        items = [state.to_dict() for state in states]
        # D25 §3.4: who each belief is about, with the same name and avatar as everywhere else.
        resolver = IdentityResolver(request.app, runtime, role_id, scope_id)
        blocks = await run_in_threadpool(resolver.resolve, [item["subject_entity_id"] for item in items])
        for item in items:
            item["subject"] = {key: value for key, value in blocks[item["subject_entity_id"]].items()
                               if not key.startswith("_")}
        json.dumps(items, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise role_error(503, "COGNITION_DATA_INVALID", "Persisted belief data is invalid") from None
    result = page_items(items, page, pageSize)
    result.update(role_id=role_id, scope_id=scope_id)
    return envelope(request, result)
