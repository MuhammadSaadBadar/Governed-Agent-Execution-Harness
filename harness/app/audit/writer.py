"""Append-only audit trail writer for run events."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Event, utc_now


def next_event_seq(db: Session, run_id: uuid.UUID) -> int:
    """Return the next monotonically increasing sequence number for a run."""
    stmt = select(func.max(Event.seq)).where(Event.run_id == run_id)
    current_max = db.scalar(stmt)
    return 1 if current_max is None else int(current_max) + 1


def append_event(
    db: Session,
    run_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    *,
    policy_decision: str | None = None,
    timestamp: datetime | None = None,
) -> Event:
    """Append an immutable audit event to a run's timeline (never updates or deletes)."""
    event = Event(
        run_id=run_id,
        seq=next_event_seq(db, run_id),
        timestamp=timestamp or utc_now(),
        event_type=event_type,
        payload=payload,
        policy_decision=policy_decision,
    )
    db.add(event)
    db.flush()
    return event
