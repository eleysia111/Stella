"""请求级 role/scope 隔离契约。"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.desktop import runtime_for


def role_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


async def require_role_context(request: Request, *, role_id: str, scope_ids: Iterable[str]) -> Any:
    """Validate the complete caller-selected context before any business query.

    The checks take the Core store lock and run SQL, so they run in the threadpool: doing them on the
    event loop let one waiting request freeze every other request, /healthz included (F13 B1).
    """
    return await run_in_threadpool(_check_role_context, request, role_id, tuple(scope_ids))


def _check_role_context(request: Request, role_id: str, scope_ids: tuple[str, ...]) -> Any:
    from app.person_scope import normalize_scope, require_data_ready
    runtime = runtime_for(request)
    require_data_ready(request.app)  # D24 §6.1: fail-closed while the upgrade has not completed
    normalized_role = role_id.strip()
    normalized_scopes = tuple(dict.fromkeys(normalize_scope(scope.strip()) for scope in scope_ids))
    if not normalized_role or any(not scope for scope in normalized_scopes):
        raise role_error(422, "INVALID_INPUT", "role_id and scope_id must not be blank")
    role_exists = getattr(runtime.store, "role_exists", None)
    is_bound = getattr(runtime.store, "role_scope_is_bound", None)
    if not callable(role_exists) or not callable(is_bound):
        raise role_error(503, "SERVICE_UNAVAILABLE", "Role context service is unavailable")
    if not role_exists(normalized_role):
        raise role_error(404, "ROLE_NOT_FOUND", "Requested role is not registered")
    registry = getattr(request.app.state, "role_registry", None)
    if registry is not None:
        value = registry.get_role(normalized_role)
        if value is not None and value.get("status") == "retained":
            raise role_error(409, "ROLE_SCOPE_UNBOUND", "Requested role data is locked")
    if any(not is_bound(role_id=normalized_role, scope_id=scope) for scope in normalized_scopes):
        raise role_error(409, "ROLE_SCOPE_UNBOUND", "Requested role is not bound to every scope")
    return runtime


def cross_role_denied() -> HTTPException:
    return role_error(403, "CROSS_ROLE_ACCESS_DENIED", "Resource belongs to another role")
