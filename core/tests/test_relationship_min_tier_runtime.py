"""Desktop D16: the operator minimum tier can be replaced while the runtime runs."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from stella.memory import RelationshipState
from stella.proactive.tiers import RelationshipTier, tier_policy
from stella.runtime import StellaConfig, StellaRuntime

SCOPE, USER, OTHER = "wechatauto-private", "wxid_primary", "wxid_other"


class RuntimeMinimumTierTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.runtime = StellaRuntime(StellaConfig(data_dir=Path(self.directory.name), role_id="shiroha"))
        self.runtime.store.register_role_scope(role_id="shiroha", scope_id=SCOPE)

    def tearDown(self):
        self.runtime.close()
        self.directory.cleanup()

    def tier(self, entity=USER, *, relationship=None, observe=False):
        relationship = relationship or self.runtime.store.get_relationship(
            scope_id=SCOPE, observer_role_id="shiroha", subject_entity_id=entity)
        return self.runtime.resolve_relationship_tier(scope_id=SCOPE, subject_entity_id=entity,
                                                      relationship=relationship, observe_session=observe)

    def stored(self, entity=USER):
        state = self.runtime.store.get_relationship_tier_state(scope_id=SCOPE, role_id="shiroha", subject_entity_id=entity)
        return state["tier"] if state else None

    def test_raising_the_minimum_applies_at_once_and_only_to_that_contact(self):
        self.runtime.store.save_relationship(RelationshipState("shiroha", USER, trust=0.02), scope_id=SCOPE)
        self.assertEqual(self.tier(), RelationshipTier.STRANGER)
        self.runtime.set_relationship_min_tiers([(SCOPE, USER, "close")])
        # Stored immediately, without waiting for the next poll or message.
        self.assertEqual(self.stored(), "close")
        self.assertEqual(self.tier(), RelationshipTier.CLOSE)
        self.assertEqual(tier_policy(self.tier()).nominal_quota, 3)
        self.assertEqual(self.tier(OTHER), RelationshipTier.STRANGER)
        self.assertEqual(self.runtime.relationship_min_tier(scope_id=SCOPE, subject_entity_id=USER), RelationshipTier.CLOSE)
        profile = self.runtime.get_contact_profile(scope_id=SCOPE, entity_id=USER).to_frontend_json()
        self.assertEqual(profile["relationship_min_tier"], "close")
        self.assertEqual(profile["derived_relationship_tier"], "stranger")
        # The evidence itself is untouched.
        self.assertEqual(self.runtime.store.get_relationship(scope_id=SCOPE, observer_role_id="shiroha",
                                                             subject_entity_id=USER).trust, 0.02)

    def test_lowering_the_minimum_restores_the_original_rules(self):
        self.runtime.set_relationship_min_tiers([(SCOPE, USER, "close")])
        self.assertEqual(self.tier(observe=True), RelationshipTier.CLOSE)
        self.runtime.set_relationship_min_tiers([(SCOPE, USER, "stranger")])
        self.assertEqual(self.stored(), "stranger")
        self.assertEqual(self.tier(observe=True), RelationshipTier.STRANGER)
        self.assertEqual(tier_policy(self.tier()).nominal_quota, 0)
        self.assertIsNone(self.runtime.relationship_min_tier(scope_id=SCOPE, subject_entity_id=OTHER))

    def test_earned_closeness_is_not_released_when_the_minimum_drops(self):
        earned = RelationshipState("shiroha", USER, trust=0.6, affection=0.6, attachment=0.4)
        self.runtime.store.save_relationship(earned, scope_id=SCOPE)
        self.runtime.set_relationship_min_tiers([(SCOPE, USER, "romantic_interest")])
        self.assertEqual(self.stored(), "romantic_interest")
        self.runtime.set_relationship_min_tiers([])
        # Above "close" was only the minimum; "close" itself was earned and stays.
        self.assertEqual(self.stored(), "close")
        self.assertEqual(self.tier(), RelationshipTier.CLOSE)

    def test_the_table_is_validated_and_carried_in_config(self):
        with self.assertRaises(ValueError):
            self.runtime.set_relationship_min_tiers([(SCOPE, USER, "very_close")])
        with self.assertRaises(ValueError):
            self.runtime.set_relationship_min_tiers([(SCOPE, USER, "close"), (SCOPE, USER, "stranger")])
        self.runtime.set_relationship_min_tiers([(SCOPE, USER, "acquaintance")])
        self.assertEqual(self.runtime.config.relationship_min_tiers, ((SCOPE, USER, "acquaintance"),))


if __name__ == "__main__":
    unittest.main()
