"""Agent registration and listing endpoints."""

from __future__ import annotations

from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.schemas import AgentCreate, AgentResponse
from app.db.models import Agent, Policy
from app.db.session import get_db

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/agents", tags=["agents"])


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED)
def create_agent(
    payload: AgentCreate,
    db: Annotated[Session, Depends(get_db)],
) -> AgentResponse:
    """Register a new supervised agent."""
    if payload.policy_id is not None and db.get(Policy, payload.policy_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Policy '{payload.policy_id}' not found",
        )

    agent = Agent(
        name=payload.name,
        description=payload.description,
        entrypoint=payload.entrypoint,
        framework=payload.framework,
        policy_id=payload.policy_id,
        eval_suite_id=payload.eval_suite_id,
    )
    db.add(agent)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent with name '{payload.name}' already exists",
        ) from exc

    db.refresh(agent)
    logger.info("agent_registered", agent_id=str(agent.id), agent_name=agent.name)
    return AgentResponse.model_validate(agent)


@router.get("", response_model=list[AgentResponse])
def list_agents(db: Annotated[Session, Depends(get_db)]) -> list[AgentResponse]:
    """Return all registered agents ordered newest first."""
    stmt = select(Agent).order_by(Agent.created_at.desc())
    agents = db.scalars(stmt).all()
    return [AgentResponse.model_validate(agent) for agent in agents]
