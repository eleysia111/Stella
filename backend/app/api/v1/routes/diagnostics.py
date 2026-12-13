from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from app.api.v1.routes.status import database_health
from app.desktop import envelope, runtime_for, timestamp
from app.runtime_logs import RuntimeLogBuffer, SHANGHAI_TZ, install_runtime_log_capture
from app.diagnostic_index import MAX_PUBLIC_ID, index_for
from app.schemas import Input

router = APIRouter(prefix="/diagnostics", tags=["diagnostics"])
STREAM_HEARTBEAT_SECONDS = 15.0
STREAM_POLL_SECONDS = 1.0
STREAM_BATCH_SIZE = 50
STREAM_INITIAL_SIZE = 20
MAX_SQLITE_INTEGER = (1 << 63) - 1

# 只导出已知动作及固定类型字段；subject_id 和任意 detail 字符串可能包含正文、路径或 token。
# D13（v1.1.3）：补齐 Core 写入审计的全部动作（store.audit 与 runtime.record_diagnostic），
# 只有真正不认识的动作才显示为 redacted。字段仍按下面的全局白名单逐个放行。
ACTIONS = frozenset({
    # v1.0
    "memory_search", "memory_upsert", "memory_tombstone", "memory_invalidate",
    "event_commit", "memory_extraction", "memory_extraction_failed",
    "belief_extraction", "belief_extraction_failed", "inbound_processing_failed",
    "inbound_turn_observed", "inbound_turn_flushed", "inbound_turn_superseded",
    "vector_index_rebuild", "embedding_index_rebuild", "capability_not_ready",
    # 记忆：整理、晋升、保留
    "memory_consolidate", "memory_consolidated", "memory_cluster_consolidated", "memory_duplicate",
    "memory_supersede", "fact_upsert", "belief_update", "extraction_accept",
    "consolidation_job_enqueued", "consolidation_job_claimed", "consolidation_job_deferred",
    "consolidation_job_finished", "extraction_job_enqueued", "extraction_job_claimed",
    "extraction_job_finished", "extraction_jobs_recovered", "memory_promotion_jobs_enqueued",
    "memory_promotion_job_claimed", "memory_promotion_job_completed", "memory_promotion_retry_scheduled",
    "memory_retention_evaluated", "vector_index_rebuild_failed",
    # 约定、关系、情绪
    "commitment_upsert", "commitment_proposed", "commitment_rejected", "commitment_transition",
    "relationship_evidence", "relationship_projection", "relationship_projection_failed",
    "relationship_interaction", "relationship_interaction_failed",
    "relationship_decay_failed", "tier_state_evaluated", "tier_transition",
    "emotion_transition", "emotion_transition_failed", "emotion_schema_migrated",
    "mood_role_daily", "mood_world_event", "mood_response_accounting_failed",
    # 日程
    "world_day_plan_upsert", "world_day_plan_committed", "world_day_generation_started",
    "world_day_generation_failed", "world_day_generation_recovered",
    # 主动消息
    "proactive_mood_delivery", "proactive_share_discovery", "proactive_share_discovery_failed",
    "proactive_share_event_upsert", "proactive_share_candidates_expired",
    "proactive_emotion_snapshot_failed", "proactive_memory_snapshot_failed",
    "proactive_relationship_decay_failed",
    # 入站与回复
    "inbound_turn_carried_to_history", "inbound_turn_partial_delivery", "inbound_group_not_mentioned",
    "inbound_queue_overflow", "inbound_stage_failed", "inbound_preparation_failed",
    "inbound_media_hydrate_failed", "conversation_worker_failed", "outbound_part_failed",
    "outbound_sticker_drawn",
    "persona_validation_retry", "persona_validation_rejected",
    "inbound_document_extracted", "inbound_document_extraction_failed", "inbound_document_deferred",
    "inbound_document_duplicate_deferred", "inbound_document_duplicate_suppressed",
    "inbound_document_fallback_queued", "inbound_document_fallback_suppressed",
    "inbound_document_late_recovery_suppressed", "inbound_document_recovery_ambiguous",
    "inbound_document_retry_recovered", "inbound_document_retry_recovered_after_queue",
    # 表情（N11）
    "sticker_sent",
    # D19（v1.1.5）：主动消息每次决定（同一原因每小时一条）
    "proactive_decision",
    # K30（v1.1.7）：结果不明的发送怎样核对的
    "wechat_send_reconciled",
    # K32（v1.1.7）：同一条消息重放时文字变了，保留第一条源事件（Core）
    "source_event_replayed",
    # K34（v1.1.8，D24）：私聊回复读不出这个人在群里说的话，照常回复（Core）
    "context_group_remarks_unavailable",
    # K37（v1.1.9）：微故事生成结果与失败原因、补生成（Core）
    "memory_episode_narrative", "memory_narrative_backfill",
    # K47（v1.2）：供应商连续 3 次 401/403，回填暂停（Core）
    "memory_narrative_backfill_paused",
    # K39（v1.1.9，D26）：私聊自然收尾：没回、简短收尾、收尾被改判（Core）
    "reply_skipped_natural_end", "reply_closure_linger", "reply_closure_overridden",
    # K49（v1.2，D27）：念头池：写进、写想法失败、分享出去、过期、网址清洗（Core）
    "thought_pool_added", "thought_generation_failed", "thought_shared", "thought_pool_expired",
    "thought_url_cleaned", "thought_url_unresolved",
})
NUMERIC_FIELDS = frozenset({"scope_count", "candidate_count", "returned_count", "duration_ms", "count",
                            "stored_count", "attempts", "generation", "queue_size", "source_count",
                            # D13
                            "entry_count", "plan_revision", "result_count", "evaluated", "newly_dormant",
                            "skipped_same_day", "problem_count", "pending_count", "evidence_count",
                            "file_count", "closeness", "mood", "delta", "grace_seconds",
                            # D19 proactive_decision
                            "quota", "sent_today",
                            # K30 wechat_send_reconciled
                            "similarity",
                            # K37 memory_episode_narrative
                            "timeout_seconds",
                            # K47 memory_narrative_backfill_paused
                            "consecutive",
                            # K49 thought_url_cleaned
                            "removed_params", "kept_params"})
BOOL_FIELDS = frozenset({"fallback_used", "truncated", "recovered"})
_JOB_STATUSES = {"ready", "degraded", "failed", "empty", "committed", "accepted", "completed", "done",
                 "pending", "running", "deferred", "proposed", "at_risk", "cancelled", "fulfilled",
                 "expired", "rejected", "skipped"}
# K37: micro-story outcomes (B3) plus the backfill's 429 pause; K47: its 401/403 pause.
_NARRATIVE_STATUSES = {"generated", "provider_unavailable", "provider_error", "timeout", "busy", "invalid",
                       "rate_limited", "paused"}
_CLOSURE_RESULTS = {"continue", "linger", "close"}
_TIERS = {"stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance"}
# K49 thought_url_unresolved: a short link never expanded, or not a web address at all.
_THOUGHT_URL_STATUSES = {"short_link", "invalid_url"}
ENUM_FIELDS = {"route_mode": {"hybrid_vector", "structured_fallback"},
               "status": _JOB_STATUSES | _NARRATIVE_STATUSES | _THOUGHT_URL_STATUSES,
               "job_status": _JOB_STATUSES,
               "layer": {"event", "episodic", "semantic", "procedural", "core_profile", "session", "belief"},
               "lifecycle": {"active", "candidate", "consolidated", "tombstoned"},
               # D13
               "kind": {"memory", "belief", "day", "commitment_reschedule", "user_regenerate",
                        "llm_micro_story_v1", "unavailable"},  # K37 memory_episode_narrative
               "source": {"seed", "seed_fallback", "model", "world_and_feed", "document_fallback", "media_prepare",
                          "user_shared", "bilibili"},  # K49: where a thought came from
               "rule": {"allowlist", "denylist"}, "via": {"proactive", "asked"},  # K49
               # K39 (D26): reply_closure_overridden reuses from / to for closure results.
               "tier": _TIERS, "pending_tier": _TIERS, "from": _TIERS | _CLOSURE_RESULTS,
               "to": _TIERS | _CLOSURE_RESULTS,
               "guard": {"G1", "G2", "G3", "G4", "G5", "G6"}, "decided_by": {"model"},
               "delivery_mode": {"paste_gif", "image", "native_emoji"},
               # D19 proactive_decision
               "action": {"suppress", "defer", "sent", "allow", "failed"},  # K31: failed
               # N12 §5 (K19d): a sent proactive message carried a companion drawing, or it failed.
               "drawn": {"drawn", "failed"},
               # K30 wechat_send_reconciled
               "outcome": {"landed", "not_sent", "held"},
               "last_step": {"prepare", "activate", "search", "open_chat", "paste", "readback"},
               "sub_reason": {"content_mismatch", "chat_title_mismatch", "readback_unavailable", "enter_unknown",
                              "media_not_submitted"},
               # K46b wechat_send_reconciled: image / sticker sends and where the input box came from.
               "media": {"image", "sticker"}, "box": {"uia", "pixel"}}
# D13: identifiers that are code, never user text (exception class names, fixed reason codes).
PATTERN_FIELDS = {"error_type": re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}"),
                  # K23: Core failure codes are lower-case (llm_response_empty); still code only.
                  "error_code": re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}"),
                  # D19 proactive_decision: scheduler reason code, next time, target hash.
                  "reason": re.compile(r"[a-z][a-z0-9_]{0,63}"),
                  # K37 memory_narrative_backfill: when the 429 pause ends.
                  "retry_at": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"),
                  "next_at": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"),
                  "target": re.compile(r"[0-9a-f]{12}"),
                  # K27: the Stella function that raised (module.function), never data.
                  "error_site": re.compile(r"[a-z_][a-z0-9_.]{0,95}"),
                  # K30 wechat_send_reconciled: the K27 step code.
                  "step": re.compile(r"[a-z][a-z0-9_]{0,47}"),
                  "reason_code": re.compile(r"[A-Z][A-Z0-9_]{0,63}"),
                  "role_id": re.compile(r"[a-z0-9_-]{1,64}"),
                  # K49: a host name only (thought_url_cleaned / _unresolved), never a path or query.
                  "host": re.compile(r"[a-z0-9.-]{1,253}"),
                  "day_key": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"),
                  "day": re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")}


class DiagnosticRun(Input):
    checks: list[Literal["database", "runtime"]] = Field(default=["database", "runtime"], min_length=1, max_length=2)


def safe_log(row):
    occurred = None
    try:
        parsed = datetime.fromisoformat(str(row.get("occurred_at", "")).replace("Z", "+00:00"))
        occurred = parsed.astimezone(SHANGHAI_TZ).isoformat() if parsed.tzinfo and parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        pass
    raw_detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
    detail = {}
    for key, value in raw_detail.items():
        if key in NUMERIC_FIELDS and type(value) in (int, float):
            import math
            if math.isfinite(value):
                detail[key] = value
        elif key in BOOL_FIELDS and type(value) is bool:
            detail[key] = value
        elif key in ENUM_FIELDS and isinstance(value, str) and value in ENUM_FIELDS[key]:
            detail[key] = value
        elif key in PATTERN_FIELDS and isinstance(value, str) and PATTERN_FIELDS[key].fullmatch(value):
            detail[key] = value
    return {"id": row.get("audit_id") if type(row.get("audit_id")) is int else None,
            "occurredAt": occurred, "action": row.get("action") if row.get("action") in ACTIONS else "redacted",
            "detail": detail}


def _timestamp_value(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None and parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def invalid_field(field: str):
    return HTTPException(422, detail={"code": "INVALID_INPUT", "field": field})


def parse_time_filter(value: str | None, field: str = "from") -> datetime | None:
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value):
        raise invalid_field(field)
    parsed = _timestamp_value(value)
    if parsed is None:
        raise invalid_field(field)
    return parsed


def _time_range(from_, to):
    start, end = parse_time_filter(from_, "from"), parse_time_filter(to, "to")
    if start is not None and end is not None and start > end:
        raise invalid_field("from")
    return start, end


def parse_levels(values: list[str] | None, source: str | None) -> list[str] | None:
    if not values or values == [""]:
        return None
    levels = [part.strip() for value in values for part in value.split(",")]
    if not levels or any(level not in {"debug", "info", "warn", "error"} for level in levels):
        raise invalid_field("level")
    if source == "audit":
        raise invalid_field("level")
    return list(dict.fromkeys(levels))


def _audit_item(row) -> dict:
    try:
        detail = json.loads(row[3])
    except (TypeError, ValueError):
        detail = {}
    safe = safe_log({"audit_id": row[0], "occurred_at": row[1], "action": row[2], "detail": detail})
    return {
        "id": safe["id"], "stream": "audit", "occurred_at": safe["occurredAt"],
        "source": "audit", "level": "info", "action": safe["action"],
        "message": safe["action"], "detail": safe["detail"],
    }


def _matches(item: dict, *, source=None, levels=None, q=None, from_at=None, to_at=None) -> bool:
    if source not in (None, "all") and item["stream"] != source:
        return False
    if levels and (item["stream"] != "runtime" or item["level"] not in levels):
        return False
    occurred = _timestamp_value(item.get("occurred_at"))
    if occurred is None:
        return False
    if from_at is not None and occurred < from_at:
        return False
    if to_at is not None and occurred > to_at:
        return False
    query = q.casefold().strip() if isinstance(q, str) else ""
    if query:
        searchable = " ".join((
            item.get("source", ""), item.get("level", ""), item.get("message", ""),
            item.get("action", ""), item.get("request_id", ""),
            json.dumps(item.get("detail", {}), ensure_ascii=False, sort_keys=True),
        )).casefold()
        if query not in searchable:
            return False
    return True


def diagnostic_logs(runtime, runtime_logs, limit, offset, *, source=None, levels=None, q=None,
                    from_at=None, to_at=None, before_id=None):
    index = index_for(runtime)
    with index.session():
        index.sync(runtime, runtime_logs, _audit_item)
        predicate = (lambda item: _matches(item, q=q, from_at=from_at, to_at=to_at)) if (
            (q and q.strip()) or from_at is not None or to_at is not None
        ) else None
        return index.page(limit, offset, predicate, before_id=before_id, source=source, levels=levels)


def parse_event_cursor(value: str | int | None) -> int | None:
    if value is None:
        return None
    if type(value) is int:
        cursor = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        cursor = int(value)
    else:
        raise ValueError("invalid_cursor")
    if not 0 <= cursor <= MAX_PUBLIC_ID:
        raise ValueError("cursor_out_of_range")
    return cursor


def _cursor(value, field):
    try:
        return parse_event_cursor(value)
    except ValueError:
        raise invalid_field(field) from None


def _sse_log(item: dict) -> str:
    payload = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    return f"id: {item['id']}\nevent: log\ndata: {payload}\n\n"


def _sse_gap(cursor: int, gap: dict) -> str:
    payload = json.dumps(gap, separators=(",", ":"))
    return f"id: {cursor}\nevent: gap\ndata: {payload}\n\n"


def _initial_stream_items(runtime, runtime_logs, source, limit, levels=None, q=None):
    index = index_for(runtime)
    with index.session():
        index.sync(runtime, runtime_logs, _audit_item)
        predicate = (lambda item: _matches(item, q=q)) if q and q.strip() else None
        page = index.page(limit, 0, predicate, source=source, levels=levels)
        return list(reversed(page["items"])), index.highwater


def _stream_batch(runtime, runtime_logs, cursor):
    index = index_for(runtime)
    with index.session():
        index.sync(runtime, runtime_logs, _audit_item)
        return index.after(cursor, STREAM_BATCH_SIZE)


def _preflight_stream(runtime, runtime_logs, cursor, source, levels, q):
    # Validate the first readable window as well as opening the index, before
    # StreamingResponse commits HTTP 200 (e.g. a damaged cached audit payload).
    if cursor is None:
        return _initial_stream_items(runtime, runtime_logs, source, STREAM_INITIAL_SIZE, levels, q)
    return _stream_batch(runtime, runtime_logs, cursor)


async def _log_stream(request: Request, runtime, cursor: str | int | None,
                      runtime_logs: RuntimeLogBuffer | None = None, *, source=None,
                      levels=None, q=None, prepared=None):
    if runtime_logs is None:
        app = getattr(request, "app", None)
        runtime_logs = getattr(getattr(app, "state", None), "runtime_log_buffer", None)
        if runtime_logs is None:
            runtime_logs = install_runtime_log_capture()
    cursor = _cursor(cursor, "after_id")
    last_heartbeat = time.monotonic()
    if cursor is None:
        selected, cursor = prepared if prepared is not None else await run_in_threadpool(
            _initial_stream_items, runtime, runtime_logs, source, STREAM_INITIAL_SIZE, levels, q,
        )
        prepared = None
        for item in selected:
            if await request.is_disconnected():
                return
            yield _sse_log(item)
        poll_immediately = False
    else:
        poll_immediately = True
    while True:
        if not poll_immediately:
            await asyncio.sleep(STREAM_POLL_SECONDS)
        poll_immediately = False
        if await request.is_disconnected():
            return
        emitted = False
        candidates = prepared if prepared is not None else await run_in_threadpool(
            _stream_batch, runtime, runtime_logs, cursor,
        )
        prepared = None
        for public_id, item, gap in candidates:
            # Consume every candidate, including a filtered-out one. A filter
            # cannot keep the reader trapped behind an unmatched 50-row batch.
            cursor = public_id
            if item is None:
                if (source not in (None, "all", gap["stream"]) or
                        (levels and gap["stream"] != "runtime")):
                    continue
                if await request.is_disconnected():
                    return
                yield _sse_gap(cursor, gap)
                emitted = True
            elif _matches(item, source=source, levels=levels, q=q):
                if await request.is_disconnected():
                    return
                yield _sse_log(item)
                emitted = True
        now = time.monotonic()
        if not emitted and now - last_heartbeat >= STREAM_HEARTBEAT_SECONDS:
            yield ": heartbeat\n\n"
            last_heartbeat = now


@router.post("/run")
async def run_diagnostics(payload: DiagnosticRun, request: Request):
    runtime = runtime_for(request)
    checks = []
    if "database" in payload.checks:
        status = await run_in_threadpool(database_health, runtime)
        checks.append({"key": "database", "label": "本地数据库", "status": status,
                       "message": "SQLite 查询可用" if status == "ok" else "SQLite 查询失败",
                       "suggestion": None if status == "ok" else "请检查本地数据库文件与目录权限，必要时从有效备份恢复。"})
    if "runtime" in payload.checks:
        checks.append({"key": "runtime", "label": "Core 运行时", "status": "ok",
                       "message": "Core 运行时已连接", "suggestion": None})
    return envelope(request, {"ran_at": timestamp(), "local_only": True, "checks": checks})


@router.get("/logs")
async def get_logs(request: Request, page: int = Query(1, ge=1, le=10000),
                   pageSize: int = Query(20, ge=1, le=100),
                   source: Literal["runtime", "audit"] | None = Query(None),
                   level: list[str] | None = Query(None),
                   q: str | None = Query(None, max_length=200),
                   before_id: str | None = Query(None, max_length=64)):
    levels = parse_levels(level, source)
    before = _cursor(before_id, "before_id")
    value = await run_in_threadpool(
        diagnostic_logs, runtime_for(request), request.app.state.runtime_log_buffer,
        pageSize, (page - 1) * pageSize, source=source, levels=levels, q=q, before_id=before,
    )
    return envelope(request, {**value, "page": page, "pageSize": pageSize})


@router.get("/logs/stream")
async def stream_logs(request: Request, after_id: str | None = Query(None, max_length=64),
                      source: Literal["runtime", "audit"] | None = Query(None),
                      level: list[str] | None = Query(None),
                      q: str | None = Query(None, max_length=200)):
    runtime = runtime_for(request)
    levels = parse_levels(level, source)
    if after_id is not None:
        cursor = _cursor(after_id, "after_id")
    else:
        cursor = _cursor(request.headers.get("Last-Event-ID"), "Last-Event-ID")
    # Fail before StreamingResponse sends HTTP 200, including sidecar failures.
    prepared = await run_in_threadpool(
        _preflight_stream, runtime, request.app.state.runtime_log_buffer, cursor, source, levels, q,
    )
    return StreamingResponse(
        _log_stream(request, runtime, cursor, request.app.state.runtime_log_buffer,
                    source=source, levels=levels, q=q, prepared=prepared),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/export")
async def export_logs(request: Request, format: Literal["json"] = "json",
                      limit: int = Query(1000, ge=1, le=1000), offset: int = Query(0, ge=0, le=1000000),
                      source: Literal["runtime", "audit", "all"] | None = Query(None),
                      from_: str | None = Query(None, alias="from", max_length=64),
                      to: str | None = Query(None, max_length=64)):
    from_at, to_at = _time_range(from_, to)
    value = await run_in_threadpool(
        diagnostic_logs, runtime_for(request), request.app.state.runtime_log_buffer,
        limit, offset, source=source, from_at=from_at, to_at=to_at,
    )
    return JSONResponse(envelope(request, value), headers={"Content-Disposition": 'attachment; filename="stella-diagnostics.json"'})
