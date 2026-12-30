"""Pure, side-effect-free policy evaluation engine (Spec Part E2 & E3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from app.policy.models import PolicyConfig, PolicyLimits


class DecisionOutcome(StrEnum):
    """Possible outcomes of evaluating an action against a policy."""

    ALLOWED = "allowed"
    DENIED = "denied"
    REQUIRES_APPROVAL = "requires_approval"


class ActionSubject(StrEnum):
    """Types of agent actions subject to policy evaluation."""

    TOOL = "tool"
    MODEL = "model"
    COST = "cost"


@dataclass(frozen=True)
class RunUsage:
    """Cumulative resource usage observed so far in a run."""

    cost_usd: float = 0.0
    tool_calls: int = 0
    runtime_s: float = 0.0


@dataclass(frozen=True)
class PolicyAction:
    """Normalized action passed into `evaluate(policy, action)`."""

    subject: ActionSubject
    name: str
    usage: RunUsage = field(default_factory=RunUsage)


@dataclass(frozen=True)
class Decision:
    """Result of evaluating a single action against a policy."""

    decision: DecisionOutcome
    reason: str
    detail: str | None = None


def _check_limits(limits: PolicyLimits, action: PolicyAction) -> Decision | None:
    """Return a `limit_exceeded` denial if any configured run limit is exceeded."""
    usage = action.usage

    if limits.max_cost_per_run_usd is not None and usage.cost_usd > limits.max_cost_per_run_usd:
        return Decision(
            decision=DecisionOutcome.DENIED,
            reason="limit_exceeded",
            detail=(
                f"cost_usd {usage.cost_usd:.6f} exceeds "
                f"max_cost_per_run_usd {limits.max_cost_per_run_usd:.6f}"
            ),
        )

    if limits.max_runtime_s is not None and usage.runtime_s > limits.max_runtime_s:
        return Decision(
            decision=DecisionOutcome.DENIED,
            reason="limit_exceeded",
            detail=f"runtime_s {usage.runtime_s} exceeds max_runtime_s {limits.max_runtime_s}",
        )

    if limits.max_tool_calls is not None:
        if (
            action.subject == ActionSubject.TOOL and usage.tool_calls >= limits.max_tool_calls
        ) or usage.tool_calls > limits.max_tool_calls:
            return Decision(
                decision=DecisionOutcome.DENIED,
                reason="limit_exceeded",
                detail=(
                    f"tool_calls {usage.tool_calls} exceeds "
                    f"max_tool_calls {limits.max_tool_calls}"
                ),
            )

    return None


def evaluate(policy: PolicyConfig, action: PolicyAction) -> Decision:
    """Evaluate an action against a policy using the exact Spec Part E2 algorithm.

    This function is strictly pure (no I/O or mutation):
    1. Enforce run limits first -> `denied` with reason `limit_exceeded`.
    2. For `tool`: `deny` -> `require_approval` -> `allow` -> default `denied`.
    3. For `model`: `models.allow` -> `allowed`, else default `denied`.
    4. For `cost`: `allowed` if within `limits.max_cost_per_run_usd`.
    """
    limit_decision = _check_limits(policy.limits, action)
    if limit_decision is not None:
        return limit_decision

    if action.subject == ActionSubject.TOOL:
        tool_name = action.name
        if tool_name in policy.tools.deny:
            return Decision(
                decision=DecisionOutcome.DENIED,
                reason="tool in deny list",
                detail=f"tool '{tool_name}' is explicitly denied",
            )
        if tool_name in policy.tools.require_approval:
            return Decision(
                decision=DecisionOutcome.REQUIRES_APPROVAL,
                reason="tool requires human approval",
                detail=f"tool '{tool_name}' requires approval",
            )
        if tool_name in policy.tools.allow:
            return Decision(
                decision=DecisionOutcome.ALLOWED,
                reason="tool in allow list",
                detail=f"tool '{tool_name}' is allowed",
            )
        return Decision(
            decision=DecisionOutcome.DENIED,
            reason="default deny: tool not in allow list",
            detail=f"tool '{tool_name}' is not listed in tools.allow",
        )

    if action.subject == ActionSubject.MODEL:
        model_name = action.name
        if model_name in policy.models.allow:
            return Decision(
                decision=DecisionOutcome.ALLOWED,
                reason="model in allow list",
                detail=f"model '{model_name}' is allowed",
            )
        return Decision(
            decision=DecisionOutcome.DENIED,
            reason="default deny: model not in allow list",
            detail=f"model '{model_name}' is not listed in models.allow",
        )

    if action.subject == ActionSubject.COST:
        return Decision(
            decision=DecisionOutcome.ALLOWED,
            reason="within cost limits",
        )

    return Decision(
        decision=DecisionOutcome.DENIED,
        reason=f"default deny: unsupported action subject '{action.subject}'",
    )
