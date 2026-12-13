"""Small, stable capability/status contract used by Stella components.

The service exposes this contract to a future UI and to operators.  A missing
optional integration is therefore represented explicitly instead of being
inferred from an exception or from a private implementation attribute.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping


CAPABILITY_STATES = frozenset({"ready", "disabled", "unavailable", "degraded"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class CapabilityStatus:
    """Auditable state for one externally meaningful capability."""

    name: str
    state: str
    reason: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)
    checked_at: str = field(default_factory=_now)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("capability name must be non-empty")
        if self.state not in CAPABILITY_STATES:
            raise ValueError(f"unsupported capability state: {self.state}")
        if not isinstance(self.reason, str):
            raise ValueError("capability reason must be a string")
        if not isinstance(self.details, Mapping):
            raise ValueError("capability details must be a mapping")
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "reason", self.reason.strip())
        object.__setattr__(self, "details", dict(self.details))

    @property
    def available(self) -> bool:
        return self.state == "ready"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state,
            "available": self.available,
            "reason": self.reason,
            "details": dict(self.details),
            "checked_at": self.checked_at,
        }


def component_capabilities(component: object, *, names: tuple[str, ...]) -> dict[str, CapabilityStatus]:
    """Read a component's status without requiring test doubles to implement it.

    Production components implement ``capability_status``.  A test double or
    third-party adapter that has not adopted the contract is reported as
    degraded, which makes the omission visible in service status and logs.
    """

    method = getattr(component, "capability_status", None)
    if callable(method):
        try:
            raw = method()
        except Exception as exc:
            return {
                name: CapabilityStatus(name, "unavailable", "capability_status_check_failed", {"error_type": type(exc).__name__})
                for name in names
            }
        if not isinstance(raw, Mapping):
            raise TypeError("capability_status must return a mapping")
        result: dict[str, CapabilityStatus] = {}
        for name in names:
            value = raw.get(name)
            if isinstance(value, CapabilityStatus):
                result[name] = value
            elif isinstance(value, Mapping):
                fields = dict(value)
                fields.pop("name", None)
                try:
                    result[name] = CapabilityStatus(name=name, **fields)
                except (TypeError, ValueError):
                    result[name] = CapabilityStatus(name, "unavailable", "capability_status_invalid")
            else:
                result[name] = CapabilityStatus(name, "degraded", "capability_status_missing")
        return result
    return {name: CapabilityStatus(name, "degraded", "capability_status_not_implemented") for name in names}


def report_capabilities(groups: Mapping[str, Mapping[str, CapabilityStatus]]) -> dict[str, Any]:
    """Serialize capability groups and derive a conservative overall state."""

    serialized = {group: {name: status.to_dict() for name, status in values.items()} for group, values in groups.items()}
    statuses = [status.state for values in groups.values() for status in values.values()]
    if not statuses:
        overall = "unavailable"
    elif all(state == "ready" for state in statuses):
        overall = "ready"
    elif any(state == "unavailable" for state in statuses):
        overall = "unavailable"
    else:
        overall = "degraded"
    return {"overall": overall, "groups": serialized}


__all__ = ["CAPABILITY_STATES", "CapabilityStatus", "component_capabilities", "report_capabilities"]
