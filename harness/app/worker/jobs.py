"""Background worker job handlers and startup crash recovery."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, configure_logging
from app.db.models import Run, RunStatus
from app.db.session import create_db_engine, create_session_factory
from app.worker.state_machine import transition_run

logger = structlog.get_logger(__name__)

STUCK_RUN_ERROR = "worker_crashed_before_completion"

RunExecutor = Callable[[Run], dict[str, Any]]


def _default_step4_executor(run: Run) -> dict[str, Any]:
    """Placeholder run executor for Phase 1 Step 4 (replaced by sandbox in Step 5)."""
    return {
        "status": "ok",
        "message": "Run processed by worker (Step 4 placeholder)",
        "task": run.task,
    }


def recover_stuck_runs(db: Session) -> list[uuid.UUID]:
    """Mark any runs left in `running` state after a worker crash as `failed`."""
    stmt = select(Run).where(Run.status == RunStatus.RUNNING.value)
    stuck_runs = list(db.scalars(stmt).all())
    recovered_ids: list[uuid.UUID] = []

    for run in stuck_runs:
        transition_run(db, run, RunStatus.FAILED, error=STUCK_RUN_ERROR)
        recovered_ids.append(run.id)

    if recovered_ids:
        db.commit()
        logger.warning(
            "recovered_stuck_runs",
            count=len(recovered_ids),
            run_ids=[str(rid) for rid in recovered_ids],
        )
    else:
        logger.info("startup_recovery_clean", count=0)

    return recovered_ids


def execute_run(
    db: Session,
    run_id: uuid.UUID,
    *,
    executor: RunExecutor | None = None,
) -> Run:
    """Execute a pending run through `pending -> running -> completed` (or `failed`)."""
    run_fn = executor or _default_step4_executor
    structlog.contextvars.bind_contextvars(run_id=str(run_id))
    try:
        run = db.get(Run, run_id)
        if run is None:
            raise LookupError(f"Run '{run_id}' not found")

        transition_run(db, run, RunStatus.RUNNING)
        db.commit()
        logger.info("run_execution_started", agent_id=str(run.agent_id))

        try:
            output = run_fn(run)
        except Exception as exc:
            db.rollback()
            failed_run = db.get(Run, run_id)
            if failed_run is not None and failed_run.status == RunStatus.RUNNING.value:
                transition_run(db, failed_run, RunStatus.FAILED, error=str(exc))
                db.commit()
            logger.error("run_execution_failed", error=str(exc))
            raise

        transition_run(db, run, RunStatus.COMPLETED, output=output)
        db.commit()
        db.refresh(run)
        logger.info("run_execution_completed", latency_ms=run.total_latency_ms)
        return run
    finally:
        structlog.contextvars.unbind_contextvars("run_id")


def process_run(run_id_str: str) -> str:
    """RQ job entrypoint that loads Settings, executes the run, and returns final status."""
    settings = Settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    session = session_factory()
    try:
        run = execute_run(session, uuid.UUID(run_id_str))
        return run.status
    finally:
        session.close()
        engine.dispose()
