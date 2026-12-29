"""Unit tests for worker run execution and startup crash recovery."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Agent, Event, Run, RunStatus
from app.worker.jobs import STUCK_RUN_ERROR, execute_run, recover_stuck_runs
from app.worker.state_machine import transition_run


def _create_agent_and_run(db: Session, *, name: str = "worker-agent", task: str = "demo") -> Run:
    agent = Agent(name=name, entrypoint="agents/mock_agent/main.py")
    db.add(agent)
    db.flush()

    run = Run(agent_id=agent.id, task=task, status=RunStatus.PENDING.value)
    db.add(run)
    db.commit()
    return run


def test_execute_run_completes_and_logs_lifecycle_events(db_session: Session) -> None:
    """execute_run transitions pending -> running -> completed with output and events."""
    run = _create_agent_and_run(db_session, name="exec-agent", task="hello world")

    completed = execute_run(
        db_session,
        run.id,
        executor=lambda active_run: {"status": "ok", "task": active_run.task},
    )

    assert completed.status == RunStatus.COMPLETED.value
    assert completed.started_at is not None
    assert completed.completed_at is not None
    assert completed.total_latency_ms is not None
    assert completed.output is not None
    assert completed.output["task"] == "hello world"
    assert completed.error is None

    events = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    assert [e.payload for e in events] == [
        {"from": "pending", "to": "running"},
        {"from": "running", "to": "completed"},
    ]


def test_execute_run_marks_failed_on_executor_error(db_session: Session) -> None:
    """An exception inside the executor transitions the run to failed and propagates."""
    run = _create_agent_and_run(db_session, name="failing-agent")

    def _boom(_run: Run) -> dict[str, str]:
        raise RuntimeError("sandbox crashed")

    with pytest.raises(RuntimeError, match="sandbox crashed"):
        execute_run(db_session, run.id, executor=_boom)

    db_session.expire_all()
    failed = db_session.get(Run, run.id)
    assert failed is not None
    assert failed.status == RunStatus.FAILED.value
    assert failed.error == "sandbox crashed"
    assert failed.completed_at is not None

    events = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    assert [e.payload for e in events] == [
        {"from": "pending", "to": "running"},
        {"from": "running", "to": "failed"},
    ]


def test_execute_run_raises_for_missing_run(db_session: Session) -> None:
    """execute_run fails loudly when given an unknown run ID."""
    with pytest.raises(LookupError):
        execute_run(db_session, uuid.uuid4())


def test_recover_stuck_runs_marks_only_running_runs_failed(db_session: Session) -> None:
    """Startup crash recovery fails stuck `running` runs without touching other states."""
    agent = Agent(name="recovery-agent", entrypoint="mock_agent.py")
    db_session.add(agent)
    db_session.flush()

    pending_run = Run(agent_id=agent.id, task="still pending", status=RunStatus.PENDING.value)
    stuck_run = Run(agent_id=agent.id, task="crashed mid-run", status=RunStatus.PENDING.value)
    done_run = Run(agent_id=agent.id, task="already done", status=RunStatus.PENDING.value)
    db_session.add_all([pending_run, stuck_run, done_run])
    db_session.flush()

    transition_run(db_session, stuck_run, RunStatus.RUNNING)
    transition_run(db_session, done_run, RunStatus.RUNNING)
    transition_run(db_session, done_run, RunStatus.COMPLETED, output={"ok": True})
    db_session.commit()

    recovered_ids = recover_stuck_runs(db_session)

    assert recovered_ids == [stuck_run.id]
    db_session.expire_all()

    refreshed_pending = db_session.get(Run, pending_run.id)
    refreshed_stuck = db_session.get(Run, stuck_run.id)
    refreshed_done = db_session.get(Run, done_run.id)

    assert refreshed_pending is not None and refreshed_pending.status == RunStatus.PENDING.value
    assert refreshed_done is not None and refreshed_done.status == RunStatus.COMPLETED.value
    assert refreshed_stuck is not None
    assert refreshed_stuck.status == RunStatus.FAILED.value
    assert refreshed_stuck.error == STUCK_RUN_ERROR
    assert refreshed_stuck.completed_at is not None
