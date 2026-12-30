"""Versioned policy creation and lookup endpoints (Spec Part E & G)."""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.schemas import PolicyResponse
from app.db.models import Policy
from app.db.session import get_db
from app.policy.loader import PolicyLoadError, load_policy_from_text

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/policies", tags=["policies"])


@router.post("", response_model=PolicyResponse, status_code=status.HTTP_201_CREATED)
async def create_policy(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
) -> PolicyResponse:
    """Validate and persist a new immutable policy version (accepts JSON or YAML)."""
    raw_bytes = await request.body()
    try:
        raw_text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Policy body must be valid UTF-8 encoded JSON or YAML",
        ) from exc

    try:
        doc = load_policy_from_text(raw_text)
    except PolicyLoadError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc

    current_max = db.scalar(select(func.max(Policy.version)).where(Policy.name == doc.name))
    next_version = 1 if current_max is None else int(current_max) + 1

    policy = Policy(
        name=doc.name,
        version=next_version,
        config=doc.to_config().model_dump(),
    )
    db.add(policy)
    db.commit()
    db.refresh(policy)

    logger.info(
        "policy_created",
        policy_id=str(policy.id),
        policy_name=policy.name,
        version=policy.version,
    )
    return PolicyResponse.model_validate(policy)


@router.get("", response_model=list[PolicyResponse])
def list_policies(
    db: Annotated[Session, Depends(get_db)],
    name: Annotated[str | None, Query()] = None,
) -> list[PolicyResponse]:
    """List policies ordered by name ascending and version descending."""
    stmt = select(Policy).order_by(Policy.name.asc(), Policy.version.desc())
    if name is not None:
        stmt = stmt.where(Policy.name == name)

    policies = db.scalars(stmt).all()
    return [PolicyResponse.model_validate(policy) for policy in policies]


@router.get("/{policy_id}", response_model=PolicyResponse)
def get_policy(
    policy_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
) -> PolicyResponse:
    """Fetch a single policy version by ID."""
    policy = db.get(Policy, policy_id)
    if policy is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Policy '{policy_id}' not found",
        )
    return PolicyResponse.model_validate(policy)
