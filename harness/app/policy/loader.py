"""YAML and JSON loaders for declarative policy documents."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from app.policy.models import PolicyDocument


class PolicyLoadError(ValueError):
    """Raised when a policy YAML/JSON payload fails parsing or schema validation."""

    def __init__(self, message: str, *, errors: list[dict[str, Any]] | None = None) -> None:
        self.errors = errors or []
        super().__init__(message)


def _format_validation_error(exc: ValidationError) -> str:
    """Render concise, actionable validation errors for callers."""
    parts: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(segment) for segment in err.get("loc", ()))
        msg = err.get("msg", "invalid value")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(parts)


def load_policy_from_dict(data: Any) -> PolicyDocument:
    """Validate a raw dictionary into a typed PolicyDocument."""
    if not isinstance(data, dict):
        raise PolicyLoadError("Policy document must be a YAML/JSON object mapping")

    try:
        return PolicyDocument.model_validate(data)
    except ValidationError as exc:
        raise PolicyLoadError(
            f"Invalid policy configuration: {_format_validation_error(exc)}",
            errors=[dict(item) for item in exc.errors()],
        ) from exc


def load_policy_from_text(raw: str) -> PolicyDocument:
    """Parse a YAML or JSON string into a validated PolicyDocument."""
    if not raw.strip():
        raise PolicyLoadError("Policy content must not be empty")

    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise PolicyLoadError(f"Failed to parse policy YAML/JSON: {exc}") from exc

    return load_policy_from_dict(parsed)


def load_policy_from_file(path: Path) -> PolicyDocument:
    """Read and validate a policy YAML or JSON file from disk."""
    if not path.exists():
        raise PolicyLoadError(f"Policy file not found: {path}")
    return load_policy_from_text(path.read_text(encoding="utf-8"))
