"""B5 role generation chain: session draft, candidates and the step 10 write.

Adopted steps live in the package's ``generation.json`` (atomic B4 commit,
local only, never exported); pending candidates live in process memory for 30
minutes. Models only ever produce candidates: nothing here writes runtime
files except the explicit ``apply`` transaction.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import secrets
import time
from copy import deepcopy
from datetime import datetime
from uuid import UUID, uuid4

import logging

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app import generation_assembly as assembly
from app import generation_prompts as prompts
from app import generation_schema as schema
from app import notebook_operations as ops
from app.desktop import desktop_for, envelope
from app.role_notebook import accessible_record, digest, encode, registry_for_request, source_revision
from app.role_registry import PACKAGE_FILE_LOCK, SHANGHAI, role_error
from app.schemas import (GenerationAccept, GenerationApply, GenerationAssemble, GenerationCreate,
                         GenerationGenerate, GenerationKeep)

SESSION_FILE = "generation.json"
IMAGE_FILE = "generation-image.bin"
LOCAL_FILES = frozenset({SESSION_FILE, IMAGE_FILE})
CANDIDATE_TTL = 1800
# B5 third draft D5: 再抽一次 keeps the newest three pending candidates of a step.
CANDIDATE_HISTORY = 3
MAX_SOURCE_TEXT = 5000
MAX_INSTRUCTION = 5000
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_REQUEST_BYTES = 8 * 1024 * 1024

router = APIRouter(prefix="/roles", tags=["role-generation"])
logger = logging.getLogger("stella_desktop_api")


# ---- state -------------------------------------------------------------------

def _state(app):
    if not hasattr(app.state, "generation_candidates"):
        app.state.generation_candidates = {}
    if not hasattr(app.state, "generation_busy"):
        app.state.generation_busy = {"generate": set(), "apply": set()}
    return app.state.generation_candidates, app.state.generation_busy


def _now():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


def _read_session(files, role_id):
    raw = files.get(SESSION_FILE)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
        if (not isinstance(value, dict) or value.get("schema_version") != 1 or value.get("role_id") != role_id
                or not isinstance(value.get("steps"), dict) or set(value["steps"]) - set(schema.STEPS)
                or not isinstance(value.get("session_id"), str) or not isinstance(value.get("source"), dict)
                or type(value.get("revision")) is not int):
            raise ValueError
        for row in value["steps"].values():
            if (not isinstance(row, dict) or row.get("status") not in {"empty", "accepted", "stale"}
                    or type(row.get("revision")) is not int or not isinstance(row.get("depends_on", {}), dict)):
                raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise role_error(422, "INVALID_INPUT") from None


def _snapshot(registry, role_id, *, need_session=True, tolerate_corrupt=False):
    """Role record, package files and the session draft for an eligible role."""
    record = accessible_record(registry, role_id)
    files = registry.package_files(role_id)  # materializes a legacy draft first
    record = registry._require_record(role_id)
    eligible = record["source"] != "bundled" and not {"__init__.py", "wechat_persona_prompt.py"} & set(files)
    if eligible and record["status"] != "draft":
        try:
            eligible = json.loads(files["manifest.json"]).get("stella_spec_version") == "1.1.0"
        except (KeyError, ValueError, UnicodeError, AttributeError):
            eligible = False
    if not eligible:
        raise role_error(409, "GENERATION_ROLE_NOT_ELIGIBLE")
    try:
        session = _read_session(files, role_id)
    except HTTPException:
        if not tolerate_corrupt:
            raise
        session = None  # discard must still be able to clear a corrupt draft
    if need_session and session is None:
        raise role_error(404, "GENERATION_SESSION_NOT_FOUND")
    return record, files, session


def _revisions(session, names):
    return {name: session["steps"][name]["revision"] for name in names}


def _ready(session, step):
    return all(session["steps"].get(d, {}).get("status") == "accepted" for d in schema.DEPENDS[step])


def _normalized_deps(session, step):
    """Normalize only the dependency closure of ``step`` (ready deps have content)."""
    cache = {}

    def normalize(name):
        if name not in cache:
            row = session["steps"][name]
            deps = {d: normalize(d) for d in schema.DEPENDS[name] if session["steps"].get(d, {}).get("content") is not None}
            cache[name] = schema.validate(name, row["content"], deps)
        return cache[name]
    return {d: normalize(d) for d in schema.DEPENDS[step]}, cache


def _user_input(session, instruction=""):
    source = session["source"]
    return "\n".join([source.get("text") or "", "、".join(source.get("keywords") or []), instruction or ""])


def _commit(registry, role_id, files, *, completed=None, desktop=None, runtime_changed=False):
    """Commit package files (+operation result) as one compensated transaction."""
    pending = None
    with registry._transaction() as tx:
        stored = registry._read(tx, role_id)
        registry._commit_files(tx, stored, files)
        if runtime_changed:
            pending = desktop.mark_pending_restart("generation", role_id, "角色生成链", tx=tx)
        if completed is not None:
            if callable(completed):
                completed = completed(pending)
            ops.put(tx, completed)
            ops.receipt(registry, completed)
    return pending


# ---- operations ----------------------------------------------------------------

def _lookup(registry, role_id, operation_id, request_hash):
    """Replay an existing operation; None when this ID is new."""
    from app.notebook_apply import replay
    ops.maintain(registry)
    state = ops.read_state(registry)
    receipt = state["operations"].get(ops.key(role_id, operation_id))
    with registry.runtime.store.transaction() as tx:
        record = ops.get(tx, role_id, operation_id)
    if record or receipt:
        if (record or receipt)["request_hash"] != request_hash:
            raise role_error(409, "GENERATION_OPERATION_CONFLICT")
        if (not record or not receipt or record["generation"] != state["generation"]
                or any(record.get(k) != receipt.get(k) for k in ("request_hash", "generation", "status", "output_revision"))):
            raise role_error(409, "NOTEBOOK_OPERATION_STATE_DIVERGED")
        return replay(record)
    return None


def _operation(registry, role_id, operation_id, kind, request_hash):
    return {"role_id": role_id, "operation_id": operation_id, "kind": kind, "request_hash": request_hash,
            "generation": ops.read_state(registry)["generation"], "created_at": time.time()}


def _completed(operation, result, revision=None):
    return {**operation, "status": "completed", "result": result, "output_revision": revision, "finished_at": time.time()}


def _fail(registry, operation, exc):
    from app.notebook_apply import fail
    if not isinstance(exc, HTTPException):
        exc = role_error(409, "GENERATION_INTERRUPTED")
    try:
        fail(registry, operation, exc)
    except (OSError, HTTPException) as error:
        # The run already failed; keep the original error for the caller and
        # leave a trace that its terminal record could not be written.
        logger.warning("generation_operation_fail_record_failed operation_id=%s code=%s error_type=%s",
                       operation.get("operation_id"), exc.detail.get("code") if isinstance(exc.detail, dict) else None,
                       type(error).__name__)


def _fail_request(request, operation, exc):
    _fail(registry_for_request(request), operation, exc)


async def _with_disconnect(request, work):
    from app.notebook_ai import with_disconnect
    return await with_disconnect(request, work, code="GENERATION_INTERRUPTED")


def _hash(kind, payload, **extra):
    body = payload.model_dump(exclude={"operation_id"}) if hasattr(payload, "model_dump") else dict(payload)
    return digest({"kind": kind, "body": body, **extra})


# ---- views ---------------------------------------------------------------------

def _candidate_view(row):
    return {"candidate_id": row["candidate_id"], "step": row["step"], "content": row["content"],
            "depends_on": row["depends_on"], "prompt_version": row["prompt_version"],
            "schema_version": row["schema_version"], "exemplar_version": row["exemplar_version"],
            "provider_id": row["provider_id"], "model": row["model"],
            "expires_at": datetime.fromtimestamp(row["expires"], SHANGHAI).isoformat(timespec="seconds"),
            "source": "llm", "saved": False,
            **({"source_image": row["source_image"]} if row.get("source_image") else {})}


def _live_candidates(app, role_id, session_id, exclude=()):
    """Unexpired pending candidates per step, newest first."""
    candidates, _busy = _state(app)
    now = time.time()
    for key in [k for k, v in candidates.items() if v["expires"] <= now]:
        candidates.pop(key, None)
    by_step = {}
    for row in sorted(candidates.values(), key=lambda v: v["sequence"], reverse=True):
        if row["role_id"] == role_id and row["session_id"] == session_id and row["candidate_id"] not in exclude:
            by_step.setdefault(row["step"], []).append(row)
    return by_step


def session_view(app, record, session, *, exclude_candidates=()):
    pending = _live_candidates(app, record["role_id"], session["session_id"], exclude_candidates)
    steps = []
    for index, name in enumerate(schema.STEPS, 1):
        row = session["steps"].get(name) or {"status": "empty", "revision": 0}
        ready = _ready(session, name)
        actions = []
        if ready:
            actions += ["generate", "accept"]
        if row["status"] == "stale" and ready:
            actions.append("keep")
        steps.append({"step": name, "index": index, "title": schema.TITLES[name], "status": row["status"],
                      "revision": row["revision"], "origin": row.get("origin"), "content": row.get("content"),
                      "depends_on": row.get("depends_on", {}), "dependencies": list(schema.DEPENDS[name]),
                      "optional": name in schema.OPTIONAL_STEPS, "ready": ready,
                      "required_depends_on": _revisions(session, schema.DEPENDS[name]) if ready else None,
                      "prompt_version": row.get("prompt_version"),
                      **({"source_image": row["source_image"]} if row.get("source_image") else {}),
                      "candidate": _candidate_view(pending[name][0]) if name in pending else None,
                      "candidates": [_candidate_view(row) for row in pending.get(name, ())], "actions": actions})
    stale = any(s["status"] == "stale" for s in steps)
    source = {k: session["source"].get(k) for k in ("kind", "text", "keywords", "image")}
    return {"exists": True, "session_id": session["session_id"], "role_id": record["role_id"],
            "prompt_version": session["prompt_version"], "revision": session["revision"], "source": source,
            "steps": steps, "can_assemble": not stale,
            "existing_reference": ("included" if isinstance(session.get("existing_reference"), dict)
                                   else session.get("existing_reference")), "last_applied": session.get("last_applied"),
            "created_at": session["created_at"], "updated_at": session["updated_at"]}


# ---- create / read / delete ----------------------------------------------------

def _source(payload):
    text = payload.text or ""
    keywords = payload.keywords or []
    if len(text) > MAX_SOURCE_TEXT or len(keywords) > 20 or any(len(k) > 50 for k in keywords):
        raise role_error(413, "PAYLOAD_TOO_LARGE")
    try:
        text = schema.text(text, "text", MAX_SOURCE_TEXT, allow_empty=True)
        keywords = [schema.text(k, "keywords", 50) for k in keywords]
    except schema.CandidateError:
        raise role_error(422, "INVALID_INPUT", field="text") from None
    image = _decoded_image(payload.image)
    present = {"text": bool(text.strip()), "keywords": bool(keywords), "image": image is not None}
    kind = payload.source_kind
    if (kind != "mixed" and (not present[kind] or any(v for k, v in present.items() if k != kind))) or (kind == "mixed" and sum(present.values()) < 2):
        raise role_error(422, "INVALID_INPUT", field="source_kind")
    return {"kind": kind, "text": text, "keywords": keywords,
            "image": digest(image.hex()) if image is not None else None,
            "image_media_type": payload.image.media_type if image is not None else None}, image


def create(request, role_id, payload):
    registry = registry_for_request(request)
    source, image = _source(payload)
    request_hash = _hash("generation.create", {"source": source})
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(payload.operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return old
        record, files, session = _snapshot(registry, role_id, need_session=False)
        if session is not None:
            raise role_error(409, "GENERATION_SESSION_EXISTS")
        now = _now()
        # B5 补充裁决: an existing package is a creative reference when it
        # validates and really loads; otherwise the session only records that.
        existing = record["status"] != "draft" or bool(files.get("persona/prompt.txt", b"").strip())
        reference = assembly.existing_reference(record, files) if existing else None
        session = {"schema_version": 1, "existing_package": existing,
                   "existing_reference": reference if reference is not None else ("unavailable" if existing else None), "session_id": str(uuid4()), "role_id": role_id,
                   "prompt_version": prompts.PROMPT_VERSION, "schema_version_candidates": prompts.SCHEMA_VERSION,
                   "exemplar_version": prompts.EXEMPLAR_VERSION, "source": source, "steps": {},
                   "revision": 1, "created_at": now, "updated_at": now, "last_applied": None}
        files = {**files, SESSION_FILE: encode(session)}
        if image is not None:
            files[IMAGE_FILE] = image
        else:
            files.pop(IMAGE_FILE, None)
        result = {**session_view(request.app, record, session), "operation_id": operation, "replayed": False}
        _commit(registry, role_id, files, completed=_completed(_operation(registry, role_id, operation, "generation.create", request_hash), result))
        return result


def read(request, role_id):
    registry = registry_for_request(request)
    with PACKAGE_FILE_LOCK:
        record, _files, session = _snapshot(registry, role_id)
        return session_view(request.app, record, session)


def discard(request, role_id, operation_id):
    registry = registry_for_request(request)
    request_hash = digest({"kind": "generation.discard"})
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return old
        record, files, session = _snapshot(registry, role_id, need_session=False, tolerate_corrupt=True)
        if not LOCAL_FILES & set(files):
            raise role_error(404, "GENERATION_SESSION_NOT_FOUND")
        candidates, busy = _state(request.app)
        if role_id in busy["apply"]:
            raise role_error(409, "GENERATION_BUSY")
        for key in [k for k, v in candidates.items() if v["role_id"] == role_id]:
            candidates.pop(key, None)
        files = {k: v for k, v in files.items() if k not in LOCAL_FILES}
        result = {"discarded": True, "session_id": session["session_id"] if session else None, "operation_id": operation, "replayed": False}
        _commit(registry, role_id, files, completed=_completed(_operation(registry, role_id, operation, "generation.discard", request_hash), result))
        return result


def _decoded_image(value):
    """PNG/JPEG/WebP, <= 5 MB, signature-checked like role asset uploads (B5 §78)."""
    if value is None:
        return None
    try:
        image = base64.b64decode(value.data, validate=True)
    except (binascii.Error, ValueError):
        raise role_error(422, "INVALID_INPUT", field="image") from None
    if len(image) > MAX_IMAGE_BYTES:
        raise role_error(413, "PAYLOAD_TOO_LARGE")
    from app.api.v1.routes.roles import _verify_image
    _verify_image(image, value.media_type)
    return image


# ---- generate ------------------------------------------------------------------

def _begin_generate(request, role_id, step, payload):
    registry = registry_for_request(request)
    if payload.instruction and len(payload.instruction) > MAX_INSTRUCTION:
        raise role_error(413, "PAYLOAD_TOO_LARGE")
    try:
        instruction = schema.text(payload.instruction or "", "instruction", MAX_INSTRUCTION, allow_empty=True)
    except schema.CandidateError:
        raise role_error(422, "INVALID_INPUT", field="instruction") from None
    if payload.image is not None and step != "appearance":
        raise role_error(422, "INVALID_INPUT", field="image")
    attached = _decoded_image(payload.image)
    draft = schema.check_draft(step, payload.draft) if payload.draft is not None else None
    if step == "people" and not instruction.strip() and not schema.draft_text(draft or {}).strip():
        # D14: 「AI 润色」 only tidies what the user wrote; with nothing written it has no input.
        raise role_error(422, "GENERATION_PEOPLE_INPUT_REQUIRED")
    request_hash = _hash("generation.generate", payload, step=step)
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(payload.operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return None, old
        record, files, session = _snapshot(registry, role_id)
        if not _ready(session, step):
            raise role_error(409, "GENERATION_STEP_NOT_READY")
        if payload.depends_on != _revisions(session, schema.DEPENDS[step]):
            raise role_error(409, "GENERATION_INPUT_CONFLICT")
        _candidates, busy = _state(request.app)
        if role_id in busy["generate"]:
            raise role_error(409, "GENERATION_BUSY")
        deps, _all = _normalized_deps(session, step)
        # D11: every accepted earlier step, not only the direct dependencies.
        earlier = {name: deepcopy(session["steps"][name]["content"]) for name in schema.STEPS[:schema.STEPS.index(step)]
                   if name not in deps and session["steps"].get(name, {}).get("status") == "accepted"
                   and session["steps"][name].get("content") is not None}
        image = None
        source_image = None
        if attached is not None:
            # D7: this generation's own image; the session source stays unchanged.
            image = (payload.image.media_type, base64.b64encode(attached).decode("ascii"))
            source_image = digest(attached.hex())
        elif step == "appearance" and session["source"].get("image"):
            raw = files.get(IMAGE_FILE)
            if raw is None or digest(raw.hex()) != session["source"]["image"]:
                raise role_error(409, "GENERATION_INPUT_CONFLICT")
            image = (session["source"]["image_media_type"], base64.b64encode(raw).decode("ascii"))
        index = schema.STEPS.index(step) + 1
        reference = session.get("existing_reference")
        messages = prompts.messages(step, index, record=record, source=session["source"], accepted=deps,
                                    instruction=instruction, image=image,
                                    reference=reference if isinstance(reference, dict) else None,
                                    earlier=earlier, draft=draft)
        op = {**_operation(registry, role_id, operation, "generation.generate", request_hash), "status": "in_progress"}
        with registry.runtime.store.transaction() as tx:
            ops.put(tx, op)
        busy["generate"].add(role_id)
        try:
            ops.receipt(registry, op)
        except (OSError, HTTPException):
            busy["generate"].discard(role_id)
            _fail(registry, op, role_error(409, "GENERATION_INTERRUPTED"))
            raise role_error(409, "GENERATION_INTERRUPTED") from None
        attempt = len(_live_candidates(request.app, role_id, session["session_id"]).get(step, ())) + 1
        return {"op": op, "session_id": session["session_id"], "depends_on": dict(payload.depends_on), "attempt": attempt,
                "deps": deps, "messages": messages, "image": image is not None, "source_image": source_image,
                # Names the user typed into the draft are theirs, not invented by the model.
                "user_input": _user_input(session, "\n".join([instruction, schema.draft_text(draft or {})])),
                "instruction": instruction}, None


def _finish_generate(request, role_id, step, context, content, provider):
    registry = registry_for_request(request)
    schema.validate(step, content, context["deps"])
    if step == "people":
        field = schema.invented_people(content, context["user_input"])
        if field:
            raise role_error(422, "GENERATION_PERSON_INVENTED", issues=[schema.issue("people", field, "GENERATION_PERSON_INVENTED")])
    with PACKAGE_FILE_LOCK:
        _record, _files, session = _snapshot(registry, role_id)
        if session["session_id"] != context["session_id"] or context["depends_on"] != _revisions(session, schema.DEPENDS[step]):
            raise role_error(409, "GENERATION_INPUT_CONFLICT")
        candidates, _busy = _state(request.app)
        # 再抽一次 adds a candidate; beyond CANDIDATE_HISTORY the oldest pending one is dropped (D5).
        # Adopted content lives in generation.json and never counts here.
        live = _live_candidates(request.app, role_id, session["session_id"]).get(step, [])
        for stale in live[CANDIDATE_HISTORY - 1:]:
            candidates.pop(stale["candidate_id"], None)
        sequence = getattr(request.app.state, "generation_candidate_sequence", 0) + 1
        request.app.state.generation_candidate_sequence = sequence
        row = {"candidate_id": secrets.token_hex(16), "role_id": role_id, "session_id": session["session_id"],
               "sequence": sequence,
               "step": step, "content": content, "depends_on": context["depends_on"],
               "prompt_version": prompts.PROMPT_VERSION, "schema_version": prompts.SCHEMA_VERSION,
               "exemplar_version": prompts.EXEMPLAR_VERSION, "provider_id": provider.provider_id,
               "model": provider.model, "expires": time.time() + CANDIDATE_TTL, "input_text": context["user_input"]}
        if context.get("source_image"):
            row["source_image"] = context["source_image"]
        candidates[row["candidate_id"]] = row
        result = {**_candidate_view(row), "operation_id": context["op"]["operation_id"], "replayed": False}
        completed = _completed(context["op"], result)
        with registry.runtime.store.transaction() as tx:
            ops.put(tx, completed)
        ops.receipt(registry, completed)
        return result


async def generate(request, role_id, step, payload):
    from app.notebook_ai import structured
    context, old = await run_in_threadpool(_begin_generate, request, role_id, step, payload)
    if old is not None:
        response = envelope(request, old)
        return JSONResponse(response, status_code=202) if old.get("status") == "in_progress" else response

    async def work():
        try:
            try:
                result, provider = await structured(
                    request, context["messages"],
                    max_request_bytes=MAX_IMAGE_REQUEST_BYTES if context["image"] else None,
                    max_output_tokens=4096 if step == "tone" else None,
                    retry_truncated=step == "tone")
            except HTTPException as exc:
                status = exc.detail.get("upstream_status") if isinstance(exc.detail, dict) else None
                if context["image"] and isinstance(status, int) and status in {400, 413, 415, 422}:
                    from app.stickers import record_image_input
                    await run_in_threadpool(record_image_input, request.app, False)  # N11 tagging capability
                    raise role_error(422, "GENERATION_IMAGE_UNSUPPORTED") from None
                raise
            if context["image"]:
                from app.stickers import record_image_input
                await run_in_threadpool(record_image_input, request.app, True)
            if not isinstance(result, dict):
                raise role_error(502, "AI_OUTPUT_INVALID")
            return await run_in_threadpool(_finish_generate, request, role_id, step, context, result, provider)
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(_fail_request, request, context["op"], exc)
                if isinstance(exc, Exception):
                    from app.role_ai import CANDIDATE_REJECT_CODES, active_provider_id, log_ai_failure
                    code = exc.detail.get("code") if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else None
                    log_ai_failure("generation_candidate_rejected" if code in CANDIDATE_REJECT_CODES else "generation_failed",
                                   exc, step=step, attempt=context.get("attempt"),
                                   provider_id=await run_in_threadpool(active_provider_id, request.app))
            raise
        finally:
            _state(request.app)[1]["generate"].discard(role_id)
    return envelope(request, await _with_disconnect(request, work))


# ---- accept / keep ---------------------------------------------------------------

def accept(request, role_id, step, payload):
    registry = registry_for_request(request)
    request_hash = _hash("generation.accept", payload, step=step)
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(payload.operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return old
        record, files, session = _snapshot(registry, role_id)
        if not _ready(session, step):
            raise role_error(409, "GENERATION_STEP_NOT_READY")
        current = session["steps"].get(step) or {"status": "empty", "revision": 0}
        if payload.expected_revision != current["revision"]:
            raise role_error(409, "GENERATION_REVISION_CONFLICT")
        candidates, busy = _state(request.app)
        if role_id in busy["apply"]:
            raise role_error(409, "GENERATION_BUSY")
        depends_on = _revisions(session, schema.DEPENDS[step])
        candidate = None
        if payload.candidate_id is not None:
            candidate = candidates.get(payload.candidate_id)
            if (candidate is None or candidate["expires"] <= time.time() or candidate["role_id"] != role_id
                    or candidate["session_id"] != session["session_id"] or candidate["step"] != step):
                raise role_error(410, "GENERATION_CANDIDATE_EXPIRED")
            if candidate["depends_on"] != depends_on:
                raise role_error(409, "GENERATION_INPUT_CONFLICT")
            content = payload.content if payload.content is not None else candidate["content"]
            origin = "llm" if content == candidate["content"] else "user_edited"
        elif payload.content is not None:
            content, origin = payload.content, "user"
        else:
            raise role_error(422, "INVALID_INPUT", field="content")
        deps, _all = _normalized_deps(session, step)
        schema.validate(step, content, deps)
        if step == "people" and origin == "llm":
            field = schema.invented_people(content, candidate["input_text"])
            if field:
                raise role_error(422, "GENERATION_PERSON_INVENTED", issues=[schema.issue("people", field, "GENERATION_PERSON_INVENTED")])
        session = deepcopy(session)
        revision = current["revision"] + 1
        row = {"status": "accepted", "revision": revision, "origin": origin, "content": deepcopy(content),
               "depends_on": depends_on, "prompt_version": candidate["prompt_version"] if candidate else None,
               "provider_id": candidate["provider_id"] if candidate else None,
               "model": candidate["model"] if candidate else None, "accepted_at": _now()}
        if candidate is not None and candidate.get("source_image"):
            row["source_image"] = candidate["source_image"]  # D7
        if step == "people":
            row["input_text"] = candidate["input_text"] if candidate else _user_input(session)
        session["steps"][step] = row
        stale = []
        for name in schema.STEPS:
            other = session["steps"].get(name)
            if other and other["status"] == "accepted" and step in other.get("depends_on", {}) and other["depends_on"][step] != revision:
                other["status"] = "stale"
                stale.append(name)
        session["revision"] += 1
        session["updated_at"] = _now()
        accepted_ids = (candidate["candidate_id"],) if candidate is not None else ()
        result = {**session_view(request.app, record, session, exclude_candidates=accepted_ids),
                  "accepted_step": step, "origin": origin,
                  "stale_steps": stale, "saved": True, "runtime_files_changed": False,
                  "operation_id": operation, "replayed": False}
        # The view excludes the adopted candidate before it is consumed; replays must not show it.
        _commit(registry, role_id, {**files, SESSION_FILE: encode(session)},
                completed=_completed(_operation(registry, role_id, operation, "generation.accept", request_hash), result))
        if candidate is not None:
            candidates.pop(candidate["candidate_id"], None)
        return result


def keep(request, role_id, step, payload):
    registry = registry_for_request(request)
    request_hash = _hash("generation.keep", payload, step=step)
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(payload.operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return old
        record, files, session = _snapshot(registry, role_id)
        current = session["steps"].get(step)
        if not current or current["status"] != "stale" or current["revision"] != payload.expected_revision:
            raise role_error(409, "GENERATION_REVISION_CONFLICT")
        if not _ready(session, step):
            raise role_error(409, "GENERATION_STEP_NOT_READY")
        deps, _all = _normalized_deps(session, step)
        # Keeping old content must still close against the new upstream.
        schema.validate(step, current["content"], deps)
        session = deepcopy(session)
        session["steps"][step].update(status="accepted", depends_on=_revisions(session, schema.DEPENDS[step]), kept_at=_now())
        session["revision"] += 1
        session["updated_at"] = _now()
        result = {**session_view(request.app, record, session), "kept_step": step, "saved": True,
                  "operation_id": operation, "replayed": False}
        _commit(registry, role_id, {**files, SESSION_FILE: encode(session)},
                completed=_completed(_operation(registry, role_id, operation, "generation.keep", request_hash), result))
        return result


# ---- assemble / apply ------------------------------------------------------------

def assemble(request, role_id, payload):
    registry = registry_for_request(request)
    with PACKAGE_FILE_LOCK:
        record, files, session = _snapshot(registry, role_id)
        _candidates, busy = _state(request.app)
        if role_id in busy["apply"]:
            raise role_error(409, "GENERATION_BUSY")
        busy["apply"].add(role_id)
    try:
        result, _files = assembly.preview(registry, record, files, session, payload.scheduling_flags)
        return {**result, "session_revision": session["revision"], "saved": False}
    finally:
        busy["apply"].discard(role_id)


def _begin_apply(request, role_id, payload):
    registry = registry_for_request(request)
    request_hash = _hash("generation.apply", payload)
    with PACKAGE_FILE_LOCK:
        accessible_record(registry, role_id)
        operation = str(UUID(payload.operation_id))
        old = _lookup(registry, role_id, operation, request_hash)
        if old is not None:
            return None, old
        record, files, session = _snapshot(registry, role_id)
        _candidates, busy = _state(request.app)
        if role_id in busy["apply"]:
            raise role_error(409, "GENERATION_BUSY")
        with registry.runtime.store.transaction() as tx:
            for row in tx.execute("SELECT payload_json FROM notebook_operations WHERE role_id=?", (role_id,)):
                if json.loads(row[0])["status"] == "in_progress":
                    raise role_error(409, "GENERATION_BUSY")
        op = {**_operation(registry, role_id, operation, "generation.apply", request_hash), "status": "in_progress"}
        with registry.runtime.store.transaction() as tx:
            ops.put(tx, op)
        busy["apply"].add(role_id)
        try:
            ops.receipt(registry, op)
        except (OSError, HTTPException):
            busy["apply"].discard(role_id)
            _fail(registry, op, role_error(409, "GENERATION_INTERRUPTED"))
            raise role_error(409, "GENERATION_INTERRUPTED") from None
        return {"op": op, "record": record, "files": files, "session": session}, None


def _validate_apply(request, role_id, payload, context):
    registry = registry_for_request(request)
    preview, files = assembly.preview(registry, context["record"], context["files"], context["session"], payload.scheduling_flags)
    if preview["preview_revision"] != payload.preview_revision:
        raise role_error(409, "GENERATION_REVISION_CONFLICT")
    return preview, files


def _commit_apply(request, role_id, payload, context, preview, files):
    registry = registry_for_request(request)
    desktop = desktop_for(request)
    operation = context["op"]
    with PACKAGE_FILE_LOCK, desktop.lock:
        record, current, session = _snapshot(registry, role_id)
        if session["revision"] != context["session"]["revision"] or current != context["files"]:
            raise role_error(409, "GENERATION_REVISION_CONFLICT")
        if ops.read_state(registry)["generation"] != operation["generation"]:
            raise role_error(409, "NOTEBOOK_OPERATION_STATE_DIVERGED")
        from app.api.v1.routes.roles import _asset_png
        if _asset_png(registry.runtime, role_id, "avatar") is None:
            raise assembly.failure([schema.issue("assembly", "avatar", "AVATAR_REQUIRED", "assets/avatar.png")])
        runtime_changed = [name for name in sorted(set(files) | set(current))
                           if name not in {"notebook.json", "manifest.json", *LOCAL_FILES} and files.get(name) != current.get(name)]
        session = deepcopy(session)
        session["last_applied"] = {"preview_revision": payload.preview_revision, "operation_id": operation["operation_id"], "applied_at": _now()}
        files = {**files, SESSION_FILE: encode(session)}
        revision = source_revision(files, record)
        notebook = json.loads(files["notebook.json"])

        def completed(pending):
            result = {"status": "completed", "saved": True, "runtime_applied": False,
                      "requires_restart": bool(runtime_changed and record["status"] == "active"),
                      "pending_revision": pending["revision"] if pending else None,
                      "changed_files": runtime_changed, "preview_revision": payload.preview_revision,
                      "source_revision": revision, "notebook_version": digest(notebook),
                      "defaults_used": preview["defaults_used"], "operation_id": operation["operation_id"],
                      "replayed": False, "unchanged": not runtime_changed}
            return _completed(operation, result, revision)

        holder = {}

        def capture(pending):
            holder["record"] = completed(pending)
            return holder["record"]
        _commit(registry, role_id, files, completed=capture, desktop=desktop, runtime_changed=bool(runtime_changed))
        return holder["record"]["result"]


async def apply(request, role_id, payload):
    context, old = await run_in_threadpool(_begin_apply, request, role_id, payload)
    if old is not None:
        response = envelope(request, old)
        return JSONResponse(response, status_code=202) if old.get("status") == "in_progress" else response

    async def work():
        try:
            preview, files = await run_in_threadpool(_validate_apply, request, role_id, payload, context)
            task = asyncio.create_task(run_in_threadpool(_commit_apply, request, role_id, payload, context, preview, files))
            try:
                with anyio.CancelScope(shield=True):
                    return await asyncio.shield(task)
            except asyncio.CancelledError:
                with anyio.CancelScope(shield=True):
                    return await task
        except BaseException as exc:
            with anyio.CancelScope(shield=True):
                await run_in_threadpool(_fail_request, request, context["op"], exc)
            raise
        finally:
            _state(request.app)[1]["apply"].discard(role_id)
    return envelope(request, await _with_disconnect(request, work))


# ---- routes -------------------------------------------------------------------------

@router.post("/{role_id}/generation", status_code=201)
async def create_generation(role_id: str, payload: GenerationCreate, request: Request):
    return envelope(request, await run_in_threadpool(create, request, role_id, payload))


@router.get("/{role_id}/generation")
async def get_generation(role_id: str, request: Request):
    return envelope(request, await run_in_threadpool(read, request, role_id))


@router.delete("/{role_id}/generation")
async def delete_generation(role_id: str, request: Request,
                            operation_id: str = Query(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")):
    return envelope(request, await run_in_threadpool(discard, request, role_id, operation_id))


def _step(step):
    if step not in schema.STEPS:
        raise role_error(404, "NOT_FOUND")
    return step


@router.post("/{role_id}/generation/steps/{step}/generate")
async def generate_step(role_id: str, step: str, payload: GenerationGenerate, request: Request):
    return await generate(request, role_id, _step(step), payload)


@router.post("/{role_id}/generation/steps/{step}/accept")
async def accept_step(role_id: str, step: str, payload: GenerationAccept, request: Request):
    return envelope(request, await run_in_threadpool(accept, request, role_id, _step(step), payload))


@router.post("/{role_id}/generation/steps/{step}/keep")
async def keep_step(role_id: str, step: str, payload: GenerationKeep, request: Request):
    return envelope(request, await run_in_threadpool(keep, request, role_id, _step(step), payload))


@router.post("/{role_id}/generation/assemble")
async def assemble_generation(role_id: str, payload: GenerationAssemble, request: Request):
    return envelope(request, await run_in_threadpool(assemble, request, role_id, payload))


@router.post("/{role_id}/generation/apply")
async def apply_generation(role_id: str, payload: GenerationApply, request: Request):
    return await apply(request, role_id, payload)
