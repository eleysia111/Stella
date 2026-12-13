"""Calendar-day boundaries for ephemeral sharing, separate from quota days."""

from dataclasses import replace
from datetime import datetime, time, timedelta

from ..timezone import get_timezone
from .events import ShareEvent
from .models import parse_time, stamp


def day_window(now: datetime, timezone_name: str) -> tuple[datetime, datetime]:
    local = now.astimezone(get_timezone(timezone_name))
    start = datetime.combine(local.date(), time(), tzinfo=local.tzinfo)
    return start, start + timedelta(days=1)


def current_share(event: ShareEvent, *, now: datetime, timezone_name: str) -> ShareEvent | None:
    start, end = day_window(now, timezone_name)
    occurred = parse_time(event.occurred_at, "share.occurred_at") if event.occurred_at else now
    expiry = min(parse_time(event.expires_at, "share.expires_at"), end) if event.expires_at else end
    if not start <= occurred <= now or occurred >= end or expiry <= now:
        return None
    return replace(event, occurred_at=stamp(occurred), expires_at=stamp(expiry))
