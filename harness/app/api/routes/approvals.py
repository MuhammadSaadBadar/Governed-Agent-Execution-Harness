"""Approval queue inspection endpoints (Spec Part G & J)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.schemas import ApprovalResponse
from app.db.models import Approval, ApprovalStatus
from app.db.session import get_db

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=list[ApprovalResponse])
def list_approvals(
    db: Annotated[Session, Depends(get_db)],
    approval_status: Annotated[ApprovalStatus | None, Query(alias="status")] = None,
    run_id: Annotated[uuid.UUID | None, Query()] = None,
) -> list[ApprovalResponse]:
    """List approval requests with optional status and run_id filters."""
    stmt = select(Approval).order_by(Approval.created_at.desc())
    if approval_status is not None:
        stmt = stmt.where(Approval.status == approval_status.value)
    if run_id is not None:
        stmt = stmt.where(Approval.run_id == run_id)

    approvals = db.scalars(stmt).all()
    return [ApprovalResponse.model_validate(item) for item in approvals]
