"""Strict Pydantic validation schemas for sandbox audit events (Spec Part D3)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class EventType(StrEnum):
    """Allowed audit event types."""

    TOOL_CALL = "tool_call"
    MODEL_CALL = "model_call"
    POLICY_CHECK = "policy_check"
    HUMAN_DECISION = "human_decision"
    RUN_LIFECYCLE = "run_lifecycle"
    AGENT_LOG = "agent_log"


class ToolCallPayload(BaseModel):
    """Payload shape for `tool_call` events."""

    model_config = ConfigDict(extra="forbid")

    tool: str = Field(..., min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: str
    latency_ms: int = Field(..., ge=0)
    status: Literal["ok", "error"]


class ModelCallPayload(BaseModel):
    """Payload shape for `model_call` events."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., min_length=1)
    prompt_tokens: int = Field(..., ge=0)
    completion_tokens: int = Field(..., ge=0)
    cost_usd: float = Field(..., ge=0.0)
    latency_ms: int = Field(..., ge=0)
    temperature: float = Field(..., ge=0.0, le=2.0)


class PolicyCheckPayload(BaseModel):
    """Payload shape for `policy_check` events."""

    model_config = ConfigDict(extra="forbid")

    subject: Literal["tool", "model", "cost"]
    name: str = Field(..., min_length=1)
    decision: Literal["allowed", "denied", "requires_approval"]
    reason: str
    policy: str = Field(..., min_length=1)


class HumanDecisionPayload(BaseModel):
    """Payload shape for `human_decision` events."""

    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(..., min_length=1)
    decision: Literal["approved", "rejected"]
    decided_by: str = Field(..., min_length=1)
    reason: str = ""


class RunLifecyclePayload(BaseModel):
    """Payload shape for `run_lifecycle` events."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_status: str = Field(..., alias="from", min_length=1)
    to_status: str = Field(..., alias="to", min_length=1)


class AgentLogPayload(BaseModel):
    """Payload shape for structured `agent_log` events."""

    model_config = ConfigDict(extra="forbid")

    level: str = Field(default="info", min_length=1)
    message: str


PAYLOAD_MODELS: dict[EventType, type[BaseModel]] = {
    EventType.TOOL_CALL: ToolCallPayload,
    EventType.MODEL_CALL: ModelCallPayload,
    EventType.POLICY_CHECK: PolicyCheckPayload,
    EventType.HUMAN_DECISION: HumanDecisionPayload,
    EventType.RUN_LIFECYCLE: RunLifecyclePayload,
    EventType.AGENT_LOG: AgentLogPayload,
}


class SandboxEventRecord(BaseModel):
    """Validated JSONL event record emitted by an untrusted sandbox container."""

    model_config = ConfigDict(extra="forbid")

    event_type: EventType
    payload: dict[str, Any]
    timestamp: datetime | None = None
    policy_decision: Literal["allowed", "denied", "requires_approval"] | None = None

    @model_validator(mode="after")
    def _validate_typed_payload(self) -> SandboxEventRecord:
        payload_cls = PAYLOAD_MODELS[self.event_type]
        validated = payload_cls.model_validate(self.payload)
        self.payload = validated.model_dump(by_alias=True)
        return self
