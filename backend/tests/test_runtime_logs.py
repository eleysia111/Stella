import logging
from datetime import datetime, timezone

from app.runtime_logs import RuntimeLogBuffer


def test_runtime_log_buffer_is_bounded_monotonic_and_redacted():
    buffer = RuntimeLogBuffer(capacity=2)
    secret = "private-content-do-not-log"
    for index in range(3):
        record = logging.LogRecord(
            "stella.service", logging.ERROR, "service.py", 10,
            "stella_inbound_failed content=%s", (secret,), None,
        )
        record.duration_ms = index + 1
        record.error = secret
        record.created = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()
        buffer.append_record(record)

    items = buffer.snapshot()
    assert len(items) == 2 and items[0]["id"] < items[1]["id"]
    assert buffer.count == 2
    assert items[0]["id"] > 1_000_000_000_000_000_000
    assert all(item["stream"] == "runtime" and item["source"] == "core" for item in items)
    assert all(item["occurred_at"] == "2020-01-02T11:04:05.000+08:00" for item in items)
    assert all(item["message"] == "stella_inbound_failed" for item in items)
    assert all(item["detail"] == {"duration_ms": index, "result": "failure"}
               for index, item in enumerate(items, start=2))
    assert secret not in repr(items)


def test_runtime_log_buffer_validates_numbers_and_maps_all_sources():
    buffer = RuntimeLogBuffer(capacity=13)
    records = [
        ("stella_desktop_api", "unhandled_request_error", "api"),
        ("stella.memory", "memory_search_failed", "core"),
        ("stella.service", "stella_service_started", "core"),
        ("stella.service", "stella_service_stopped", "core"),
        ("stella.service", "stella_service_start_failed", "core"),
        ("stella.service", "stella_service_interrupted", "core"),
        ("stella.providers", "stella_llm_request_succeeded", "provider"),
        ("stella.providers", "stella_llm_request_failed", "provider"),
        ("stella.providers", "stella_llm_request_retry", "provider"),
        ("stella.service", "stella_capability_not_ready", "core"),
        ("stella.wechatpadpro.sync", "wechatpadpro_sync_connected", "channel"),
        ("stella.wechatpadpro.sync", "wechatpadpro_sync_disconnected", "channel"),
        ("wechat.channel", "wechatpadpro_sync_stopped", "channel"),
    ]
    for index, (logger_name, event, _source) in enumerate(records):
        record = logging.LogRecord(logger_name, logging.ERROR, "ignored.py", 1,
                                   f"{event} content=private", (), None)
        record.elapsed_ms = float("inf")
        record.prompt_tokens = -1
        record.completion_tokens = 10**1000
        record.attempt = True
        record.count = 0
        record.error = "llm_network_error"
        record.retry_in_seconds = 1.5
        record.group = "memory"
        record.capability = "memory_retention"
        record.state = "unavailable"
        record.reason = "retention_worker_not_running"
        record.provider_id = "D:/private/key.json"
        record.model = "sk-abcdefghijklmnop"
        record.endpoint_host = "::1"
        record.created = 1_700_000_000 + index
        buffer.append_record(record)

    items = buffer.snapshot()
    assert [item["source"] for item in items] == [source for _, _, source in records]
    assert [item["message"] for item in items] == [event for _, event, _ in records]
    assert [item["detail"].get("result") for item in items] == [
        None, "failure", None, None, "failure", None, "success", "failure", None, None, None, None, None,
    ]
    assert all(item["detail"].get("count") == 0 for item in items)
    assert all(item["detail"].get("error_code") == "llm_network_error" for item in items)
    assert all(item["detail"].get("retry_in_seconds") == 1.5 for item in items)
    assert all(item["detail"].get("group") == "memory" for item in items)
    assert all(item["detail"].get("capability") == "memory_retention" for item in items)
    assert all(item["detail"].get("state") == "unavailable" for item in items)
    assert all(item["detail"].get("reason") == "retention_worker_not_running" for item in items)
    assert all(item["detail"].get("endpoint_host") == "::1" for item in items)
    assert all("provider_id" not in item["detail"] and "model" not in item["detail"] for item in items)
    assert all(item["occurred_at"].endswith("+08:00") for item in items)
    assert "private" not in repr(items)
    assert buffer.count == len(records)

    partial = RuntimeLogBuffer(capacity=4)
    partial.append_record(logging.LogRecord("stella", logging.INFO, "ignored.py", 1, "event_seen", (), None))
    assert partial.count == 1


def test_runtime_log_buffer_reports_when_cursor_was_overwritten():
    buffer = RuntimeLogBuffer(capacity=2)
    for index in range(3):
        buffer.append_record(logging.LogRecord(
            "stella.memory", logging.INFO, "ignored.py", 1,
            "memory_search_failed", (), None,
        ))
        if index == 0:
            stale_cursor = buffer.latest_id - 1

    retained = buffer.snapshot()
    boundary = buffer.window_after(retained[0]["id"] - 1, 10)
    assert boundary[3] is False

    items, earliest_id, latest_id, gap = buffer.window_after(stale_cursor, 10)
    assert gap is True
    assert earliest_id == retained[0]["id"]
    assert latest_id == retained[-1]["id"]
    assert [item["id"] for item in items] == [item["id"] for item in retained]

    legacy_items, _, _, legacy_gap = buffer.window_after(0, 10, suppress_gap=True)
    assert legacy_gap is False
    assert [item["id"] for item in legacy_items] == [item["id"] for item in retained]
