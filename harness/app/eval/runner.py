"""Eval suite runner computing weighted scores and persisting EvalResult rows."""

from __future__ import annotations

import uuid
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import EvalResult, EvalSuite, Event, Run
from app.eval.interface import RunRecord
from app.eval.registry import EvaluatorRegistry

logger = structlog.get_logger(__name__)

FOUR_PLACES = Decimal("0.0001")


def _build_run_record(db: Session, run: Run) -> RunRecord:
    """Build a read-only RunRecord including ordered audit events."""
    events = list(
        db.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq.asc())).all()
    )
    serialized_events: list[dict[str, Any]] = [
        {
            "seq": evt.seq,
            "event_type": evt.event_type,
            "payload": evt.payload,
            "policy_decision": evt.policy_decision,
        }
        for evt in events
    ]
    return RunRecord(
        run_id=run.id,
        task=run.task,
        status=run.status,
        output=run.output,
        events=serialized_events,
    )


def evaluate_run(
    db: Session,
    run_id: uuid.UUID,
    suite_id: uuid.UUID,
    *,
    registry: EvaluatorRegistry,
) -> EvalResult:
    """Run every criterion in `suite_id` against `run_id` and store an EvalResult."""
    run = db.get(Run, run_id)
    if run is None:
        raise LookupError(f"Run '{run_id}' not found")

    suite = db.get(EvalSuite, suite_id)
    if suite is None:
        raise LookupError(f"EvalSuite '{suite_id}' not found")

    if not suite.criteria:
        raise ValueError(f"EvalSuite '{suite.name}' has no criteria")

    record = _build_run_record(db, run)
    total_weight = Decimal("0")
    weighted_sum = Decimal("0")
    criterion_details: list[dict[str, Any]] = []

    for criterion in suite.criteria:
        evaluator_name = str(criterion["evaluator"])
        weight = Decimal(str(criterion.get("weight", 1)))
        config = dict(criterion.get("config") or {})

        evaluator = registry.get(evaluator_name)
        outcome = evaluator.evaluate(record, config)

        total_weight += weight
        weighted_sum += Decimal(str(outcome.score)) * weight
        criterion_details.append(
            {
                "evaluator": evaluator_name,
                "weight": float(weight),
                "passed": outcome.passed,
                "score": round(outcome.score, 4),
                "reason": outcome.reason,
                "details": outcome.details,
            }
        )

    final_score = (weighted_sum / total_weight).quantize(FOUR_PLACES, rounding=ROUND_HALF_UP)
    threshold = Decimal(str(suite.pass_threshold))
    passed = final_score >= threshold

    eval_result = EvalResult(
        run_id=run.id,
        suite_id=suite.id,
        passed=passed,
        score=final_score,
        details={
            "suite_name": suite.name,
            "pass_threshold": float(threshold),
            "criteria": criterion_details,
        },
    )
    db.add(eval_result)
    db.commit()
    db.refresh(eval_result)

    logger.info(
        "run_evaluated",
        run_id=str(run.id),
        suite_id=str(suite.id),
        suite_name=suite.name,
        score=float(eval_result.score),
        passed=eval_result.passed,
    )
    return eval_result
