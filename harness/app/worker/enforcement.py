"""Authoritative worker-side policy enforcement and SDK re-validation (Spec Part K Step 7)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import structlog
from sqlalchemy.orm import Session

from app.audit.ingestor import parse_event_line
from app.audit.schemas import EventType
from app.audit.writer import append_event
from app.db.models import Event, Policy
from app.policy.evaluator import (
    ActionSubject,
    DecisionOutcome,
    PolicyAction,
    RunUsage,
    evaluate,
)
from app.policy.models import PolicyConfig

logger = structlog.get_logger(__name__)


class PolicyViolationError(RuntimeError):
    """Raised when authoritative policy enforcement aborts a run."""

    def __init__(
        self,
        reason: str,
        *,
        violations: list[str] | None = None,
        discrepancies: list[str] | None = None,
    ) -> None:
        self.reason = reason
        self.violations = violations or []
        self.discrepancies = discrepancies or []
        super().__init__(reason)


@dataclass
class EnforcementSummary:
    """Result of authoritatively evaluating and ingesting a run's sandbox events."""

    ingested_events: list[Event] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    discrepancies: list[str] = field(default_factory=list)
    abort_reason: str | None = None
    total_cost_usd: Decimal = Decimal("0")


def _set_abort_reason(current: str | None, candidate: str) -> str:
    """Preserve `limit_exceeded` priority if already triggered, else record candidate."""
    if current == "limit_exceeded":
        return current
    return candidate


def enforce_and_ingest_events(
    db: Session,
    run_id: uuid.UUID,
    events_file: Path,
    policy: Policy,
    *,
    abort_on_deny: bool = True,
    runtime_s: float = 0.0,
    approved_tools: set[str] | None = None,
) -> EnforcementSummary:
    """Validate, authoritatively evaluate, and persist all sandbox events under a policy.

    Every tool and model action produces a `policy_check` audit event (including
    `allowed` decisions). Any discrepancy where an untrusted sandbox bypassed SDK
    pre-checks is flagged as a violation and always aborts the run.
    """
    policy_config = PolicyConfig.model_validate(policy.config)
    policy_ref = f"{policy.name}@v{policy.version}"
    summary = EnforcementSummary()
    human_approved = approved_tools or set()

    tool_calls = 0
    cost_usd = Decimal("0")

    if events_file.exists():
        with events_file.open("r", encoding="utf-8") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue

                record = parse_event_line(stripped, line_number)

                if record.event_type == EventType.TOOL_CALL:
                    tool_name = str(record.payload["tool"])
                    usage = RunUsage(
                        cost_usd=float(cost_usd),
                        tool_calls=tool_calls,
                        runtime_s=runtime_s,
                    )
                    decision = evaluate(
                        policy_config,
                        PolicyAction(ActionSubject.TOOL, tool_name, usage),
                    )

                    was_human_approved = (
                        decision.decision == DecisionOutcome.REQUIRES_APPROVAL
                        and tool_name in human_approved
                    )
                    effective_decision = (
                        DecisionOutcome.ALLOWED if was_human_approved else decision.decision
                    )
                    effective_reason = (
                        "approved by human operator" if was_human_approved else decision.reason
                    )

                    claimed_allowed = record.policy_decision == DecisionOutcome.ALLOWED.value
                    executed_in_sandbox = record.payload.get("status") == "ok"
                    is_discrepancy = (
                        effective_decision == DecisionOutcome.DENIED
                        and (claimed_allowed or executed_in_sandbox)
                    ) or (
                        effective_decision == DecisionOutcome.REQUIRES_APPROVAL
                        and (claimed_allowed or executed_in_sandbox)
                    )

                    reason_text = effective_reason
                    if is_discrepancy:
                        discrepancy_msg = (
                            f"SDK discrepancy on tool '{tool_name}': "
                            f"worker={effective_decision.value}, "
                            f"sandbox_claim={record.policy_decision}, "
                            f"sandbox_status={record.payload.get('status')}"
                        )
                        summary.discrepancies.append(discrepancy_msg)
                        reason_text = f"{effective_reason} (sdk discrepancy)"
                        logger.warning(
                            "policy_sdk_discrepancy",
                            run_id=str(run_id),
                            subject="tool",
                            name=tool_name,
                            worker_decision=effective_decision.value,
                            sandbox_claim=record.policy_decision,
                            sandbox_status=record.payload.get("status"),
                        )

                    check_event = append_event(
                        db,
                        run_id,
                        event_type=EventType.POLICY_CHECK.value,
                        payload={
                            "subject": "tool",
                            "name": tool_name,
                            "decision": effective_decision.value,
                            "reason": reason_text,
                            "policy": policy_ref,
                        },
                        policy_decision=effective_decision.value,
                    )
                    summary.ingested_events.append(check_event)

                    action_event = append_event(
                        db,
                        run_id,
                        event_type=record.event_type.value,
                        payload=record.payload,
                        policy_decision=effective_decision.value,
                        timestamp=record.timestamp,
                    )
                    summary.ingested_events.append(action_event)
                    tool_calls += 1

                    if effective_decision == DecisionOutcome.DENIED:
                        summary.violations.append(f"tool:{tool_name}:{effective_reason}")
                        if effective_reason == "limit_exceeded":
                            summary.abort_reason = _set_abort_reason(
                                summary.abort_reason, "limit_exceeded"
                            )
                        elif abort_on_deny or is_discrepancy:
                            summary.abort_reason = _set_abort_reason(
                                summary.abort_reason, "policy_denied"
                            )
                    elif is_discrepancy:
                        summary.violations.append(f"tool:{tool_name}:sdk_discrepancy")
                        summary.abort_reason = _set_abort_reason(
                            summary.abort_reason, "policy_denied"
                        )

                elif record.event_type == EventType.MODEL_CALL:
                    model_name = str(record.payload["model"])
                    call_cost = Decimal(str(record.payload["cost_usd"]))
                    projected_cost = cost_usd + call_cost
                    usage = RunUsage(
                        cost_usd=float(projected_cost),
                        tool_calls=tool_calls,
                        runtime_s=runtime_s,
                    )
                    decision = evaluate(
                        policy_config,
                        PolicyAction(ActionSubject.MODEL, model_name, usage),
                    )

                    claimed_allowed = record.policy_decision == DecisionOutcome.ALLOWED.value
                    executed_tokens = (
                        int(record.payload.get("prompt_tokens", 0)) > 0
                        or int(record.payload.get("completion_tokens", 0)) > 0
                    )
                    is_discrepancy = decision.decision == DecisionOutcome.DENIED and (
                        claimed_allowed or executed_tokens
                    )

                    reason_text = decision.reason
                    if is_discrepancy:
                        discrepancy_msg = (
                            f"SDK discrepancy on model '{model_name}': "
                            f"worker={decision.decision.value}, "
                            f"sandbox_claim={record.policy_decision}"
                        )
                        summary.discrepancies.append(discrepancy_msg)
                        reason_text = f"{decision.reason} (sdk discrepancy)"
                        logger.warning(
                            "policy_sdk_discrepancy",
                            run_id=str(run_id),
                            subject="model",
                            name=model_name,
                            worker_decision=decision.decision.value,
                            sandbox_claim=record.policy_decision,
                        )

                    check_event = append_event(
                        db,
                        run_id,
                        event_type=EventType.POLICY_CHECK.value,
                        payload={
                            "subject": "model",
                            "name": model_name,
                            "decision": decision.decision.value,
                            "reason": reason_text,
                            "policy": policy_ref,
                        },
                        policy_decision=decision.decision.value,
                    )
                    summary.ingested_events.append(check_event)

                    action_event = append_event(
                        db,
                        run_id,
                        event_type=record.event_type.value,
                        payload=record.payload,
                        policy_decision=decision.decision.value,
                        timestamp=record.timestamp,
                    )
                    summary.ingested_events.append(action_event)
                    cost_usd = projected_cost

                    if decision.decision == DecisionOutcome.DENIED:
                        summary.violations.append(f"model:{model_name}:{decision.reason}")
                        if decision.reason == "limit_exceeded":
                            summary.abort_reason = _set_abort_reason(
                                summary.abort_reason, "limit_exceeded"
                            )
                        elif abort_on_deny or is_discrepancy:
                            summary.abort_reason = _set_abort_reason(
                                summary.abort_reason, "policy_denied"
                            )
                else:
                    event = append_event(
                        db,
                        run_id,
                        event_type=record.event_type.value,
                        payload=record.payload,
                        policy_decision=record.policy_decision,
                        timestamp=record.timestamp,
                    )
                    summary.ingested_events.append(event)

    if (
        policy_config.limits.max_runtime_s is not None
        and runtime_s > policy_config.limits.max_runtime_s
        and summary.abort_reason != "limit_exceeded"
    ):
        limit_event = append_event(
            db,
            run_id,
            event_type=EventType.POLICY_CHECK.value,
            payload={
                "subject": "cost",
                "name": "max_runtime_s",
                "decision": DecisionOutcome.DENIED.value,
                "reason": "limit_exceeded",
                "policy": policy_ref,
            },
            policy_decision=DecisionOutcome.DENIED.value,
        )
        summary.ingested_events.append(limit_event)
        summary.violations.append("limit:max_runtime_s:limit_exceeded")
        summary.abort_reason = "limit_exceeded"

    summary.total_cost_usd = cost_usd
    logger.info(
        "policy_enforcement_finished",
        run_id=str(run_id),
        policy=policy_ref,
        events=len(summary.ingested_events),
        violations=len(summary.violations),
        discrepancies=len(summary.discrepancies),
        abort_reason=summary.abort_reason,
    )
    return summary
