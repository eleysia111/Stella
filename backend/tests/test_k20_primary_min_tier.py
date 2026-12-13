"""K20 / D16: 「这就是我」 minimum relationship tier, real API and Core, fake bridge only."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from stella.proactive.tiers import RelationshipTier, tier_policy
from test_wechat_channel import API_KEY, FRIEND, PRIMARY, _KEY, _connect, env, inbound  # noqa: F401 (fixture)

SCOPE = "wechatauto"  # D24: private and group data share one person scope


def minimum(env, entity=PRIMARY):
    return env.app.state.stella_runtime.relationship_min_tier(scope_id=SCOPE, subject_entity_id=entity)


def current_tier(env, entity=PRIMARY):
    runtime = env.app.state.stella_runtime
    relationship = runtime.store.get_relationship(scope_id=SCOPE, observer_role_id="shiroha", subject_entity_id=entity)
    return runtime.resolve_relationship_tier(scope_id=SCOPE, subject_entity_id=entity, relationship=relationship)


def test_primary_user_defaults_to_close_and_neutral_chat_keeps_the_close_quota(env):
    env.configure()
    settings = env.get("/channels/wechatauto/settings").json()["data"]
    assert settings["primary_user_min_tier"] == "close"
    assert settings["relationship_tier_policies"]["close"] == {
        "nominal_quota": 3, "hard_cap": 5, "min_silence_seconds": 7200}
    assert set(settings["relationship_tier_policies"]) == {
        "stranger", "acquaintance", "close", "romantic_interest", "confirmed_romance"}
    # Saved settings apply while the channel is still desktop-local (K8 rule).
    assert minimum(env) is RelationshipTier.CLOSE
    assert minimum(env, FRIEND) is None
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.inject(inbound("在吗", message_id="msg-neutral"))
    env.wait(lambda: len(adapter.sent) == 1)
    assert current_tier(env) is RelationshipTier.CLOSE
    assert tier_policy(current_tier(env)).nominal_quota == 3
    # Someone who is not 「这就是我」 keeps the earned rules.
    assert current_tier(env, FRIEND) is RelationshipTier.STRANGER


def test_slider_change_applies_at_once_without_restart(env):
    env.configure()
    assert current_tier(env) is RelationshipTier.CLOSE
    pending = env.app.state.desktop.pending_restarts()
    changed = env.patch("/channels/wechatauto/settings", json={"primary_user_min_tier": "stranger"})
    assert changed.status_code == 200, changed.text
    data = changed.json()["data"]
    assert data["primary_user_min_tier"] == "stranger"
    # Not a channel configuration change: no new pending restart.
    assert env.app.state.desktop.pending_restarts() == pending
    assert minimum(env) is RelationshipTier.STRANGER
    assert current_tier(env) is RelationshipTier.STRANGER
    assert tier_policy(current_tier(env)).nominal_quota == 0
    raised = env.patch("/channels/wechatauto/settings", json={"primary_user_min_tier": "romantic_interest"})
    assert raised.status_code == 200
    assert current_tier(env) is RelationshipTier.ROMANTIC_INTEREST
    assert env.patch("/channels/wechatauto/settings", json={"primary_user_min_tier": "very_close"}).status_code == 422


def test_dropping_the_primary_user_removes_the_minimum(env):
    refs = env.configure()
    assert minimum(env) is RelationshipTier.CLOSE
    allow = [{"conversation_ref": refs["朋友"]["conversation_ref"], "kind": "private", "label": "朋友"}]
    assert env.patch("/channels/wechatauto/settings", json={"allowlist": allow}).status_code == 200
    assert minimum(env) is None


def test_old_settings_without_the_field_mean_close_and_startup_restores_the_table(env):
    env.configure()
    settings, _secrets = env.app.state.channel_manager.store.load()
    assert "primary_user_min_tier" not in settings
    runtime = env.app.state.stella_runtime
    runtime.set_relationship_min_tiers([])
    assert minimum(env) is None
    # A new API host over the same runtime (sidecar start) reapplies the saved table.
    app = create_app(stella_service=env.service, api_key=API_KEY, desktop_encryption_key=_KEY,
                     channel_autostart=False)
    app.state.wechat_bridge = env.bridge
    with TestClient(app, base_url="http://127.0.0.1", headers={"X-API-Key": API_KEY}):
        assert runtime.relationship_min_tier(scope_id=SCOPE, subject_entity_id=PRIMARY) is RelationshipTier.CLOSE
