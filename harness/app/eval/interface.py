"""Swappable Evaluator protocol and normalized data types (Spec Part B4 & H1)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class RunRecord:
    """Read-only snapshot of a run passed to evaluators."""

    run_id: uuid.UUID
    task: str
    status: str
    output: dict[str, Any] | None
    events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class EvalOutcome:
    """Score and diagnostic details produced by a single evaluator."""

    evaluator: str
    passed: bool
    score: float
    reason: str
    details: dict[str, Any] = field(default_factory=dict)


class Evaluator(Protocol):
    """Protocol implemented by every output/audit evaluator."""

    name: str

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        """Score a run according to evaluator-specific `config`."""
        ...


def extract_output_text(
    output: dict[str, Any] | None,
    *,
    field_name: str | None = None,
    prefer_json: bool = False,
) -> str:
    """Render a run's JSON output into a comparable string."""
    if output is None:
        return ""
    if field_name is not None:
        if field_name not in output:
            return ""
        value = output[field_name]
        return value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    if prefer_json:
        return json.dumps(output, sort_keys=True)
    for key in ("output", "text", "answer", "summary"):
        if key in output and isinstance(output[key], str) and len(output) == 1:
            return str(output[key])
    if len(output) == 1:
        sole = next(iter(output.values()))
        return sole if isinstance(sole, str) else json.dumps(sole, sort_keys=True)
    return json.dumps(output, sort_keys=True)
