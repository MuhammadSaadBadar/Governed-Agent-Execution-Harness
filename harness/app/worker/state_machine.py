"""Run lifecycle state machine enforcing Spec Part B6 transitions."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.orm import Session

from app.audit.writer import append_event
from app.db.models import Run, RunStatus, utc_now

logger = structlog.get_logger(__name__)

VALID_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.AWAITING_APPROVAL}
    ),
    RunStatus.AWAITING_APPROVAL: frozenset({RunStatus.RUNNING, RunStatus.FAILED}),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when an invalid run lifecycle transition is attempted."""

    def __init__(self, from_status: RunStatus, to_status: RunStatus) -> None:
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"Invalid run state transition: '{from_status.value}' -> '{to_status.value}'"
        )


def validate_transition(current: RunStatus, target: RunStatus) -> None:
    """Validate that moving from `current` to `target` is allowed by Spec Part B6."""
    allowed = VALID_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStateTransitionError(current, target)


def _normalize_utc(ts: datetime) -> datetime:
    """Ensure a timestamp is timezone-aware UTC (handles naive SQLite timestamps)."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def transition_run(
    db: Session,
    run: Run,
    target: RunStatus,
    *,
    error: str | None = None,
    output: dict[str, Any] | None = None,
) -> Run:
    """Transition a run to `target`, update timestamps, and emit a `run_lifecycle` event."""
    current = RunStatus(run.status)
    validate_transition(current, target)

    now = utc_now()
    run.status = target.value

    if target == RunStatus.RUNNING and run.started_at is None:
        run.started_at = now
    elif target in (RunStatus.COMPLETED, RunStatus.FAILED):
        run.completed_at = now
        if run.started_at is not None:
            elapsed = now - _normalize_utc(run.started_at)
            run.total_latency_ms = max(0, int(elapsed.total_seconds() * 1000))

    if error is not None:
        run.error = error
    if output is not None:
        run.output = output

    append_event(
        db,
        run.id,
        event_type="run_lifecycle",
        payload={"from": current.value, "to": target.value},
    )

    logger.info(
        "run_status_changed",
        run_id=str(run.id),
        from_status=current.value,
        to_status=target.value,
    )
    return run
