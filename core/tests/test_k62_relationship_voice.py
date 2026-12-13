from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from stella.media import NormalizedInbound
from stella.proactive.tiers import RelationshipTier
from stella.proactive.generator import ProactiveMessageGenerator
from stella.proactive.models import CandidateKind, ProactiveEvent, ProactiveTarget
from stella.roles import load_role_package
from stella.roles.shiroha.wechat_persona_prompt import WECHAT_LIMITS, WECHAT_VOICE_REMINDERS
from stella.service import StellaService


USER = "wxid_primary"


@pytest.mark.parametrize(
    ("tier", "expected_limit"),
    [
        (RelationshipTier.ROMANTIC_INTEREST, (45, 5)),
        (RelationshipTier.CONFIRMED_ROMANCE, (45, 4)),
    ],
)
def test_primary_user_uses_resolved_romantic_tier(tier, expected_limit):
    service = object.__new__(StellaService)
    service.role_package = load_role_package("shiroha")
    service.config = SimpleNamespace(primary_user_ids=(USER,))
    service.runtime = SimpleNamespace(
        resolve_relationship_tier=lambda **_kwargs: tier,
    )
    context = SimpleNamespace(
        relationship=None,
        emotion=SimpleNamespace(anger=0.5, sadness=0, fear=0, joy=0),
        memory_status="ready",
    )
    inbound = NormalizedInbound("m1", "scope", USER, "你好", sender_id=USER)

    state = service._role_state(inbound, context)

    assert state.relationship_band == tier.value
    assert WECHAT_LIMITS[state.relationship_band] == expected_limit
    assert WECHAT_VOICE_REMINDERS[state.relationship_band] in service.role_package.build_prompt(
        state=state,
    )


@pytest.mark.parametrize("minimum_tier", ["stranger", "close", "romantic_interest"])
def test_primary_user_keeps_the_runtime_minimum_tier(minimum_tier):
    tier = RelationshipTier(minimum_tier)
    service = object.__new__(StellaService)
    service.role_package = load_role_package("shiroha")
    service.config = SimpleNamespace(primary_user_ids=(USER,))
    service.runtime = SimpleNamespace(
        resolve_relationship_tier=lambda **_kwargs: tier,
    )
    context = SimpleNamespace(
        relationship=None,
        emotion=SimpleNamespace(anger=0.5, sadness=0, fear=0, joy=0),
        memory_status="ready",
    )
    inbound = NormalizedInbound("m2", "scope", USER, "你好", sender_id=USER)

    state = service._role_state(inbound, context)

    assert state.relationship_band == minimum_tier


def test_shiroha_voice_version_tracks_role_package_and_has_no_primary_band():
    from stella.roles.shiroha import ROLE_VERSION
    from stella.roles.shiroha.wechat_persona_prompt import SHIROHA_VOICE_VERSION

    assert ROLE_VERSION == SHIROHA_VOICE_VERSION == "2.5.0"
    assert "primary_user" not in WECHAT_VOICE_REMINDERS
    assert "primary_user" not in WECHAT_LIMITS


def test_proactive_reply_prefers_relationship_tier_over_legacy_identity_band():
    class Provider:
        def __init__(self):
            self.requests = []

        def complete(self, request):
            self.requests.append(request)
            return "你好"

        def capability_status(self):
            return {}

    provider = Provider()
    package = load_role_package("shiroha")
    generator = ProactiveMessageGenerator(provider, model="fake", role_package=package)
    event = ProactiveEvent(
        "relationship-band-test",
        ProactiveTarget("scope", USER),
        CandidateKind.SHARE_EVENT,
        "2026-12-12T04:00:00Z",
        "share_event",
        payload={
            "relationship_tier": "romantic_interest",
            "voice_relationship_band": "primary_user",
        },
    )

    generator.generate(event, now=datetime(2026, 12, 12, 4, tzinfo=timezone.utc))

    prompt = provider.requests[0].messages[0]["content"]
    assert WECHAT_VOICE_REMINDERS["romantic_interest"] in prompt
    assert "他很重要。回快一点，可以多说两句，别端着。" not in prompt
