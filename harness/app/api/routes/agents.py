"""Agent registration and listing endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.schemas import (
    AgentCreate,
    AgentEvalSuiteAttach,
    AgentPolicyAttach,
    AgentResponse,
)
from app.db.models import Agent, EvalSuite, Policy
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
    if payload.eval_suite_id is not None and db.get(EvalSuite, payload.eval_suite_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"EvalSuite '{payload.eval_suite_id}' not found",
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


@router.put("/{agent_id}/policy", response_model=AgentResponse)
def attach_agent_policy(
    agent_id: uuid.UUID,
    payload: AgentPolicyAttach,
    db: Annotated[Session, Depends(get_db)],
) -> AgentResponse:
    """Attach an existing policy version to a registered agent."""
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found",
        )

    if db.get(Policy, payload.policy_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Policy '{payload.policy_id}' not found",
        )

    agent.policy_id = payload.policy_id
    db.commit()
    db.refresh(agent)
    logger.info(
        "agent_policy_attached",
        agent_id=str(agent.id),
        policy_id=str(agent.policy_id),
    )
    return AgentResponse.model_validate(agent)


@router.put("/{agent_id}/eval-suite", response_model=AgentResponse)
def attach_agent_eval_suite(
    agent_id: uuid.UUID,
    payload: AgentEvalSuiteAttach,
    db: Annotated[Session, Depends(get_db)],
) -> AgentResponse:
    """Attach an existing eval suite to a registered agent for auto-evaluation."""
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Agent '{agent_id}' not found",
        )

    if db.get(EvalSuite, payload.eval_suite_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"EvalSuite '{payload.eval_suite_id}' not found",
        )

    agent.eval_suite_id = payload.eval_suite_id
    db.commit()
    db.refresh(agent)
    logger.info(
        "agent_eval_suite_attached",
        agent_id=str(agent.id),
        eval_suite_id=str(agent.eval_suite_id),
    )
    return AgentResponse.model_validate(agent)
