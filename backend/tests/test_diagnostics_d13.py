"""D13 (v1.1.3): every Core audit action has a name; AI failures leave shape-only runtime logs."""
from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import httpx

import stella
from app.api.v1.routes.diagnostics import ACTIONS, safe_log
from test_role_generation import CONTENT, accept_user, generate, start, upstream
from test_role_ai_stream import AsyncChunks, activate, asgi_request, events
from test_role_drafts import avatar, create
from app.role_notebook import CHAPTERS
from test_role_notebook import env, get, save  # noqa: F401 (fixture reuse)


def core_audit_actions() -> set[str]:
    """Literal action names Core passes to store.audit / _audit_tx / record_diagnostic."""
    found = set()
    for path in Path(stella.__file__).resolve().parent.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"audit", "_audit_tx", "record_diagnostic"}):
                names = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
                if names and names[0].replace("_", "").isalpha() and names[0] != "runtime":
                    found.add(names[0])
    return found


def test_every_core_audit_action_has_a_name_and_only_unknown_ones_are_hidden():
    missing = core_audit_actions() - ACTIONS
    assert not missing, sorted(missing)
    for action in sorted(ACTIONS):
        assert safe_log({"audit_id": 1, "occurred_at": "2026-11-25T00:00:00Z", "action": action, "detail": {}})["action"] == action
    assert safe_log({"audit_id": 1, "occurred_at": "2026-11-25T00:00:00Z", "action": "something_new", "detail": {}})["action"] == "redacted"


def test_new_detail_fields_pass_only_in_their_safe_shape():
    detail = safe_log({"audit_id": 1, "occurred_at": "2026-11-25T00:00:00Z", "action": "world_day_plan_committed",
                       "detail": {"entry_count": 4, "plan_revision": 2, "source": "model", "role_id": "shiroha",
                                  "reason_code": "PROVIDER_TIMEOUT", "error_type": "TimeoutError",
                                  "from": "acquaintance", "to": "close", "closeness": 0.62,
                                  "subject_entity_id": "wxid_private", "scope_id": "private-wxid",
                                  "source_memory_ids": ["m1"], "error": "private text"}})["detail"]
    assert detail == {"entry_count": 4, "plan_revision": 2, "source": "model", "role_id": "shiroha",
                      "reason_code": "PROVIDER_TIMEOUT", "error_type": "TimeoutError",
                      "from": "acquaintance", "to": "close", "closeness": 0.62}
    hostile = safe_log({"audit_id": 1, "occurred_at": "2026-11-25T00:00:00Z", "action": "tier_transition",
                        "detail": {"from": "<b>", "reason_code": "lower case words", "role_id": "../x", "status": "anything"}})
    assert hostile["detail"] == {}


def runtime_items(app, event):
    return [item for item in app.state.runtime_log_buffer.snapshot() if item["message"] == event]


def test_generation_rejection_and_failure_are_logged_without_content(env):  # noqa: F811
    _runtime, app, client = env
    create(client); avatar(client); activate(app)
    calls = []
    canary = "候选里的私密原文"
    bad = {**CONTENT["festivals"], "special_periods": [{"name": canary, "calendar": {"start": {"month": 13, "day": 1},
                                                                              "end": {"month": 2, "day": 1}},
                                                         "day_kind": "holiday", "activities": []}]}
    upstream(app, calls, overrides={"festivals": bad})
    start(client)
    for step in ("appearance", "personality", "history", "places", "rhythm"):
        accept_user(client, step)
    first = len(runtime_items(app, "generation_candidate_rejected"))
    rejected = generate(client, "festivals", instruction="用户写的补充要求")
    assert rejected.status_code == 422, rejected.text
    item = runtime_items(app, "generation_candidate_rejected")[first]
    assert item["detail"]["step"] == "festivals" and item["detail"]["attempt"] == 1
    assert item["detail"]["error_code"] == "GENERATION_CANDIDATE_INVALID"
    assert item["detail"]["field"].startswith("special_periods[0]")
    assert item["detail"]["provider_id"] == "ai-one"
    upstream(app, calls, status=503)
    failed = generate(client, "festivals")
    assert failed.status_code == 502
    detail = runtime_items(app, "generation_failed")[-1]["detail"]
    assert detail["step"] == "festivals" and detail["error_code"] == "UPSTREAM_SERVER_ERROR"
    text = json.dumps(app.state.runtime_log_buffer.snapshot(), ensure_ascii=False)
    assert canary not in text and "用户写的补充要求" not in text and "secret upstream text" not in text


def test_notebook_ai_failure_is_logged(env):  # noqa: F811
    _runtime, app, client = env
    create(client); activate(app)
    save(client, dict.fromkeys(CHAPTERS, "素材"))
    current = get(client)
    payload = {k: current[k] for k in ("notebook_version", "source_revision")} | {
        "role_id": "wizard", "role_name": "x", "target_field": "notebook.identity", "existing_text": "用户草稿原文",
        "mode": "polish", "stream": True}
    stream = AsyncChunks([b"data: {\"choices\":[{\"delta\":{\"content\":\"x\"},\"finish_reason\":\"length\"}]}\n\n"])
    app.state.role_ai_transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream))
    _status, raw = asyncio.run(asgi_request(app, payload))
    assert events(raw)[-1][1]["error"]["code"] == "UPSTREAM_OUTPUT_TRUNCATED"
    detail = runtime_items(app, "notebook_ai_failed")[-1]["detail"]
    assert detail["step"] == "identity" and detail["error_code"] == "UPSTREAM_OUTPUT_TRUNCATED"
    assert "用户草稿原文" not in json.dumps(app.state.runtime_log_buffer.snapshot(), ensure_ascii=False)


def test_contract_lists_exactly_the_whitelisted_actions():
    text = (Path(__file__).resolve().parents[2] / "docs/DIAGNOSTICS-LOGS-CONTRACT.md").read_text(encoding="utf-8")
    block = text.split("<!-- audit-actions:start -->", 1)[1].split("<!-- audit-actions:end -->", 1)[0]
    assert {line.strip("- `") for line in block.splitlines() if line.startswith("- `")} == set(ACTIONS)
