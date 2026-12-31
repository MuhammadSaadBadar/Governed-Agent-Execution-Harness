"""Pydantic request and response schemas for the harness HTTP API."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.models import ApprovalStatus, RunStatus
from app.policy.models import PolicyConfig


class HealthResponse(BaseModel):
    """Health check response body."""

    status: str
    database: str


class AgentCreate(BaseModel):
    """Request payload for registering a new agent."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str = ""
    entrypoint: str = Field(..., min_length=1)
    framework: str = Field(default="custom", min_length=1, max_length=100)
    policy_id: uuid.UUID | None = None
    eval_suite_id: uuid.UUID | None = None


class AgentResponse(BaseModel):
    """Serialized representation of a registered agent."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str
    entrypoint: str
    framework: str
    policy_id: uuid.UUID | None
    eval_suite_id: uuid.UUID | None
    created_at: datetime


class AgentPolicyAttach(BaseModel):
    """Request payload for attaching a policy version to an existing agent."""

    policy_id: uuid.UUID


class AgentEvalSuiteAttach(BaseModel):
    """Request payload for attaching an eval suite to an existing agent."""

    eval_suite_id: uuid.UUID


class PolicyResponse(BaseModel):
    """Serialized representation of an immutable, versioned policy."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    version: int
    config: PolicyConfig
    created_at: datetime


class RunCreate(BaseModel):
    """Request payload for submitting a new agent run."""

    agent_id: uuid.UUID
    task: str = Field(..., min_length=1)


class RunResponse(BaseModel):
    """Serialized summary of an agent run."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_id: uuid.UUID
    task: str
    status: RunStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    output: dict[str, Any] | None
    total_cost_usd: Decimal
    total_latency_ms: int | None
    error: str | None
    parent_run_id: uuid.UUID | None


class EventResponse(BaseModel):
    """Serialized audit trail event belonging to a run."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: uuid.UUID
    seq: int
    timestamp: datetime
    event_type: str
    payload: dict[str, Any]
    policy_decision: str | None


class EvalCriterionCreate(BaseModel):
    """Single weighted evaluator criterion inside an eval suite."""

    evaluator: str = Field(..., min_length=1)
    weight: float = Field(default=1.0, gt=0.0)
    config: dict[str, Any] = Field(default_factory=dict)


class EvalSuiteCreate(BaseModel):
    """Request payload for creating a named eval suite (Spec Part H2)."""

    name: str = Field(..., min_length=1, max_length=255)
    description: str = ""
    criteria: list[EvalCriterionCreate] = Field(..., min_length=1)
    pass_threshold: float = Field(default=0.8, ge=0.0, le=1.0)


class EvalSuiteResponse(BaseModel):
    """Serialized eval suite definition."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str
    criteria: list[dict[str, Any]]
    pass_threshold: Decimal
    created_at: datetime


class RunEvaluateRequest(BaseModel):
    """Request payload for `POST /runs/{id}/evaluate`."""

    suite_id: uuid.UUID


class EvalResultResponse(BaseModel):
    """Serialized evaluation result for a single run."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    suite_id: uuid.UUID
    passed: bool
    score: Decimal
    details: dict[str, Any]
    created_at: datetime


class EvalSuiteResultsResponse(BaseModel):
    """Suite evaluation summary, pass rate, and ordered historical results."""

    suite: EvalSuiteResponse
    total_runs: int
    passed_runs: int
    pass_rate: float
    avg_score: float
    results: list[EvalResultResponse]


class RunApproveRequest(BaseModel):
    """Request payload for `POST /runs/{id}/approve` (Spec Part G)."""

    approval_id: uuid.UUID
    decision: Literal["approved", "rejected"]
    reason: str = ""
    decided_by: str = Field(default="operator", min_length=1, max_length=255)


class ApprovalResponse(BaseModel):
    """Serialized human approval gate record."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    run_id: uuid.UUID
    event_id: int
    status: ApprovalStatus
    decided_by: str | None
    decided_at: datetime | None
    reason: str | None
    created_at: datetime
