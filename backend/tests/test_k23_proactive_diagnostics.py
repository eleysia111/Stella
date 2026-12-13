"""K23: D18 proactive_status and D19 persisted decisions / warning logs. Fake bridge, no network."""
from __future__ import annotations

import logging

from app.api.v1.routes.diagnostics import diagnostic_logs
from app.proactive_status import target_label
from app.runtime_logs import RuntimeLogBuffer, RuntimeLogHandler
from test_wechat_channel import PRIMARY, _connect, env  # noqa: F401 (fixture)

SCOPE = "wechatauto"  # D24: private and group data share one person scope


def world_state(env):
    response = env.get("/roles/shiroha/scope/wechatauto-private/world-state")
    assert response.status_code == 200, response.text
    return response.json()["data"]


def test_proactive_status_follows_the_minimum_tier_and_the_latest_decision(env):
    env.configure()
    status = world_state(env)["proactive_status"]
    # Channel not running: nothing is sent, but tier and quota are already known.
    assert status["enabled"] is False
    assert (status["tier"], status["tier_source"], status["quota_today"], status["sent_today"]) == (
        "close", "minimum", 3, 0)
    assert status["last_decision"] is None
    runtime = env.app.state.stella_runtime
    runtime.record_diagnostic("proactive_decision", target_label(SCOPE, PRIMARY), {
        "target": target_label(SCOPE, PRIMARY), "action": "defer", "reason": "awaiting_silence",
        "next_at": "2026-11-28T06:00:00Z", "tier": "close", "quota": 3, "sent_today": 0})
    decision = world_state(env)["proactive_status"]["last_decision"]
    assert decision["action"] == "defer" and decision["reason"] == "awaiting_silence"
    assert decision["next_at"] == "2026-11-28T14:00:00+08:00"
    assert decision["at"].endswith("+08:00")
    # The slider changes the home page at once (D16 + D18).
    assert env.patch("/channels/wechatauto/settings", json={"primary_user_min_tier": "stranger"}).status_code == 200
    status = world_state(env)["proactive_status"]
    assert (status["tier"], status["tier_source"], status["quota_today"]) == ("stranger", "earned", 0)
    _connect(env)
    assert world_state(env)["proactive_status"]["enabled"] is False  # proactive switched off in settings


def test_proactive_decision_audit_is_exported_without_text(env):
    env.configure()
    runtime = env.app.state.stella_runtime
    runtime.record_diagnostic("proactive_decision", target_label(SCOPE, PRIMARY), {
        "target": target_label(SCOPE, PRIMARY), "action": "suppress", "reason": "daily_quota_exhausted",
        "next_at": "", "tier": "stranger", "quota": 0, "sent_today": 0, "text": "私密的主动消息"})
    exported = env.get("/diagnostics/export", params={"source": "audit"})
    assert exported.status_code == 200
    items = [item for item in exported.json()["data"]["items"] if item.get("message") == "proactive_decision"
             or item.get("action") == "proactive_decision"]
    assert items, exported.text[:500]
    detail = items[0]["detail"]
    assert detail["reason"] == "daily_quota_exhausted" and detail["action"] == "suppress"
    assert detail["tier"] == "stranger" and detail["quota"] == 0
    assert "私密" not in exported.text and PRIMARY not in exported.text


def test_warning_logs_survive_a_restart_and_reach_the_export(env):
    runtime = env.app.state.stella_runtime
    first = RuntimeLogBuffer()
    handler = RuntimeLogHandler(first)
    logger = logging.getLogger("stella_desktop_api.test.k23")
    logger.addHandler(handler)
    try:
        logger.warning("relationship_min_tier_sync_failed", extra={"error_type": "RuntimeError"})
        logger.info("relationship_min_tier_sync_failed", extra={"error_type": "InfoOnly"})
    finally:
        logger.removeHandler(handler)
    before = diagnostic_logs(runtime, first, 100, 0, source="runtime")
    assert {item["detail"].get("error_type") for item in before["items"]} >= {"RuntimeError", "InfoOnly"}
    # A new process: a fresh ring buffer. Only the warning keeps its body.
    after = diagnostic_logs(runtime, RuntimeLogBuffer(), 100, 0, source="runtime")
    kept = [item for item in after["items"] if item["message"] == "relationship_min_tier_sync_failed"]
    assert [item["detail"].get("error_type") for item in kept] == ["RuntimeError"]
    assert kept[0]["level"] == "warn"
    exported = env.get("/diagnostics/export", params={"source": "runtime"})
    assert exported.status_code == 200
