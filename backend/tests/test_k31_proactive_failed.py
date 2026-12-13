"""K31 (v1.1.7): a proactive message whose text never arrived shows as failed, not sent."""
from __future__ import annotations

from app.proactive_status import target_label
from test_k23_proactive_diagnostics import SCOPE, world_state
from test_wechat_channel import PRIMARY, env  # noqa: F401 (fixture)


def test_failed_decision_reaches_the_home_page_and_the_audit_export(env):
    env.configure()
    label = target_label(SCOPE, PRIMARY)
    env.app.state.stella_runtime.record_diagnostic("proactive_decision", label, {
        "target": label, "action": "failed", "reason": "text_send_failed", "next_at": "", "tier": "close",
        "quota": 3, "sent_today": 0})
    status = world_state(env)["proactive_status"]
    assert status["sent_today"] == 0
    assert status["last_decision"]["action"] == "failed" and status["last_decision"]["reason"] == "text_send_failed"
    exported = env.get("/diagnostics/export", params={"source": "audit"}).json()["data"]["items"]
    rows = [item["detail"] for item in exported if "proactive_decision" in (item.get("message"), item.get("action"))]
    assert rows and rows[-1]["action"] == "failed" and rows[-1]["reason"] == "text_send_failed"
