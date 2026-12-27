"""Run submission and inspection endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import RunCreate, RunResponse
from app.db.models import Agent, Run, RunStatus
from app.db.session import get_db

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/runs", tags=["runs"])


@router.post("", response_model=RunResponse, status_code=status.HTTP_201_CREATED)
def create_run(
    payload: RunCreate,
    db: Annotated[Session, Depends(get_db)],
) -> RunResponse:
    """Submit a task for an agent and persist a new pending run."""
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

    logger.info("run_created", run_id=str(run.id), agent_id=str(run.agent_id), status=run.status)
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
