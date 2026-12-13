from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .timezone import get_timezone


@dataclass(frozen=True)
class LocalTimeContext:
    """A bounded, explicit clock context injected into every model turn."""

    now: datetime
    timezone_name: str

    def __post_init__(self) -> None:
        if self.now.tzinfo is None or self.now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        if not self.timezone_name.strip():
            raise ValueError("timezone_name must be non-empty")

    @property
    def date_text(self) -> str:
        return self.now.strftime("%Y-%m-%d")

    @property
    def time_text(self) -> str:
        return self.now.strftime("%H:%M:%S")

    def render(self) -> str:
        return (
            f"Local date: {self.date_text}\n"
            f"Local time: {self.time_text}\n"
            f"Timezone: {self.timezone_name}"
        )


def resolve_local_time(*, timezone_name: str = "Asia/Shanghai", now: datetime | None = None) -> LocalTimeContext:
    zone = get_timezone(timezone_name)
    current = (now or datetime.now(timezone.utc)).astimezone(zone)
    return LocalTimeContext(current, timezone_name)
