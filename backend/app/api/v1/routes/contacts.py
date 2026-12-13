from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from app.channel_identity import IdentityResolver
from app.desktop import desktop_for, envelope, page_items
from app.role_context import require_role_context, role_error
from app.schemas import ContactCreate, ContactPatch, PathId, RoleId, Scope

router = APIRouter(prefix="/contacts", tags=["contacts"])


def contact_view(store, role_id: str, scope: str, value: dict, resolver: IdentityResolver | None = None):
    entity_id = value.get("entity_id") or value["id"]
    result = {**value, "entity_id": entity_id, "scope_id": scope, "management_only": True, "profile": None,
              # D24 §7.6
              "kind": "group" if str(entity_id).endswith("@chatroom") else "person"}
    if resolver is not None:
        # D25 §3.2: the entry's own ``name`` stays; ``display_name`` follows the D25 precedence.
        identity = resolver.public(str(entity_id))
        result.update(display_name=identity["display_name"], display_name_source=identity["display_name_source"],
                      avatar=identity["avatar"])
    method = getattr(store.runtime, "get_contact_profile", None)
    if callable(method):
        profile = method(scope_id=scope, entity_id=entity_id, display_name=value["name"], role_id=role_id)
        result["profile"] = profile.to_frontend_json()
    return result


def _resolver(request: Request, store, role_id: str, scope_id: str) -> IdentityResolver:
    return IdentityResolver(request.app, store.runtime, role_id, scope_id)


def list_contacts(store, role_id: str, scope: str, search: str, page: int, page_size: int,
                  resolver: IdentityResolver | None = None):
    items = store.list("contact", scope, role_id=role_id)
    query = search.casefold()
    items = [item for item in items if query in (item["name"] + " " + item.get("description", "")).casefold()]
    result = page_items(items, page, page_size)
    if resolver is not None:
        resolver.resolve([str(item.get("entity_id") or item["id"]) for item in result["items"]])
    result["items"] = [contact_view(store, role_id, scope, item, resolver) for item in result["items"]]
    return result


@router.get("")
async def get_contacts(request: Request, scope_id: Annotated[Scope, Query()],
                       role_id: Annotated[RoleId, Query()],
                       page: int = Query(1, ge=1, le=10000), pageSize: int = Query(20, ge=1, le=100),
                       search: str = Query("", max_length=2000)):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    store = desktop_for(request)
    value = await run_in_threadpool(lambda: list_contacts(store, role_id, scope_id, search, page, pageSize,
                                                          _resolver(request, store, role_id, scope_id)))
    return envelope(request, value)


@router.post("", status_code=201)
async def create_contact(payload: ContactCreate, request: Request, scope_id: Annotated[Scope, Query()],
                         role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    store = desktop_for(request)
    value = await run_in_threadpool(store.write, "contact", scope_id,
                                   payload.model_dump(exclude_none=True), create=True, role_id=role_id)
    return envelope(request, await run_in_threadpool(
        lambda: contact_view(store, role_id, scope_id, value, _resolver(request, store, role_id, scope_id))))


@router.get("/{contact_id}")
async def get_contact(contact_id: str, request: Request, scope_id: Annotated[Scope, Query()],
                      role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    store = desktop_for(request)
    value = await run_in_threadpool(store.get, "contact", scope_id, contact_id, role_id=role_id)
    return envelope(request, await run_in_threadpool(
        lambda: contact_view(store, role_id, scope_id, value, _resolver(request, store, role_id, scope_id))))


@router.put("/{contact_id}")
async def update_contact(contact_id: str, payload: ContactPatch, request: Request, scope_id: Annotated[Scope, Query()],
                         role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    store = desktop_for(request)
    value = await run_in_threadpool(store.write, "contact", scope_id,
                                   payload.model_dump(exclude_unset=True), item_id=contact_id, role_id=role_id)
    return envelope(request, await run_in_threadpool(
        lambda: contact_view(store, role_id, scope_id, value, _resolver(request, store, role_id, scope_id))))


@router.delete("/{contact_id}")
async def delete_contact(contact_id: str, request: Request, scope_id: Annotated[Scope, Query()],
                         role_id: Annotated[RoleId, Query()]):
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    value = await run_in_threadpool(desktop_for(request).delete, "contact", scope_id, contact_id, role_id=role_id)
    return envelope(request, {**value, "memories_deleted": False})


@router.get("/{entity_id}/avatar")
async def get_contact_avatar(entity_id: PathId, request: Request, scope_id: Annotated[Scope, Query()],
                             role_id: Annotated[RoleId, Query()]):
    """D25 §3.5: the locally cached WeChat avatar; 404 when there is none or this role never saw the ID."""
    await require_role_context(request, role_id=role_id, scope_ids=(scope_id,))
    store = desktop_for(request)

    def read():
        resolver = _resolver(request, store, role_id, scope_id)
        found = resolver.block(entity_id).get("_avatar")
        if not found or resolver.cache is None:
            return None
        digest, mime = found
        path = resolver.cache.avatar_path(digest, mime)
        if path is None or not path.is_file():
            return None
        return digest, mime, path.read_bytes()
    found = await run_in_threadpool(read)
    if found is None:
        raise role_error(404, "CONTACT_AVATAR_NOT_FOUND", "Contact avatar not found")
    digest, mime, data = found
    etag = f'"{digest}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") in {etag, digest}:
        return Response(status_code=304, headers=headers)
    return Response(content=data, media_type=mime, headers=headers)
