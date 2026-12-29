"""Minimal stdlib-only SDK used by agents running inside the sandbox container.

Reads `HARNESS_RUN_ID`, `HARNESS_TASK`, `HARNESS_EVENTS_FILE`, and `HARNESS_OUTPUT_FILE`
from the environment and appends JSONL event records matching Spec Part D3.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_EVENTS_FILE = "/run_events/events.jsonl"
DEFAULT_OUTPUT_FILE = "/run_events/output.json"


def get_run_id() -> str:
    """Return the active run ID provided by the harness."""
    return os.environ.get("HARNESS_RUN_ID", "")


def get_task() -> str:
    """Return the task prompt provided by the harness."""
    return os.environ.get("HARNESS_TASK", "")


def _events_file_path() -> Path:
    return Path(os.environ.get("HARNESS_EVENTS_FILE", DEFAULT_EVENTS_FILE))


def _output_file_path() -> Path:
    return Path(os.environ.get("HARNESS_OUTPUT_FILE", DEFAULT_OUTPUT_FILE))


def emit_event(
    event_type: str,
    payload: dict[str, Any],
    *,
    policy_decision: str | None = None,
) -> dict[str, Any]:
    """Append a single JSONL event record to the mounted events channel."""
    record: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "event_type": event_type,
        "payload": payload,
    }
    if policy_decision is not None:
        record["policy_decision"] = policy_decision

    events_path = _events_file_path()
    events_path.parent.mkdir(parents=True, exist_ok=True)
    with events_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        handle.flush()

    return record


def tool_call(
    tool: str,
    arguments: dict[str, Any] | None = None,
    *,
    result: str | None = None,
    status: str = "ok",
) -> dict[str, Any]:
    """Record a tool call through the harness SDK and return a structured result."""
    started = time.perf_counter()
    args = dict(arguments) if arguments is not None else {}
    rendered_result = (
        result if result is not None else f"stubbed result for {tool}({json.dumps(args)})"
    )
    latency_ms = max(0, int((time.perf_counter() - started) * 1000))

    payload: dict[str, Any] = {
        "tool": tool,
        "arguments": args,
        "result": rendered_result,
        "latency_ms": latency_ms,
        "status": status,
    }
    emit_event("tool_call", payload)
    return {"tool": tool, "status": status, "result": rendered_result}


def model_call(
    model: str,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.2,
    response_text: str | None = None,
) -> dict[str, Any]:
    """Record a model call through the harness SDK and return a stubbed completion."""
    started = time.perf_counter()
    prompt_chars = sum(len(str(msg.get("content", ""))) for msg in messages)
    prompt_tokens = max(1, prompt_chars // 4)
    reply = (
        response_text
        if response_text is not None
        else f"[stub:{model}] completed response for {len(messages)} message(s)"
    )
    completion_tokens = max(1, len(reply) // 4)
    latency_ms = max(0, int((time.perf_counter() - started) * 1000))

    payload: dict[str, Any] = {
        "model": model,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost_usd": 0.0,
        "latency_ms": latency_ms,
        "temperature": temperature,
    }
    emit_event("model_call", payload)
    return {
        "model": model,
        "content": reply,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


def write_output(output: dict[str, Any]) -> None:
    """Write the final structured JSON output for the run."""
    output_path = _output_file_path()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(output, handle)
        handle.flush()
