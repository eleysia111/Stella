"""K35 (v1.1.8): enough detail for the diagnostics page to explain two events."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from app.runtime_logs import REDACTED_STEP_CODES, RuntimeLogBuffer


def record(name, msg, *args, level=logging.ERROR, **extra):
    item = logging.LogRecord(name, level, __file__, 1, msg, args, None)
    item.__dict__.update(extra)
    return item


def last(buffer):
    return buffer.snapshot()[-1]


def test_a_hidden_event_from_memory_extraction_carries_a_fixed_step():
    logs = RuntimeLogBuffer()
    # Events Core logs while extracting and indexing memories that are not on the allowlist.
    cases = [
        (record("stella.service", "stella_memory_extraction_job_stalled message_id=%s", "wxid_private_x"),
         "memory_extraction"),
        (record("stella.providers", "stella_embedding_request_failed endpoint_host=%s model=%s", "h.example", "m"),
         "memory_index"),
        (record("stella.memory.retrieval", "stella_vector_query_embedding_failed"), "memory_index"),
        (record("stella.memory.promotion", "stella_memory_promotion_failed"), "memory_promotion"),
        (record("stella.memory.extraction", "something unexpected: %s", "聊天原文"), "memory_extraction"),
    ]
    for item, step in cases:
        logs.append_record(item)
        value = last(logs)
        assert value["message"] == "runtime_event_redacted"
        assert value["detail"]["step"] == step, item.msg
    text = json.dumps(logs.snapshot(), ensure_ascii=False)
    assert "wxid_private_x" not in text and "聊天原文" not in text and "stalled" not in text


def test_a_hidden_event_never_keeps_a_step_it_chose_itself():
    logs = RuntimeLogBuffer()
    logs.append_record(record("stella.other", "odd_thing_happened step=%s", "secret_step"))
    assert "step" not in last(logs)["detail"]
    logs.append_record(record("stella.other", "odd_thing_happened", step="memory_extraction"))
    assert "step" not in last(logs)["detail"]
    # Allowlisted events keep their own step as before (D13).
    logs.append_record(record("stella_desktop_api", "generation_failed step=festivals error_code=X"))
    assert last(logs)["message"] == "generation_failed" and last(logs)["detail"]["step"] == "festivals"


def test_global_delivery_circuit_skip_says_why_and_until_when():
    logs = RuntimeLogBuffer()
    retry_at = "2026-12-02T15:30:00+08:00"
    logs.append_record(record("stella.proactive.poller", "proactive_snapshot_skipped reason=%s retry_at=%s",
                              "global_delivery_failure_circuit", retry_at, level=logging.WARNING,
                              reason="global_delivery_failure_circuit", retry_at=retry_at))
    value = last(logs)
    assert value["message"] == "proactive_snapshot_skipped" and value["level"] == "warn"
    assert value["detail"]["reason"] == "global_delivery_failure_circuit"
    assert value["detail"]["retry_at"] == retry_at


def test_contract_lists_every_step_code():
    text = (Path(__file__).resolve().parents[2] / "docs/DIAGNOSTICS-LOGS-CONTRACT.md").read_text(encoding="utf-8")
    block = text.split("<!-- redacted-steps:start -->", 1)[1].split("<!-- redacted-steps:end -->", 1)[0]
    assert {line.strip("- `").split("`", 1)[0] for line in block.splitlines() if line.startswith("- `")} == \
        set(REDACTED_STEP_CODES)
