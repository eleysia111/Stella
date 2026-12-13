"""K21: an answered neutral turn through the real channel builds the relationship a little."""
from __future__ import annotations

from stella.runtime import INTERACTION_AFFECTION_STEP, INTERACTION_TRUST_STEP
from test_wechat_channel import PRIMARY, _connect, env, inbound  # noqa: F401 (fixture)

SCOPE = "wechatauto"  # D24: private and group data share one person scope


def test_neutral_answered_turn_adds_the_interaction_step_and_an_audit(env):
    _connect(env)
    adapter = env.bridge.components[-1].adapter
    env.inject(inbound("在吗", message_id="msg-neutral-k21"))
    env.wait(lambda: len(adapter.sent) == 1)
    runtime = env.app.state.stella_runtime

    def trust():
        value = runtime.store.get_relationship(scope_id=SCOPE, observer_role_id="shiroha", subject_entity_id=PRIMARY)
        return value.trust if value is not None else 0.0

    # The interaction is recorded right after the channel confirms the send.
    env.wait(lambda: trust() >= INTERACTION_TRUST_STEP - 1e-6)
    relationship = runtime.store.get_relationship(scope_id=SCOPE, observer_role_id="shiroha", subject_entity_id=PRIMARY)
    # "在吗" carries no keyword signal: everything here is the interaction step.
    assert abs(relationship.trust - INTERACTION_TRUST_STEP) < 1e-6
    assert abs(relationship.affection - INTERACTION_AFFECTION_STEP) < 1e-6
    # The route pages with ``pageSize`` (default 20; it has no ``limit``). Background logs written
    # after the send (extraction, proactive, surfing) used to push the event off that first page,
    # so ask for the event itself, and page through every entry for the raw text.
    found = env.get("/diagnostics/logs", params={"q": "relationship_interaction", "pageSize": 100}).json()["data"]
    items = found["items"]
    assert any(item.get("action") == "relationship_interaction" or item.get("message") == "relationship_interaction"
               for item in items), items[:3]
    everything, page = [], 1
    while True:
        data = env.get("/diagnostics/logs", params={"pageSize": 100, "page": page}).json()["data"]
        everything.extend(data["items"])
        if not data["items"] or len(everything) >= data["total"]:
            break
        page += 1
    assert len(everything) >= data["total"]
    assert "在吗" not in str(everything)
