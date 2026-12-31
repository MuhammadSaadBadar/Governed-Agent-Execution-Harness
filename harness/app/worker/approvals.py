"""Worker-side human approval gate handler and timeout enforcement (Spec Part K Step 9)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import structlog
from sqlalchemy.orm import Session

from app.audit.schemas import EventType
from app.audit.writer import append_event
from app.db.models import Approval, ApprovalStatus, Policy, Run, RunStatus, utc_now
from app.policy.evaluator import ActionSubject, DecisionOutcome, PolicyAction, evaluate
from app.policy.models import PolicyConfig
from app.worker.state_machine import transition_run

logger = structlog.get_logger(__name__)


class ApprovalError(RuntimeError):
    """Base error raised when a human approval gate halts execution."""


class ApprovalRejectedError(ApprovalError):
    """Raised when a human operator rejects an approval-gated action."""


class ApprovalTimeoutError(ApprovalError):
    """Raised when no human decision arrives before `approval_timeout_s` expires."""


def write_approval_response(
    events_dir: Path,
    request_id: str,
    *,
    decision: str,
    approval_id: str,
    decided_by: str,
    reason: str,
) -> Path:
    """Atomically write the decision file polled by the paused sandbox SDK."""
    tmp_path = events_dir / f".approval_response_{request_id}.tmp"
    final_path = events_dir / f"approval_response_{request_id}.json"
    payload = {
        "request_id": request_id,
        "approval_id": approval_id,
        "decision": decision,
        "decided_by": decided_by,
        "reason": reason,
    }
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, final_path)
    return final_path


def handle_approval_request(
    db: Session,
    run: Run,
    policy: Policy,
    events_dir: Path,
    request_path: Path,
    *,
    timeout_s: int,
    poll_interval_s: float = 0.25,
) -> tuple[str, str]:
    """Process one sandbox approval request: pause run, wait for human decision or timeout.

    Returns `(tool_name, decision)` when approved; raises `ApprovalRejectedError` or
    `ApprovalTimeoutError` if rejected or timed out.
    """
    req = json.loads(request_path.read_text(encoding="utf-8"))
    request_id = str(req["request_id"])
    tool_name = str(req["tool"])

    policy_config = PolicyConfig.model_validate(policy.config)
    policy_ref = f"{policy.name}@v{policy.version}"
    decision = evaluate(policy_config, PolicyAction(ActionSubject.TOOL, tool_name))

    if decision.decision == DecisionOutcome.ALLOWED:
        write_approval_response(
            events_dir,
            request_id,
            decision="approved",
            approval_id="",
            decided_by="system",
            reason="allowed by policy",
        )
        return (tool_name, "approved")

    if decision.decision == DecisionOutcome.DENIED:
        write_approval_response(
            events_dir,
            request_id,
            decision="rejected",
            approval_id="",
            decided_by="system",
            reason=decision.reason,
        )
        raise ApprovalRejectedError(f"approval_rejected: {decision.reason}")

    check_event = append_event(
        db,
        run.id,
        event_type=EventType.POLICY_CHECK.value,
        payload={
            "subject": "tool",
            "name": tool_name,
            "decision": DecisionOutcome.REQUIRES_APPROVAL.value,
            "reason": decision.reason,
            "policy": policy_ref,
        },
        policy_decision=DecisionOutcome.REQUIRES_APPROVAL.value,
    )

    approval = Approval(
        run_id=run.id,
        event_id=check_event.id,
        status=ApprovalStatus.PENDING.value,
    )
    db.add(approval)
    db.flush()

    transition_run(db, run, RunStatus.AWAITING_APPROVAL)
    db.commit()
    approval_id = approval.id

    logger.info(
        "approval_requested",
        run_id=str(run.id),
        approval_id=str(approval_id),
        tool=tool_name,
        timeout_s=timeout_s,
    )

    deadline = time.monotonic() + timeout_s
    while True:
        db.expire_all()
        current_approval = db.get(Approval, approval_id)
        if current_approval is None:
            raise ApprovalRejectedError("approval_record_missing")

        if current_approval.status == ApprovalStatus.APPROVED.value:
            active_run = db.get(Run, run.id)
            if active_run is not None:
                transition_run(db, active_run, RunStatus.RUNNING)
                db.commit()
            write_approval_response(
                events_dir,
                request_id,
                decision="approved",
                approval_id=str(approval_id),
                decided_by=current_approval.decided_by or "operator",
                reason=current_approval.reason or "",
            )
            logger.info(
                "approval_granted",
                run_id=str(run.id),
                approval_id=str(approval_id),
                tool=tool_name,
            )
            return (tool_name, "approved")

        if current_approval.status == ApprovalStatus.REJECTED.value:
            write_approval_response(
                events_dir,
                request_id,
                decision="rejected",
                approval_id=str(approval_id),
                decided_by=current_approval.decided_by or "operator",
                reason=current_approval.reason or "rejected",
            )
            logger.warning(
                "approval_rejected",
                run_id=str(run.id),
                approval_id=str(approval_id),
                tool=tool_name,
                reason=current_approval.reason,
            )
            raise ApprovalRejectedError("approval_rejected")

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            current_approval.status = ApprovalStatus.REJECTED.value
            current_approval.decided_by = "system"
            current_approval.decided_at = utc_now()
            current_approval.reason = "approval_timeout"
            append_event(
                db,
                run.id,
                event_type=EventType.HUMAN_DECISION.value,
                payload={
                    "approval_id": str(approval_id),
                    "decision": "rejected",
                    "decided_by": "system",
                    "reason": "approval_timeout",
                },
            )
            db.commit()
            write_approval_response(
                events_dir,
                request_id,
                decision="rejected",
                approval_id=str(approval_id),
                decided_by="system",
                reason="approval_timeout",
            )
            logger.warning(
                "approval_timed_out",
                run_id=str(run.id),
                approval_id=str(approval_id),
                tool=tool_name,
                timeout_s=timeout_s,
            )
            raise ApprovalTimeoutError("approval_timeout")

        time.sleep(min(poll_interval_s, remaining))
