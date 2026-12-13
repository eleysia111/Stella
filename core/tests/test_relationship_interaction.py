"""K21 (desktop v1.1.5): ordinary answered turns slowly build the relationship."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from stella.proactive.tiers import RelationshipTier, resolve_tier
from stella.runtime import (INTERACTION_AFFECTION_STEP, INTERACTION_DAILY_CAP, INTERACTION_TRUST_STEP,
                            StellaConfig, StellaRuntime)

SCOPE, USER = "wechatauto-private", "wxid_user"
# 10:00 Asia/Shanghai, well inside one role day.
START = datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)


def at(day: int, minute: int = 0) -> str:
    return (START + timedelta(days=day, minutes=minute)).isoformat().replace("+00:00", "Z")


class InteractionSignalTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha"))
        self.runtime.store.register_role_scope(role_id="shiroha", scope_id=SCOPE)
        self.turns = 0

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def turn(self, day=0, *, kind="private", turn_id=None, scope=SCOPE):
        self.turns += 1
        return self.runtime.record_interaction(scope_id=scope, subject_entity_id=USER,
                                               turn_id=turn_id or f"turn-{self.turns}",
                                               conversation_kind=kind, occurred_at=at(day, self.turns))

    def relationship(self, scope=SCOPE):
        return self.runtime.store.get_relationship(scope_id=scope, observer_role_id="shiroha", subject_entity_id=USER)

    def test_twenty_neutral_turns_over_several_days_reach_acquaintance(self):
        for index in range(20):
            self.turn(day=index // 4)
        relationship = self.relationship()
        self.assertAlmostEqual(relationship.trust, 20 * INTERACTION_TRUST_STEP, places=6)
        self.assertAlmostEqual(relationship.affection, 20 * INTERACTION_AFFECTION_STEP, places=6)
        self.assertEqual(relationship.attachment, 0.0)
        self.assertEqual(relationship.tension, 0.0)
        self.assertEqual(resolve_tier(relationship), RelationshipTier.ACQUAINTANCE)

    def test_the_daily_cap_holds_and_resets_the_next_day(self):
        for _ in range(20):
            self.turn(day=0)
        relationship = self.relationship()
        self.assertAlmostEqual(relationship.trust, INTERACTION_DAILY_CAP, places=6)
        self.assertAlmostEqual(relationship.affection, INTERACTION_DAILY_CAP, places=6)
        self.assertEqual(resolve_tier(relationship), RelationshipTier.STRANGER)
        self.assertIsNone(self.turn(day=0))
        self.turn(day=1)
        self.assertAlmostEqual(self.relationship().trust, INTERACTION_DAILY_CAP + INTERACTION_TRUST_STEP, places=6)

    def test_group_turns_count_half_and_a_turn_counts_once(self):
        self.turn(kind="group", turn_id="same")
        self.turn(kind="group", turn_id="same")
        self.assertAlmostEqual(self.relationship().trust, INTERACTION_TRUST_STEP / 2, places=6)
        self.assertAlmostEqual(self.relationship().affection, INTERACTION_AFFECTION_STEP / 2, places=6)

    def test_keyword_signals_stack_with_the_interaction_signal(self):
        self.runtime.handle_message("谢谢你，好喜欢和你聊天，哈哈", scope_id=SCOPE, subject_entity_id=USER,
                                    message_id="warm-1", received_at=at(0))
        warm = self.relationship()
        self.assertGreater(warm.trust, 0.0)
        self.turn(turn_id="warm-1")
        self.assertAlmostEqual(self.relationship().trust, warm.trust + INTERACTION_TRUST_STEP, places=6)
        self.runtime.handle_message("你好烦，讨厌你，滚", scope_id=SCOPE, subject_entity_id=USER,
                                    message_id="cold-1", received_at=at(0, 30))
        cold = self.relationship()
        self.assertLess(cold.trust, warm.trust + INTERACTION_TRUST_STEP)
        self.turn(turn_id="cold-1")
        self.assertAlmostEqual(self.relationship().trust, cold.trust + INTERACTION_TRUST_STEP, places=6)

    def test_disabled_relationship_updates_record_nothing(self):
        self.runtime.config = type(self.runtime.config)(**{**self.runtime.config.__dict__, "auto_relationship_enabled": False})
        self.assertIsNone(self.turn())
        self.assertIsNone(self.relationship())


if __name__ == "__main__":
    unittest.main()
