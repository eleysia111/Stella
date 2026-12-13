"""D18 (v1.1.5 K23): why the companion has or has not messaged first, for the home page.

Read-only. Everything comes from persisted state, so it is the same before and after a
restart: the stored relationship tier, the operator minimum (D16), today's per-contact
mood row (quota and sent count) and the latest ``proactive_decision`` audit (D19).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from app.channel_host import PERSON_SCOPE as SCOPE_PRIVATE  # D24: one person scope

SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")


def _local(value) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(SHANGHAI).isoformat(timespec="seconds")


def target_label(scope_id: str, entity_id: str) -> str:
    """The same 12-hex label Core's proactive poller writes into its audits."""
    return hashlib.sha256(f"{scope_id}\0{entity_id}".encode("utf-8")).hexdigest()[:12]


def _last_decision(runtime, label: str) -> dict | None:
    with runtime.store.transaction() as tx:
        row = tx.execute(
            "SELECT occurred_at, detail_json FROM audit_log WHERE action='proactive_decision' AND subject_id=? "
            "ORDER BY audit_id DESC LIMIT 1", (label,)).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(row[1])
    except (TypeError, ValueError):
        return None
    action = detail.get("action")
    reason = detail.get("reason")
    # K31: "failed" when no text part arrived (reason text_send_failed); not counted as sent.
    if action not in {"suppress", "defer", "sent", "failed"} or not isinstance(reason, str):
        return None
    return {"at": _local(row[0]), "action": action, "reason": reason, "next_at": _local(detail.get("next_at"))}


def _quota(tier, mood_row) -> int:
    """Mirrors Core ``MoodEngine.snapshot``: nominal quota ±1 by appetite, within the hard cap."""
    from stella.proactive.tiers import tier_policy
    policy = tier_policy(tier)
    appetite = (mood_row or {}).get("appetite") if mood_row else None
    value = appetite.get("value") if isinstance(appetite, dict) else None
    adjust = 0
    if isinstance(value, (int, float)):
        adjust = 1 if value >= 0.55 else -1 if value <= -0.45 else 0
    return max(0, min(policy.hard_cap, policy.nominal_quota + adjust))


def proactive_status(app, runtime, now: datetime) -> dict:
    """Worker thread. Status for the first proactive target (「这就是我」 by default)."""
    from stella.proactive.tiers import RelationshipTier, resolve_tier
    manager = getattr(app.state, "channel_manager", None)
    enabled = bool(manager is not None and manager.capabilities().get("proactive") is True)
    targets = manager.saved_proactive_target_ids() if manager is not None else ()
    status = {"enabled": enabled, "tier": None, "tier_source": None, "sent_today": 0, "quota_today": 0,
              "last_decision": None}
    if not targets:
        return status
    entity = targets[0]
    role_id = runtime.config.role_id
    store = runtime.store
    relationship = store.get_relationship(scope_id=SCOPE_PRIVATE, observer_role_id=role_id, subject_entity_id=entity)
    state = store.get_relationship_tier_state(scope_id=SCOPE_PRIVATE, role_id=role_id, subject_entity_id=entity)
    minimum_of = getattr(runtime, "relationship_min_tier", None)
    minimum = minimum_of(scope_id=SCOPE_PRIVATE, subject_entity_id=entity) if callable(minimum_of) else None
    tier = RelationshipTier(state["tier"]) if state else resolve_tier(relationship, override_min_tier=minimum)
    if minimum is not None and minimum.rank > tier.rank:
        tier = minimum  # raised just now; Core stores it on the next resolution
    earned = resolve_tier(relationship)
    day_key = runtime.world.day_key_of(now)
    mood_row = store.get_mood_daily(scope_id=SCOPE_PRIVATE, role_id=role_id, subject_entity_id=entity, day_key=day_key)
    status.update({
        "tier": tier.value,
        "tier_source": "minimum" if minimum is not None and earned.rank < tier.rank else "earned",
        "sent_today": int(mood_row["sent"]) if mood_row else 0,
        "quota_today": _quota(tier, mood_row),
        "last_decision": _last_decision(runtime, target_label(SCOPE_PRIVATE, entity)),
    })
    return status
