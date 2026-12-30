"""Pydantic models for declarative, versioned policy configurations (Spec Part E1)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _validate_non_empty_strings(values: list[str]) -> list[str]:
    """Ensure every list entry is a non-empty string and strip surrounding whitespace."""
    cleaned: list[str] = []
    for item in values:
        stripped = item.strip()
        if not stripped:
            raise ValueError("Policy rule entries must be non-empty strings")
        if stripped not in cleaned:
            cleaned.append(stripped)
    return cleaned


class ToolRules(BaseModel):
    """Tool access rules evaluated in strict order: deny -> require_approval -> allow -> deny."""

    model_config = ConfigDict(extra="forbid")

    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    require_approval: list[str] = Field(default_factory=list)

    @field_validator("allow", "deny", "require_approval")
    @classmethod
    def _clean_tool_lists(cls, values: list[str]) -> list[str]:
        return _validate_non_empty_strings(values)


class ModelRules(BaseModel):
    """Model allowlist rules (default-deny for unlisted models)."""

    model_config = ConfigDict(extra="forbid")

    allow: list[str] = Field(default_factory=list)

    @field_validator("allow")
    @classmethod
    def _clean_model_list(cls, values: list[str]) -> list[str]:
        return _validate_non_empty_strings(values)


class NetworkRules(BaseModel):
    """Network egress allowlist configuration."""

    model_config = ConfigDict(extra="forbid")

    allow_hosts: list[str] = Field(default_factory=list)

    @field_validator("allow_hosts")
    @classmethod
    def _clean_hosts(cls, values: list[str]) -> list[str]:
        return _validate_non_empty_strings(values)


class PolicyLimits(BaseModel):
    """Per-run safety limits on cost, tool call count, and runtime."""

    model_config = ConfigDict(extra="forbid")

    max_cost_per_run_usd: float | None = Field(default=None, ge=0.0)
    max_tool_calls: int | None = Field(default=None, ge=0)
    max_runtime_s: int | None = Field(default=None, gt=0)


class PolicyConfig(BaseModel):
    """Validated policy rule body stored in `policies.config` JSONB."""

    model_config = ConfigDict(extra="forbid")

    tools: ToolRules = Field(default_factory=ToolRules)
    models: ModelRules = Field(default_factory=ModelRules)
    data_scopes: list[str] = Field(default_factory=list)
    network: NetworkRules = Field(default_factory=NetworkRules)
    limits: PolicyLimits = Field(default_factory=PolicyLimits)

    @field_validator("data_scopes")
    @classmethod
    def _clean_scopes(cls, values: list[str]) -> list[str]:
        return _validate_non_empty_strings(values)


class PolicyDocument(PolicyConfig):
    """Full declarative policy document (YAML or JSON) including name and optional version."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=255)
    version: int | None = Field(default=None, ge=1)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Policy name must not be blank")
        return stripped

    def to_config(self) -> PolicyConfig:
        """Return the rule configuration body without top-level metadata."""
        return PolicyConfig(
            tools=self.tools,
            models=self.models,
            data_scopes=self.data_scopes,
            network=self.network,
            limits=self.limits,
        )
