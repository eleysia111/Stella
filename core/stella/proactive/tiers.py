"""Relationship tiers shared by inbound and proactive decisions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..memory.models import RelationshipState


class RelationshipTier(str, Enum):
    STRANGER = "stranger"
    ACQUAINTANCE = "acquaintance"
    CLOSE = "close"
    ROMANTIC_INTEREST = "romantic_interest"
    CONFIRMED_ROMANCE = "confirmed_romance"

    @property
    def rank(self) -> int:
        return {"stranger": 0, "acquaintance": 1, "close": 2, "romantic_interest": 3, "confirmed_romance": 4}[self.value]


@dataclass(frozen=True)
class TierPolicy:
    nominal_quota: int
    hard_cap: int
    min_silence_seconds: int
    allowed_carriers: tuple[str, ...]


_POLICIES = {
    # Manual events are explicit operator/API inputs and therefore do not
    # imply intimacy. Silence/follow-up still require an established thread.
    RelationshipTier.STRANGER: TierPolicy(0, 1, 86_400, ("share_event", "manual")),
    RelationshipTier.ACQUAINTANCE: TierPolicy(1, 2, 21_600, ("share_event", "memory", "scheduled_time", "silence", "followup", "manual")),
    RelationshipTier.CLOSE: TierPolicy(3, 5, 7_200, ("share_event", "memory", "emotion", "companionship", "scheduled_time", "silence", "followup", "manual")),
    RelationshipTier.ROMANTIC_INTEREST: TierPolicy(3, 5, 3_600, ("share_event", "memory", "emotion", "companionship", "scheduled_time", "silence", "followup", "manual")),
    RelationshipTier.CONFIRMED_ROMANCE: TierPolicy(4, 6, 1_800, ("share_event", "memory", "emotion", "companionship", "scheduled_time", "silence", "followup", "manual")),
}


def closeness(relationship: RelationshipState | None) -> float:
    if relationship is None:
        return 0.0
    value = (
        0.35 * relationship.trust
        + 0.30 * relationship.affection
        + 0.25 * relationship.attachment
        + 0.10 * relationship.romantic_attraction
        - 0.25 * max(0.0, relationship.tension)
    )
    return max(0.0, min(1.0, value))


def resolve_tier(
    relationship: RelationshipState | None,
    *,
    relation_status: str = "none",
    override_min_tier: RelationshipTier | None = None,
) -> RelationshipTier:
    score = closeness(relationship)
    if score < 0.15:
        tier = RelationshipTier.STRANGER
    elif score < 0.35:
        tier = RelationshipTier.ACQUAINTANCE
    elif relation_status in {"dating", "partner"}:
        tier = RelationshipTier.CONFIRMED_ROMANCE
    elif relationship is not None and relationship.romantic_attraction >= 0.25:
        tier = RelationshipTier.ROMANTIC_INTEREST
    else:
        tier = RelationshipTier.CLOSE
    if override_min_tier is not None and tier.rank < override_min_tier.rank:
        tier = override_min_tier
    return tier


def tier_policy(tier: RelationshipTier) -> TierPolicy:
    return _POLICIES[tier]


def hysteretic_tier(current: RelationshipTier | None, candidate: RelationshipTier, *, closeness_score: float, pending_tier: RelationshipTier | None, pending_count: int, ever_close: bool, observe_session: bool) -> tuple[RelationshipTier, RelationshipTier | None, int, bool, tuple[str, ...]]:
    """Apply immediate upgrades and three-session, lower-threshold downgrades."""
    floor = RelationshipTier.ACQUAINTANCE if ever_close else RelationshipTier.STRANGER
    if current is None:
        selected = max((candidate, floor), key=lambda item: item.rank)
        return selected, None, 0, ever_close or selected.rank >= RelationshipTier.CLOSE.rank, ("initial",)
    if candidate.rank > current.rank:
        return candidate, None, 0, ever_close or candidate.rank >= RelationshipTier.CLOSE.rank, ("upgrade",)
    if candidate.rank == current.rank:
        return current, None, 0, ever_close, ("stable",)
    below_lower_edge = closeness_score < max(0.0, _threshold(current) - 0.05)
    if not observe_session or not below_lower_edge:
        return current, None if not below_lower_edge else pending_tier, pending_count if below_lower_edge else 0, ever_close, ("downgrade_pending",)
    count = pending_count + 1 if pending_tier is candidate else 1
    if count < 3:
        return current, candidate, count, ever_close, ("downgrade_hysteresis",)
    selected = max((candidate, floor), key=lambda item: item.rank)
    return selected, None, 0, ever_close, ("downgrade_confirmed",)


def _threshold(tier: RelationshipTier) -> float:
    return {
        RelationshipTier.STRANGER: 0.0,
        RelationshipTier.ACQUAINTANCE: 0.15,
        RelationshipTier.CLOSE: 0.35,
        RelationshipTier.ROMANTIC_INTEREST: 0.35,
        RelationshipTier.CONFIRMED_ROMANCE: 0.35,
    }[tier]


__all__ = ["RelationshipTier", "TierPolicy", "closeness", "hysteretic_tier", "resolve_tier", "tier_policy"]
