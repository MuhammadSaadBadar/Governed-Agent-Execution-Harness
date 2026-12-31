"""Eval suite management and results/trends endpoints (Spec Part G & H)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, cast

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.schemas import (
    EvalResultResponse,
    EvalSuiteCreate,
    EvalSuiteResponse,
    EvalSuiteResultsResponse,
)
from app.db.models import EvalResult, EvalSuite
from app.db.session import get_db
from app.eval.registry import EvaluatorRegistry

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/eval-suites", tags=["evals"])


def get_eval_registry(request: Request) -> EvaluatorRegistry:
    """FastAPI dependency returning the injected EvaluatorRegistry from app state."""
    return cast(EvaluatorRegistry, request.app.state.eval_registry)


@router.post("", response_model=EvalSuiteResponse, status_code=status.HTTP_201_CREATED)
def create_eval_suite(
    payload: EvalSuiteCreate,
    db: Annotated[Session, Depends(get_db)],
    registry: Annotated[EvaluatorRegistry, Depends(get_eval_registry)],
) -> EvalSuiteResponse:
    """Create a validated eval suite with weighted criteria."""
    unknown = [c.evaluator for c in payload.criteria if not registry.has(c.evaluator)]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Unknown evaluator(s): {sorted(set(unknown))}. " f"Available: {registry.names()}"
            ),
        )

    suite = EvalSuite(
        name=payload.name.strip(),
        description=payload.description,
        criteria=[c.model_dump() for c in payload.criteria],
        pass_threshold=Decimal(str(payload.pass_threshold)),
    )
    db.add(suite)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"EvalSuite with name '{suite.name}' already exists",
        ) from exc

    db.refresh(suite)
    logger.info("eval_suite_created", suite_id=str(suite.id), suite_name=suite.name)
    return EvalSuiteResponse.model_validate(suite)


@router.get("", response_model=list[EvalSuiteResponse])
def list_eval_suites(db: Annotated[Session, Depends(get_db)]) -> list[EvalSuiteResponse]:
    """Return all eval suites ordered newest first."""
    suites = db.scalars(select(EvalSuite).order_by(EvalSuite.created_at.desc())).all()
    return [EvalSuiteResponse.model_validate(suite) for suite in suites]


@router.get("/{suite_id}/results", response_model=EvalSuiteResultsResponse)
def get_eval_suite_results(
    suite_id: uuid.UUID,
    db: Annotated[Session, Depends(get_db)],
) -> EvalSuiteResultsResponse:
    """Return historical eval results and pass-rate summary for a suite."""
    suite = db.get(EvalSuite, suite_id)
    if suite is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"EvalSuite '{suite_id}' not found",
        )

    stmt = (
        select(EvalResult)
        .where(EvalResult.suite_id == suite_id)
        .order_by(EvalResult.created_at.desc())
    )
    results = list(db.scalars(stmt).all())
    total_runs = len(results)
    passed_runs = sum(1 for item in results if item.passed)
    pass_rate = round(passed_runs / total_runs, 4) if total_runs > 0 else 0.0
    avg_score = (
        round(sum(float(item.score) for item in results) / total_runs, 4) if total_runs > 0 else 0.0
    )

    return EvalSuiteResultsResponse(
        suite=EvalSuiteResponse.model_validate(suite),
        total_runs=total_runs,
        passed_runs=passed_runs,
        pass_rate=pass_rate,
        avg_score=avg_score,
        results=[EvalResultResponse.model_validate(item) for item in results],
    )
