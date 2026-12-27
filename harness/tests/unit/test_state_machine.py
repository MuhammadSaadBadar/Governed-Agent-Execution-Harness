"""Unit tests for the run lifecycle state machine (Spec Part B6)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Agent, Event, Run, RunStatus
from app.worker.state_machine import (
    InvalidStateTransitionError,
    transition_run,
    validate_transition,
)


@pytest.mark.parametrize(
    ("from_status", "to_status"),
    [
        (RunStatus.PENDING, RunStatus.RUNNING),
        (RunStatus.PENDING, RunStatus.FAILED),
        (RunStatus.RUNNING, RunStatus.COMPLETED),
        (RunStatus.RUNNING, RunStatus.FAILED),
        (RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL),
        (RunStatus.AWAITING_APPROVAL, RunStatus.RUNNING),
        (RunStatus.AWAITING_APPROVAL, RunStatus.FAILED),
    ],
)
def test_valid_transitions_allowed(from_status: RunStatus, to_status: RunStatus) -> None:
    """All Spec Part B6 transitions pass validation."""
    validate_transition(from_status, to_status)


@pytest.mark.parametrize(
    ("from_status", "to_status"),
    [
        (RunStatus.PENDING, RunStatus.PENDING),
        (RunStatus.PENDING, RunStatus.COMPLETED),
        (RunStatus.PENDING, RunStatus.AWAITING_APPROVAL),
        (RunStatus.RUNNING, RunStatus.PENDING),
        (RunStatus.RUNNING, RunStatus.RUNNING),
        (RunStatus.AWAITING_APPROVAL, RunStatus.PENDING),
        (RunStatus.AWAITING_APPROVAL, RunStatus.COMPLETED),
        (RunStatus.AWAITING_APPROVAL, RunStatus.AWAITING_APPROVAL),
        (RunStatus.COMPLETED, RunStatus.RUNNING),
        (RunStatus.COMPLETED, RunStatus.FAILED),
        (RunStatus.COMPLETED, RunStatus.PENDING),
        (RunStatus.FAILED, RunStatus.RUNNING),
        (RunStatus.FAILED, RunStatus.COMPLETED),
        (RunStatus.FAILED, RunStatus.PENDING),
    ],
)
def test_invalid_transitions_rejected(from_status: RunStatus, to_status: RunStatus) -> None:
    """Disallowed transitions and transitions out of terminal states raise an error."""
    with pytest.raises(InvalidStateTransitionError) as exc_info:
        validate_transition(from_status, to_status)

    assert exc_info.value.from_status == from_status
    assert exc_info.value.to_status == to_status


def test_transition_run_updates_timestamps_and_emits_lifecycle_events(db_session: Session) -> None:
    """transition_run updates run metadata and appends sequential run_lifecycle events."""
    agent = Agent(name="sm-agent", entrypoint="mock_agent.py")
    db_session.add(agent)
    db_session.flush()

    run = Run(agent_id=agent.id, task="test transitions", status=RunStatus.PENDING.value)
    db_session.add(run)
    db_session.flush()

    transition_run(db_session, run, RunStatus.RUNNING)
    assert run.status == RunStatus.RUNNING.value
    assert run.started_at is not None
    assert run.completed_at is None

    transition_run(db_session, run, RunStatus.AWAITING_APPROVAL)
    assert run.status == RunStatus.AWAITING_APPROVAL.value

    transition_run(db_session, run, RunStatus.RUNNING)
    transition_run(db_session, run, RunStatus.COMPLETED, output={"answer": "ok"})
    db_session.commit()

    assert run.status == RunStatus.COMPLETED.value
    assert run.completed_at is not None
    assert run.total_latency_ms is not None
    assert run.total_latency_ms >= 0
    assert run.output == {"answer": "ok"}

    events = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    assert [e.seq for e in events] == [1, 2, 3, 4]
    assert all(e.event_type == "run_lifecycle" for e in events)
    assert [e.payload for e in events] == [
        {"from": "pending", "to": "running"},
        {"from": "running", "to": "awaiting_approval"},
        {"from": "awaiting_approval", "to": "running"},
        {"from": "running", "to": "completed"},
    ]

    with pytest.raises(InvalidStateTransitionError):
        transition_run(db_session, run, RunStatus.FAILED)
