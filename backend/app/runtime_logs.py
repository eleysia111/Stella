from __future__ import annotations

import contextvars
import ipaddress
import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

REQUEST_ID_CONTEXT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "stella_request_id", default=None
)

RUNTIME_LOG_CAPACITY = 10_000
SHANGHAI_TZ = timezone(timedelta(hours=8))
MAX_LOG_NUMBER = (1 << 63) - 1
_EVENT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,95}(?:_[A-Za-z0-9_.:-]+)+$")
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,127}$")
_SAFE_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_SAFE_ERROR = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,95}$")
_SAFE_CODE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,95}$")
_SENSITIVE_VALUE = re.compile(r"(?i)(?:sk-[a-z0-9_-]{12,}|(?:api[_-]?key|access[_-]?token|bearer)[=:])")
_ABSOLUTE_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|[/\\]{1,2})")
_SAFE_REQUEST_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SAFE_FIELD = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$.\[\]]{0,127}$")
_LINK_FETCH_STATUSES = frozenset({"ok", "timeout", "blocked_address", "too_large", "not_html", "http_error",
                                  "invalid_url", "needs_login"})
# K49: thought_url_unresolved adds "short_link" (a b23.tv link the reader never expanded).
# K50: bilibili_fetch adds the D27 §7 outcomes.
_STATUS_VALUES = _LINK_FETCH_STATUSES | {"short_link", "risk_control", "not_logged_in", "sign_failed",
                                         "invalid_response",
                                         # K59: video_input_test results.
                                         "passed", "failed", "inconclusive"}
_PAIR = re.compile(r"\b([a-z][a-z0-9_]*)=([^\s,]+)")

_TEXT_FIELDS = frozenset({
    "provider_id", "provider", "endpoint_host", "model", "error_type", "error_code",
    "finish_reason", "group", "capability", "state", "reason", "overall",
    "role_id", "day_key", "kind", "reason_code", "source", "content_type", "content_kind",
    "step", "field",
    # K30: how an unconfirmed send was settled; fixed codes only.
    "outcome", "last_step", "sub_reason",
    # K22a: first 8 hex digits of a received sticker's md5; never the URL or key.
    "md5_prefix",
    # K57: a received sticker's declared size as a band only (never the number).
    "declared_bytes",
    # N12: manual | companion. K54: auto | manual.
    "trigger",
    # K54: wechat_account_recheck — matched / mismatch / unavailable (never the wxid).
    "result",
    # D24: which v1.1.8 scope alias a caller still sends (fixed values only).
    "scope_alias",
    # K35: when a paused proactive check tries again (ISO time).
    "retry_at",
    # K50 (D27 §7): which Bilibili endpoint (a fixed code) and until when the source is paused.
    "endpoint", "paused_until",
    # D26: closure result codes (continue / linger / close, G1–G6, model).
    "from", "to", "guard", "decided_by",
    # K48: link_fetch — the host only (never the full address) and the fetch code.
    "host", "status",
    # K46b: which media a send was (image / sticker) and where its input box came from.
    "media", "box",
    # K49: how a link was cleaned (allowlist / denylist) and how a thought was given (proactive / asked).
    "rule", "via",
    # K58 (D28 §8): how much a Bilibili media request brought back, as a band only.
    "bytes_band",
    # K59 (D28 §8): how she watched a video (storyboard / videoshot / native / text_only), its
    # length band and whether it had sound, danmaku and a subtitle (yes / no).
    "mode", "duration_band", "audio", "danmaku", "subtitle",
    # K69 (D28 §11.5): whether it stopped while fetching or while watching.
    "phase",
})
_BYTES_BANDS = frozenset({"under_1mb", "1_to_5mb", "over_5mb"})
_NUMBER_FIELDS = frozenset({
    "elapsed_ms", "duration_ms", "code", "prompt_tokens", "completion_tokens", "reasoning_tokens",
    "max_tokens", "attempt", "attempts", "http_status", "upstream_status", "model_count", "queue_size", "count",
    "retry_seconds", "retry_in_seconds", "frames", "bytes",
    # K69 (D28 §11.5): the quality actually downloaded (360 / 480 / 720).
    "height",
    "imported_count", "duplicate_count", "rejected_count", "collect_only_count", "untagged_count",
    # K30: normalised similarity of the paste check, two decimals.
    "similarity",
    # K38 (D25): how many contact avatars a name refresh found.
    "avatars",
    # K41: length of the shared 429 cooldown and how long a background request waited.
    "cooldown_seconds", "wait_seconds",
    # K42: how many Weixin.exe processes a failed account read saw.
    "process_count",
    # K49: thought_url_cleaned — how many query parameters were removed / kept (never their names).
    "removed_params", "kept_params",
    # K43: episode_rebuild_completed counts.
    "rebuilt", "skipped", "unchanged",
    # K55: fact_dedupe_completed counts.
    "merged", "relabeled",
    # K46: sticker_batch_retag_finished counts.
    "total", "done", "failed",
    # K48: characters of page text handed to the model.
    "chars",
})
_BOOL_FIELDS = frozenset({"enabled", "success", "reachable", "generation_ok", "truncated", "transient", "listener_enabled",
                          "streamed", "done_received", "has_reasoning",
                          # N12 image provider test: which of the three checks passed.
                          "generations_ok", "edits_ok", "transparent", "retried"})
_SAFE_EVENT_NAMES = frozenset({
    "active_provider_restore_failed", "active_provider_restore_unavailable", "unhandled_request_error",
    "stella_service_start_failed", "stella_service_interrupted", "stella_service_started", "stella_service_stopped",
    "provider_health_read_failed", "stella_service_status_failed", "memory_search_failed",
    "memory_search_diagnostic_failed", "provider_models_probe_succeeded", "provider_models_probe_failed",
    "provider_generation_probe_succeeded", "provider_generation_probe_failed",
    # K6: reply shape only (stream/content-type/frames/finish_reason/[DONE]/content kind).
    "provider_response_failed",
    # N12 (v1.1.4) image provider and sticker drawing: codes, booleans and timings only.
    "image_provider_test_finished",
    "sticker_style_completed", "sticker_draw_finished", "sticker_draw_failed",
    # D13 (v1.1.3): generation chain / notebook AI failures, shape only.
    "generation_candidate_rejected", "generation_failed", "notebook_ai_failed", "generation_provider_lookup_failed",
    # N11 sticker library (v1.1.3): counts and codes only, never files or model text.
    "sticker_import_finished", "sticker_import_failed", "sticker_tagging_failed", "sticker_reload_failed",
    # K46: batch delete / batch retag.
    "sticker_batch_deleted", "sticker_batch_retag_finished", "sticker_batch_retag_failed",
    "sticker_capability_record_failed", "sticker_capability_read_failed", "sticker_stats_unavailable",
    "stella_llm_response_truncated", "stella_llm_response_failed", "stella_llm_request_succeeded",
    "stella_llm_request_retry", "stella_llm_request_failed", "stella_extraction_jobs_recovered",
    "stella_capability_status", "stella_capability_not_ready", "stella_proactive_no_targets",
    "stella_inbound_drain_timeout", "stella_inbound_preparation_failed", "stella_inbound_media_hydrate_failed",
    "stella_inbound_queue_overflow", "stella_inbound_stage_failed", "stella_conversation_worker_failed",
    "stella_persona_validation_retry", "stella_inbound_failed", "stella_memory_extraction",
    "stella_memory_extraction_failed", "stella_belief_extraction", "stella_belief_extraction_failed",
    "stella_memory_consolidated", "stella_memory_consolidation_failed", "stella_memory_consolidation_loop_failed",
    "stella_memory_promotion_loop_failed", "stella_memory_promotion_diagnostic_failed",
    "stella_memory_retention_failed", "stella_memory_retention_diagnostic_failed",
    "stella_vector_index_batch_failed", "stella_vector_index_rebuild_failed", "relationship_tier_updated",
    "proactive_share_candidates_expired", "proactive_relationship_decay_failed", "proactive_share_discovery_failed",
    "proactive_memory_snapshot_failed", "proactive_emotion_snapshot_failed", "emotion_transition_failed",
    "relationship_decay_failed", "relationship_projection_failed", "mood_response_accounting_failed",
    "relationship_interaction_failed",
    "proactive_poll_candidate", "proactive_mood_snapshot", "proactive_poll_decision",
    "proactive_generation_start", "proactive_generation_skipped", "proactive_pre_send_blocked",
    "proactive_part_blocked", "proactive_state_persistence_failed", "proactive_delivery_accounting_failed",
    "proactive_delivery", "proactive_delivery_failed", "proactive_snapshot_failed", "proactive_poller_started",
    "proactive_snapshot_skipped", "proactive_snapshot_provider_failed", "proactive_poll_finished",
    "proactive_poll_failed", "wechatpadpro_sync_heartbeat_sent", "wechatpadpro_sync_non_json_frame",
    "wechatpadpro_sync_non_message_frame", "wechatpadpro_sync_stopped", "wechatpadpro_sync_connected",
    "wechatpadpro_sync_disconnected", "stella_outbound_diagnostic_failed",
    "stella_outbound_history_failed", "stella_outbound_sticker_resolve_failed",
    "stella_outbound_sticker_draw_failed",
    "schedule_generated", "schedule_generation_degraded", "schedule_reschedule_skipped",
    "schedule_regenerate_failed", "schedule_tick_failed", "schedule_generation_failed",
    "schedule_primary_users_unavailable",
    # K4 wechatauto channel (N8): fixed reason codes / error types only.
    "channel_wechatauto_event", "channel_start_failed", "channel_components_close_failed",
    "channel_restart_failed", "channel_event_write_failed", "stella_event_sink_failed",
    # D16 (v1.1.5): pushing 「这就是我」's minimum tier into Core failed; error type only.
    "relationship_min_tier_sync_failed",
    # D19 (v1.1.5): writing the proactive_decision audit failed; error type only.
    "proactive_decision_audit_failed", "proactive_status_unavailable",
    # K22a (v1.1.5): received sticker fetched from its CDN reference; md5 prefix, source, size, time.
    "stella_emoji_fetch_succeeded", "stella_emoji_fetch_failed",
    # K22 step 3 (plan A): a received photo decoded or not; reason, tier, size and time only.
    "wechat_photo_decode_succeeded", "wechat_photo_decode_failed",
    # K27 (v1.1.6): why a photo key or a send could not be confirmed; fixed codes only.
    "wechat_photo_key_unavailable", "wechat_send_unconfirmed", "diagnostic_sync_failed",
    # K29 (v1.1.6, Q15 = B): how an unconfirmed send was settled, and the manual resume.
    "wechat_send_reconciled", "wechat_send_resumed",
    # K30 (v1.1.7): the automatic resend of an undelivered part; a failed audit write.
    "wechat_send_auto_resent", "wechat_send_audit_failed",
    # K34 (v1.1.8, D24): one person scope; the startup migration and the old scope aliases.
    "d24_migration_completed", "d24_migration_failed", "role_scope_alias_used", "channel_labels_refresh_failed",
    # K37 (v1.1.9): duplicate turn events retired at startup; count / error type and step only.
    "turn_events_migration_completed", "turn_events_migration_failed",
    # D26 (K39): natural closure of private chats, and its table migration.
    "reply_skipped_natural_end", "reply_closure_linger", "reply_closure_overridden",
    "closures_migration_completed", "closures_migration_failed",
    # K43: old duplicate episodes rewritten once at startup.
    "episode_rebuild_completed", "episode_rebuild_failed",
    # K36 (v1.1.9): the WeChat window is not (verifiably) the selected account; step only.
    "wechat_account_mismatch", "wechat_account_unverified",
    # K42: where reading the logged-in account stopped; waiting for it failed unexpectedly.
    "wechat_account_identity_probe", "wechat_account_wait_failed",
    # K54: the logged-in account re-read while the channel waits for it; result only.
    "wechat_account_recheck",
    # K38 (v1.1.9, D25): contact names / avatars read from WeChat; step, counts and codes only.
    "channel_identity_refreshed", "channel_identity_refresh_failed",
    # K41: the shared model 429 cooldown; codes and seconds only.
    "stella_llm_cooldown_started", "stella_llm_cooldown_waited", "stella_llm_cooldown_deferred",
    "proactive_delivery_rate_limited",
    # K48: reading a link someone sent; host, code, time and length only.
    "link_fetch", "link_fetch_cache_failed", "stella_link_read_failed",
    # K56: startup removal of cached link failures; a count or an error type only.
    "link_cache_purged", "link_cache_purge_failed",
    # K46b: an image / sticker proved not delivered (nothing is resent).
    "wechat_send_media_not_delivered", "wechat_input_box_not_found",
    # K49 (D27): the thought pool; codes, host names and counts only.
    "thought_pool_migration_completed", "thought_pool_migration_failed",
    # K55: the old English twins of user facts folded once at startup; counts / error type and step only.
    "fact_dedupe_completed", "fact_dedupe_failed",
    "thought_pool_added", "thought_generation_failed", "thought_shared", "thought_pool_expired",
    "thought_url_cleaned", "thought_url_unresolved", "surfing_settings_read_failed", "surfing_read_links_failed",
    "thought_pool_expire_failed", "proactive_delivery_hook_failed",
    # K51: a role's surfing settings changed (role and on/off only).
    "surfing_settings_updated",
    # K50 (D27 §7): the Bilibili source; never a UID, BV number, cookie or QR content.
    "bilibili_fetch", "bilibili_paused", "bilibili_login", "bilibili_state_save_failed", "surfing_browse_failed",
    # K58 (D28 §8): a stream index that could not be read; temp folders a crash left behind.
    "video_index_fallback", "video_temp_cleanup_failed",
    # K59 (D28 §8): watching a video herself, the native-mode test and the watched column.
    "video_watch_skipped", "video_followup_sent", "video_followup_skipped",
    "video_watch_started", "video_watch_finished", "video_watch_failed", "video_frames_skipped",
    "video_frames_fallback", "video_native_fallback", "video_input_test", "video_input_test_invalidated",
    "thought_watched_migration_completed", "thought_watched_migration_failed",
    # K69 (D28 §11.5): each step of one viewing (playurl / download / frames / model).
    "video_watch_progress",
})


# K35: a redacted event still says which part of the work it came from, as one of these fixed
# codes (first match wins); never its own name. Matched on the raw event name, then the logger.
_REDACTED_STEPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("memory_extraction", ("memory_extraction", "belief_extraction", "extraction_job")),
    ("memory_index", ("embedding", "vector")),
    ("memory_promotion", ("memory_promotion",)),
    ("memory_consolidation", ("consolidation",)),
    ("inbound_document", ("inbound_document",)),
    ("sticker_send", ("outbound_sticker",)),
    ("role_switch", ("role_switch",)),
    ("proactive", ("proactive_",)),
)
_REDACTED_LOGGER_STEPS: tuple[tuple[str, str], ...] = (
    ("stella.memory.extraction", "memory_extraction"),
    ("stella.memory.embedding", "memory_index"),
    ("stella.memory.retrieval", "memory_index"),
    ("stella.memory.promotion", "memory_promotion"),
)
REDACTED_STEP_CODES = frozenset(code for code, _parts in _REDACTED_STEPS)


def _redacted_step(raw_event: str, logger_name: str) -> str | None:
    lowered = raw_event.casefold()
    for code, parts in _REDACTED_STEPS:
        if any(part in lowered for part in parts):
            return code
    name = logger_name.casefold()
    for prefix, code in _REDACTED_LOGGER_STEPS:
        if name == prefix or name.startswith(prefix + "."):
            return code
    return None


def _source_for(logger_name: str) -> str:
    name = logger_name.casefold()
    if "provider" in name:
        return "provider"
    if any(part in name for part in ("channel", "wechat", "adapter", "outbound")):
        return "channel"
    if name == "stella_desktop_api" or name.startswith("stella_desktop_api."):
        return "api"
    if name.startswith("stella"):
        return "core"
    return "api"


def _level_for(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "error"
    if levelno >= logging.WARNING:
        return "warn"
    if levelno <= logging.DEBUG:
        return "debug"
    return "info"


def _safe_text(key: str, value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 128:
        return None
    if key == "status":
        return candidate if candidate in _STATUS_VALUES else None
    if key == "bytes_band":
        return candidate if candidate in _BYTES_BANDS else None
    if key in {"audio", "danmaku", "subtitle"}:
        return candidate if candidate in {"有", "无"} else None
    if key == "mode":
        return candidate if candidate in {"native", "storyboard", "videoshot"} else None
    if key == "phase":
        return candidate if candidate in {"fetch", "watch"} else None
    if key == "duration_band":
        return candidate if candidate in {"under_5min", "5_to_30min", "over_30min"} else None
    if key in {"endpoint_host", "host"}:
        try:
            ipaddress.ip_address(candidate)
            return candidate
        except ValueError:
            return candidate if _SAFE_HOST.fullmatch(candidate) else None
    if key == "error_type":
        return candidate if _SAFE_ERROR.fullmatch(candidate) else None
    if key == "field":
        # Validation paths such as special_periods[1].calendar; never values.
        return candidate if _SAFE_FIELD.fullmatch(candidate) else None
    if key in {"error_code", "reason", "reason_code"}:
        return candidate if _SAFE_CODE.fullmatch(candidate) else None
    if key == "state":
        return candidate if candidate in {"ready", "disabled", "unavailable", "degraded",
                                          "logged_in", "expired", "logged_out"} else None
    if key == "declared_bytes":
        return candidate if candidate in {"under_5mb", "5_to_20mb", "over_20mb"} else None
    if key == "overall":
        return candidate if candidate in {"ready", "degraded", "unavailable"} else None
    if _ABSOLUTE_PATH.match(candidate) or _SENSITIVE_VALUE.search(candidate):
        return None
    return candidate if _SAFE_VALUE.fullmatch(candidate) else None


def _safe_detail(record: logging.LogRecord, event_name: str) -> dict:
    detail: dict[str, int | float | bool | str] = {}

    def add(key: str, value: object) -> None:
        if key in _TEXT_FIELDS:
            safe = _safe_text(key, value)
            if safe is not None:
                detail[key] = safe
        elif key == "error":
            safe = _safe_text("error_code", value)
            if safe is not None:
                detail["error_code"] = safe
        elif key in _NUMBER_FIELDS and type(value) in (int, float):
            if value >= 0 and value <= MAX_LOG_NUMBER:
                try:
                    if math.isfinite(value):
                        detail[key] = value
                except (OverflowError, TypeError, ValueError):
                    pass
        elif key in _BOOL_FIELDS and type(value) is bool:
            detail[key] = value

    for key in _TEXT_FIELDS | _NUMBER_FIELDS | _BOOL_FIELDS | {"error"}:
        if key in record.__dict__:
            add(key, record.__dict__[key])

    try:
        rendered = record.getMessage()
    except Exception:
        rendered = ""
    for key, value in _PAIR.findall(rendered):
        add(key, value)

    if "provider" not in detail and "endpoint_host" in detail:
        detail["provider"] = detail["endpoint_host"]
    lowered = event_name.casefold()
    if lowered.endswith("_succeeded"):
        detail["result"] = "success"
    elif lowered.endswith("_failed"):
        detail["result"] = "failure"
    elif lowered.endswith("_truncated"):
        detail["result"] = "truncated"
    return detail


class RuntimeLogBuffer:
    def __init__(self, capacity: int = RUNTIME_LOG_CAPACITY):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self._items: list[dict | None] = [None] * capacity
        self._start = 0
        self._size = 0
        self._lock = threading.Lock()
        self._next_id = time.time_ns()
        self._latest_id = 0
        self._dropped_through_id = 0
        self._buffer_id = uuid4().hex
        self._record_count = 0

    def _item_at_locked(self, index: int) -> dict:
        item = self._items[(self._start + index) % len(self._items)]
        assert item is not None
        return item

    @staticmethod
    def _copy_item(item: dict) -> dict:
        return dict(item, detail=dict(item["detail"]))

    def append_record(self, record: logging.LogRecord) -> None:
        raw_event = record.msg.split(maxsplit=1)[0] if isinstance(record.msg, str) and record.msg else ""
        event_name = raw_event if raw_event in _SAFE_EVENT_NAMES and _EVENT_NAME.fullmatch(raw_event) else "runtime_event_redacted"
        item = {
            "stream": "runtime",
            "occurred_at": datetime.fromtimestamp(record.created, SHANGHAI_TZ).isoformat(timespec="milliseconds"),
            "source": _source_for(record.name),
            "level": _level_for(record.levelno),
            "message": event_name,
            "detail": _safe_detail(record, event_name),
        }
        if event_name == "runtime_event_redacted":
            # Only a fixed step code, so a hidden event never carries a field it chose itself.
            item["detail"].pop("step", None)
            step = _redacted_step(raw_event, record.name)
            if step:
                item["detail"]["step"] = step
        request_id = REQUEST_ID_CONTEXT.get()
        if isinstance(request_id, str) and _SAFE_REQUEST_ID.fullmatch(request_id):
            item["request_id"] = request_id
        with self._lock:
            self._next_id = max(self._next_id, time.time_ns())
            item["id"] = self._next_id
            self._next_id += 1
            self._latest_id = item["id"]
            self._record_count += 1
            if self._size < len(self._items):
                slot = (self._start + self._size) % len(self._items)
                self._size += 1
            else:
                slot = self._start
                dropped = self._items[slot]
                if dropped is not None:
                    self._dropped_through_id = dropped["id"]
                self._start = (self._start + 1) % len(self._items)
            self._items[slot] = item

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [self._copy_item(self._item_at_locked(index)) for index in range(self._size)]

    def index_snapshot(self) -> tuple[str, int, list[tuple[int, dict]]]:
        """Memory-only capture boundary; the diagnostics reader assigns public IDs."""
        with self._lock:
            first = self._record_count - self._size + 1
            return self._buffer_id, self._record_count, [
                (first + index, self._copy_item(self._item_at_locked(index)))
                for index in range(self._size)
            ]

    @property
    def latest_id(self) -> int:
        with self._lock:
            return self._latest_id

    @property
    def earliest_id(self) -> int:
        with self._lock:
            return self._item_at_locked(0)["id"] if self._size else self._next_id

    @property
    def count(self) -> int:
        with self._lock:
            return self._size

    def tail(self, limit: int) -> list[dict]:
        if limit <= 0:
            return []
        with self._lock:
            start = max(0, self._size - limit)
            return [self._copy_item(self._item_at_locked(index))
                    for index in range(start, self._size)]

    def after(self, cursor: int, limit: int) -> list[dict]:
        return self.window_after(cursor, limit)[0]

    def window_after(self, cursor: int, limit: int, *, suppress_gap: bool = False) -> tuple[list[dict], int, int, bool]:
        with self._lock:
            earliest_id = self._item_at_locked(0)["id"] if self._size else self._next_id
            latest_id = self._latest_id
            gap = bool(self._size and not suppress_gap and self._dropped_through_id > cursor)
            effective_cursor = max(cursor, earliest_id - 1) if gap else cursor
            low, high = 0, self._size
            while low < high:
                middle = (low + high) // 2
                if self._item_at_locked(middle)["id"] <= effective_cursor:
                    low = middle + 1
                else:
                    high = middle
            stop = min(self._size, low + max(0, limit))
            items = [self._copy_item(self._item_at_locked(index)) for index in range(low, stop)]
            return items, earliest_id, latest_id, gap


class RuntimeLogHandler(logging.Handler):
    def __init__(self, buffer: RuntimeLogBuffer):
        super().__init__(logging.NOTSET)
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.append_record(record)
        except Exception:
            # A diagnostics sink must never break the application logger.
            return


_BUFFER = RuntimeLogBuffer()
_HANDLER = RuntimeLogHandler(_BUFFER)
_INSTALL_LOCK = threading.Lock()


def install_runtime_log_capture() -> RuntimeLogBuffer:
    with _INSTALL_LOCK:
        for name in ("stella", "stella_desktop_api"):
            target = logging.getLogger(name)
            if _HANDLER not in target.handlers:
                target.addHandler(_HANDLER)
    return _BUFFER
