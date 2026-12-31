"""Run submission and inspection endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.routes.evals import get_eval_registry
from app.api.schemas import (
    ApprovalResponse,
    EvalResultResponse,
    EventResponse,
    RunApproveRequest,
    RunCreate,
    RunEvaluateRequest,
    RunResponse,
)
from app.audit.schemas import EventType
from app.audit.writer import append_event
from app.db.models import (
    Agent,
    Approval,
    ApprovalStatus,
    EvalSuite,
    Event,
    Run,
    RunStatus,
    utc_now,
)
from app.db.session import get_db
from app.eval.registry import EvaluatorRegistry
from app.eval.runner import evaluate_run
from app.worker.queue import RunQueue, get_queue
from app.worker.state_machine import transition_run

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/runs", tags=["runs"])


@router.post("", response_model=RunResponse, status_code=status.HTTP_201_CREATED)
def create_run(
    payload: RunCreate,
    db: Annotated[Session, Depends(get_db)],
    queue: Annotated[RunQueue, Depends(get_queue)],
) -> RunResponse:
    """Submit a task for an agent, persist a pending run, and enqueue it for the worker."""
    agent = db.get(Agent, payload.agent_id)
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{payload.agent_id}' not found",
        )

    run = Run(
        agent_id=payload.agent_id,
        task=payload.task,
        status=RunStatus.PENDING.value,
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    try:
        job_id = queue.enqueue_run(run.id)
    except Exception as exc:
        logger.error("run_enqueue_failed", run_id=str(run.id), error=str(exc))
        transition_run(db, run, RunStatus.FAILED, error=f"Failed to enqueue run: {exc}")
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Job queue unavailable; run marked failed",
        ) from exc

    logger.info(
        "run_enqueued",
        run_id=str(run.id),
        agent_id=str(run.agent_id),
        job_id=job_id,
        status=run.status,
    )
    return RunResponse.model_validate(run)


@router.get("", response_model=list[RunResponse])
def list_runs(
    db: Annotated[Session, Depends(get_db)],
    run_status: Annotated[RunStatus | None, Query(alias="status")] = None,
    agent_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[RunResponse]:
    """List runs with optional filtering by status and agent_id."""
    stmt = select(Run).order_by(Run.created_at.desc())
    if run_status is not None:
        stmt = stmt.where(Run.status == run_status.value)
    if agent_id is not None:
        stmt = stmt.where(Run.agent_id == agent_id)

    runs = db.scalars(stmt).all()
    return [RunResponse.model_validate(run) for run in runs]


@router.get("/{run_id}", response_model=RunResponse)
def get_run(
    run_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
) -> RunResponse:
    """Fetch the summary of a single run by ID."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run '{run_id}' not found",
        )
    return RunResponse.model_validate(run)


@router.get("/{run_id}/events", response_model=list[EventResponse])
def get_run_events(
    run_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
) -> list[EventResponse]:
    """Return the full ordered audit event timeline for a run."""
    if db.get(Run, run_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run '{run_id}' not found",
        )

    stmt = select(Event).where(Event.run_id == run_id).order_by(Event.seq.asc())
    events = db.scalars(stmt).all()
    return [EventResponse.model_validate(event) for event in events]


@router.post(
    "/{run_id}/evaluate",
    response_model=EvalResultResponse,
    status_code=status.HTTP_201_CREATED,
)
def trigger_run_evaluation(
    run_id: uuid.UUID,
    payload: RunEvaluateRequest,
    db: Annotated[Session, Depends(get_db)],
    registry: Annotated[EvaluatorRegistry, Depends(get_eval_registry)],
) -> EvalResultResponse:
    """Evaluate a run against the specified eval suite and store the result."""
    if db.get(Run, run_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run '{run_id}' not found",
        )
    if db.get(EvalSuite, payload.suite_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"EvalSuite '{payload.suite_id}' not found",
        )

    result = evaluate_run(db, run_id, payload.suite_id, registry=registry)
    return EvalResultResponse.model_validate(result)


@router.get("/{run_id}/approvals", response_model=list[ApprovalResponse])
def list_run_approvals(
    run_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
) -> list[ApprovalResponse]:
    """List approval records associated with a single run."""
    if db.get(Run, run_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run '{run_id}' not found",
        )
    stmt = select(Approval).where(Approval.run_id == run_id).order_by(Approval.created_at.asc())
    approvals = db.scalars(stmt).all()
    return [ApprovalResponse.model_validate(item) for item in approvals]


@router.post("/{run_id}/approve", response_model=ApprovalResponse)
def decide_run_approval(
    run_id: uuid.UUID,
    payload: RunApproveRequest,
    db: Annotated[Session, Depends(get_db)],
) -> ApprovalResponse:
    """Approve or reject a pending human approval gate for a paused run."""
    run = db.get(Run, run_id)
    if run is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run '{run_id}' not found",
        )

    approval = db.get(Approval, payload.approval_id)
    if approval is None or approval.run_id != run_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Approval '{payload.approval_id}' not found for run '{run_id}'",
        )

    if run.status != RunStatus.AWAITING_APPROVAL.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Run '{run_id}' is in status '{run.status}', not 'awaiting_approval'",
        )

    if approval.status != ApprovalStatus.PENDING.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Approval '{payload.approval_id}' is already '{approval.status}'",
        )

    approval.status = payload.decision
    approval.decided_by = payload.decided_by
    approval.decided_at = utc_now()
    approval.reason = payload.reason

    append_event(
        db,
        run.id,
        event_type=EventType.HUMAN_DECISION.value,
        payload={
            "approval_id": str(approval.id),
            "decision": payload.decision,
            "decided_by": payload.decided_by,
            "reason": payload.reason,
        },
    )
    db.commit()
    db.refresh(approval)

    logger.info(
        "human_approval_recorded",
        run_id=str(run.id),
        approval_id=str(approval.id),
        decision=payload.decision,
        decided_by=payload.decided_by,
    )
    return ApprovalResponse.model_validate(approval)
