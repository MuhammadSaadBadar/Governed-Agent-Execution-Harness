"""Unit tests for SQLAlchemy schema constraints, indexes, and Alembic migrations."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Agent, Event, Policy, Run, RunStatus

HARNESS_DIR = Path(__file__).resolve().parents[2]


def test_core_tables_and_indexes_exist(db_engine: Engine) -> None:
    """Verify required core, eval, and approval tables and Part D2 indexes exist."""
    inspector = inspect(db_engine)
    tables = set(inspector.get_table_names())
    assert {
        "policies",
        "agents",
        "runs",
        "events",
        "eval_suites",
        "eval_results",
        "approvals",
    }.issubset(tables)

    run_indexes = {idx["name"] for idx in inspector.get_indexes("runs")}
    assert "ix_runs_status" in run_indexes
    assert "ix_runs_agent_id_started_at" in run_indexes

    event_indexes = {idx["name"] for idx in inspector.get_indexes("events")}
    assert "ix_events_run_id_seq" in event_indexes

    eval_indexes = {idx["name"] for idx in inspector.get_indexes("eval_results")}
    assert "ix_eval_results_run_id" in eval_indexes

    approval_indexes = {idx["name"] for idx in inspector.get_indexes("approvals")}
    assert "ix_approvals_run_id_status" in approval_indexes


def test_policy_name_version_unique_constraint(db_session: Session) -> None:
    """Reject duplicate (name, version) policy records."""
    db_session.add(Policy(name="basic-policy", version=1, config={"tools": {"allow": []}}))
    db_session.commit()

    db_session.add(Policy(name="basic-policy", version=1, config={"tools": {"allow": []}}))
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_event_run_id_seq_unique_constraint(db_session: Session) -> None:
    """Reject duplicate (run_id, seq) audit events within the same run."""
    agent = Agent(name="audit-test-agent", entrypoint="mock_agent.py")
    db_session.add(agent)
    db_session.flush()

    run = Run(agent_id=agent.id, task="check audit ordering", status=RunStatus.PENDING.value)
    db_session.add(run)
    db_session.flush()

    db_session.add(
        Event(
            run_id=run.id,
            seq=1,
            event_type="run_lifecycle",
            payload={"from": "pending", "to": "running"},
        )
    )
    db_session.commit()

    db_session.add(
        Event(
            run_id=run.id,
            seq=1,
            event_type="tool_call",
            payload={"tool": "http_get"},
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_alembic_upgrade_and_downgrade_roundtrip(tmp_path: Path) -> None:
    """Verify the initial Alembic migration applies and rolls back cleanly."""
    db_path = tmp_path / "alembic_test.db"
    alembic_cfg = Config(str(HARNESS_DIR / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(HARNESS_DIR / "app" / "db" / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")

    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")
