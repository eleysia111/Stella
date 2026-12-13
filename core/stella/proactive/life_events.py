"""Turn deterministic world facts into auditable share candidates."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Sequence

from .events import ShareEvent, ShareEventSource
from .models import ProactiveTarget
from .world import RoleWorld
from .tiers import RelationshipTier
from ..timezone import get_timezone


class RoleLifeEventSource:
    def __init__(self, world: RoleWorld, *, min_share_value: float = 0.35) -> None:
        if not 0 <= min_share_value <= 1:
            raise ValueError("min_share_value must be between 0 and 1")
        self.world = world
        self.min_share_value = min_share_value

    def discover(self, target: ProactiveTarget, *, now: datetime, plan=None) -> Sequence[ShareEvent]:
        return tuple(event for event in self.matured_events(now=now, plan=plan)
                     if event.share_value >= self.min_share_value and now < datetime.fromisoformat(event.expires_at))

    def matured_events(self, *, now: datetime, plan=None) -> tuple[ShareEvent, ...]:
        """Expose today's occurred facts; future activities cannot affect mood."""
        local_zone = get_timezone(self.world.timezone_name)
        local = now.astimezone(local_zone)
        day_key = self.world.day_key_of(local)
        plan = plan or self.world.plan_day(day_key)
        if plan.day_key != day_key:
            raise ValueError("world_plan_logical_day_mismatch")
        slots = {row["id"]: row for row in self.world.data["slot_definition"]}
        logical_date = datetime.fromisoformat(plan.day_key).date()
        day_start = datetime.combine(logical_date, time(), tzinfo=local_zone) + timedelta(minutes=self.world.day_boundary_minute)
        day_end = day_start + timedelta(days=1)
        result = []
        for entry in plan.entries:
            intervals = [(start, end) for start, end in self.world.entry_intervals(entry, plan.day_key) if start <= local]
            if not intervals:
                continue
            start, end = intervals[-1]
            result.append(ShareEvent(
                title=entry.activity_id,
                details=entry.material,
                source=f"world:{self.world.world_id}",
                event_id=f"life:{self.world.world_id}:{entry.entry_id}" + (f":{plan.day_key}" if entry.entry_id.startswith("commitment:") else ""),
                occurred_at=start.isoformat(),
                expires_at=end.isoformat(),
                share_value=entry.share_value,
                tier_floor=entry.tier_floor,
                mood_delta=entry.mood_delta,
                entry_id=entry.entry_id,
            ))
        return tuple(result)

    def followup_hint(self, *, now: datetime, plan=None, relationship_tier: RelationshipTier | None = None) -> str:
        """Only today's currently shareable activities can create a follow-up."""
        hints = self.world.data.get("continuity", {}).get("unfinished_hint", {})
        plan = plan or self.world.plan_day(self.world.day_key_of(now))
        for event in self.discover(ProactiveTarget("world", "world"), now=now, plan=plan):
            if relationship_tier is not None and relationship_tier.rank < RelationshipTier(event.tier_floor).rank:
                continue
            if event.title not in plan.unfinished:
                continue
            hint = str(hints.get(event.title, "")).strip()
            if hint:
                return hint
        return ""


class CompositeShareEventSource:
    """Merge independent Stella-owned event sources with stable deduplication."""

    def __init__(self, *sources: ShareEventSource) -> None:
        self.sources = tuple(source for source in sources if source is not None)

    def discover(self, target: ProactiveTarget, *, now: datetime) -> Sequence[ShareEvent]:
        result: list[ShareEvent] = []
        seen: set[str] = set()
        for source in self.sources:
            for event in source.discover(target, now=now):
                key = event.event_id or f"{event.source}:{event.title}:{event.details}:{event.url}"
                if key in seen:
                    continue
                seen.add(key)
                result.append(event)
        return tuple(result)


__all__ = ["CompositeShareEventSource", "RoleLifeEventSource"]
