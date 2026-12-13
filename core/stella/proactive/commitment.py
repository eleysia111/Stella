"""Explicit commitment ledger; a proposal is not an accepted promise."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Any

from ..memory.models import utc_now


COMMITMENT_STATUSES = {"proposed", "accepted", "at_risk", "kept", "broken", "cancelled", "declined", "deferred"}
TRANSITIONS = {
    "proposed": {"accepted", "declined", "deferred", "cancelled"},
    "accepted": {"at_risk", "kept", "broken", "cancelled"},
    "at_risk": {"accepted", "kept", "broken", "cancelled"},
    "deferred": {"proposed", "accepted", "cancelled"},
}


@dataclass(frozen=True)
class Commitment:
    commitment_id: str
    kind: str
    participants: tuple[str, ...]
    window: tuple[str, str] | None
    place: str | None
    certainty: float
    source_event_id: str
    status: str = "proposed"
    created_at: str = ""
    updated_at: str = ""
    detail: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.status not in COMMITMENT_STATUSES:
            raise ValueError(f"invalid_commitment_status:{self.status}")
        if not self.commitment_id.strip() or not self.participants or not self.source_event_id.strip():
            raise ValueError("commitment identity is incomplete")
        if not 0 <= float(self.certainty) <= 1:
            raise ValueError("commitment certainty must be between 0 and 1")


class CommitmentLedger:
    def __init__(self, store, *, scope_id: str, role_id: str, subject_entity_id: str) -> None:
        self.store, self.scope_id, self.role_id, self.subject_entity_id = store, scope_id, role_id, subject_entity_id

    def propose(self, commitment: Commitment) -> Commitment:
        value = replace(commitment, status="proposed", created_at=commitment.created_at or utc_now(), updated_at=utc_now())
        self.store.save_commitment(value, scope_id=self.scope_id, role_id=self.role_id, subject_entity_id=self.subject_entity_id)
        return value

    def transition(self, commitment_id: str, status: str, *, detail: dict[str, Any] | None = None) -> Commitment:
        if status not in COMMITMENT_STATUSES:
            raise ValueError(f"invalid_commitment_status:{status}")
        current = self.store.get_commitment(commitment_id)
        if current is None or current["scope_id"] != self.scope_id or current["role_id"] != self.role_id or current["subject_entity_id"] != self.subject_entity_id:
            raise KeyError(commitment_id)
        old = current["status"]
        if status != old and status not in TRANSITIONS.get(old, set()):
            raise ValueError(f"invalid_commitment_transition:{old}->{status}")
        self.store.update_commitment_status(commitment_id, status=status, detail=detail or {})
        return Commitment(**self.store.get_commitment(commitment_id)["commitment"])


def detect_commitment_proposal(text: str, *, source_event_id: str, role_id: str, subject_entity_id: str, now: datetime | str | None = None) -> Commitment | None:
    """Conservatively detect a user proposal; acceptance remains explicit."""
    value = str(text or "").strip()
    if not value or not re.search(r"(一起|约|约好|陪我|见面|去.+吧|明天.+吧|后天.+吧)", value):
        return None
    current = _parse_datetime(now)
    day = current.date()
    if "后天" in value:
        day += timedelta(days=2)
    elif "明天" in value:
        day += timedelta(days=1)
    day_key = day.isoformat()
    place_match = re.search(r"去([^，。！？\s]{1,20})", value)
    place = place_match.group(1).rstrip("吧呀呢啊哦呗") if place_match else None
    material = value[:120]
    commitment_id = "commitment_" + hashlib.sha256(f"{source_event_id}:{subject_entity_id}:{material}".encode("utf-8")).hexdigest()[:24]
    return Commitment(
        commitment_id=commitment_id,
        kind="meet" if place or "见面" in value else "promise",
        participants=(role_id, subject_entity_id),
        window=(day_key, day_key),
        place=place,
        certainty=0.75,
        source_event_id=source_event_id,
        detail={"material": material, "detected": True},
    )


def is_explicit_acceptance(text: str) -> bool:
    value = str(text or "").strip()
    if not value or re.search(r"(改天|下次|再说|不行|不要|没空|算了)", value):
        return False
    return bool(re.search(r"(^|[\n。！!？?])\s*(好|嗯|可以|行|好啊|那就|一起去|约好了|答应你)", value))


def _parse_datetime(value: datetime | str | None) -> datetime:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise TypeError("now must be a datetime, ISO timestamp, or None")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("now must include a timezone")
    return parsed.astimezone(timezone.utc)


__all__ = ["COMMITMENT_STATUSES", "Commitment", "CommitmentLedger", "detect_commitment_proposal", "is_explicit_acceptance"]
