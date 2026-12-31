"""Minimal stdlib-only SDK used by agents running inside the sandbox container.

Reads `HARNESS_RUN_ID`, `HARNESS_TASK`, `HARNESS_EVENTS_FILE`, `HARNESS_OUTPUT_FILE`,
and optional read-only `HARNESS_POLICY_FILE` from the environment. Pre-checks tool
and model calls against the mounted policy snapshot so deny-listed actions never
execute inside the sandbox, and blocks on the mounted per-run channel when
`HARNESS_APPROVAL_WAIT=1` for tools requiring human approval.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Callable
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


def _load_policy_config() -> dict[str, Any] | None:
    """Load the read-only policy config snapshot if `HARNESS_POLICY_FILE` is set."""
    policy_file = os.environ.get("HARNESS_POLICY_FILE")
    if not policy_file:
        return None
    path = Path(policy_file)
    if not path.exists():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("config"), dict):
        config_dict: dict[str, Any] = raw["config"]
        return config_dict
    if isinstance(raw, dict):
        return raw
    return None


def _count_prior_tool_calls() -> int:
    """Count tool_call records already emitted in this run's events file."""
    events_path = _events_file_path()
    if not events_path.exists():
        return 0
    count = 0
    with events_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("event_type") == "tool_call":
                count += 1
    return count


def _precheck_tool(policy_cfg: dict[str, Any], tool: str) -> tuple[str, str]:
    """Evaluate a tool call against the mounted read-only policy snapshot."""
    limits = policy_cfg.get("limits") or {}
    max_tool_calls = limits.get("max_tool_calls")
    if isinstance(max_tool_calls, int) and _count_prior_tool_calls() >= max_tool_calls:
        return ("denied", "limit_exceeded")

    tools = policy_cfg.get("tools") or {}
    deny = tools.get("deny") or []
    require_approval = tools.get("require_approval") or []
    allow = tools.get("allow") or []

    if tool in deny:
        return ("denied", "tool in deny list")
    if tool in require_approval:
        return ("requires_approval", "tool requires human approval")
    if tool in allow:
        return ("allowed", "tool in allow list")
    return ("denied", "default deny: tool not in allow list")


def _precheck_model(policy_cfg: dict[str, Any], model: str) -> tuple[str, str]:
    """Evaluate a model call against the mounted read-only policy snapshot."""
    models = policy_cfg.get("models") or {}
    allow = models.get("allow") or []
    if model in allow:
        return ("allowed", "model in allow list")
    return ("denied", "default deny: model not in allow list")


def _await_human_approval(
    tool: str,
    arguments: dict[str, Any],
    reason: str,
) -> tuple[str, str]:
    """Write an approval request file and block until the worker writes the decision."""
    events_dir = _events_file_path().parent
    events_dir.mkdir(parents=True, exist_ok=True)

    request_id = str(uuid.uuid4())
    req_tmp = events_dir / f".approval_request_{request_id}.tmp"
    req_path = events_dir / f"approval_request_{request_id}.json"
    resp_path = events_dir / f"approval_response_{request_id}.json"

    req_payload = {
        "request_id": request_id,
        "tool": tool,
        "arguments": arguments,
        "reason": reason,
    }
    req_tmp.write_text(json.dumps(req_payload), encoding="utf-8")
    os.replace(req_tmp, req_path)

    timeout_s = float(os.environ.get("HARNESS_APPROVAL_TIMEOUT_S", "600")) + 5.0
    deadline = time.monotonic() + timeout_s

    while time.monotonic() < deadline:
        if resp_path.exists():
            raw = json.loads(resp_path.read_text(encoding="utf-8"))
            decision = str(raw.get("decision", "rejected"))
            resp_reason = str(raw.get("reason", ""))
            return (decision, resp_reason)
        time.sleep(0.05)

    return ("rejected", "approval_timeout")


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
    executor: Callable[[], str] | None = None,
    result: str | None = None,
    status: str = "ok",
) -> dict[str, Any]:
    """Pre-check policy, optionally pause for approval, execute a tool, and emit an event.

    When denied or rejected by the approval gate, `executor` is never invoked.
    """
    started = time.perf_counter()
    args = dict(arguments) if arguments is not None else {}

    policy_cfg = _load_policy_config()
    decision: str | None = None
    reason: str | None = None
    if policy_cfg is not None:
        decision, reason = _precheck_tool(policy_cfg, tool)

    if decision == "requires_approval" and os.environ.get("HARNESS_APPROVAL_WAIT") == "1":
        human_decision, human_reason = _await_human_approval(
            tool,
            args,
            reason or "tool requires human approval",
        )
        if human_decision == "approved":
            decision = "allowed"
            reason = human_reason or "approved by human operator"
        else:
            rendered_result = f"rejected ({human_reason or 'approval_rejected'})"
            latency_ms = max(0, int((time.perf_counter() - started) * 1000))
            emit_event(
                "tool_call",
                {
                    "tool": tool,
                    "arguments": args,
                    "result": rendered_result,
                    "latency_ms": latency_ms,
                    "status": "error",
                },
                policy_decision="denied",
            )
            return {
                "tool": tool,
                "status": "rejected",
                "blocked": True,
                "executed": False,
                "policy_decision": "denied",
                "reason": human_reason or "approval_rejected",
                "result": rendered_result,
            }

    if decision in ("denied", "requires_approval"):
        rendered_result = f"blocked ({decision}): {reason}"
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        emit_event(
            "tool_call",
            {
                "tool": tool,
                "arguments": args,
                "result": rendered_result,
                "latency_ms": latency_ms,
                "status": "error",
            },
            policy_decision=decision,
        )
        return {
            "tool": tool,
            "status": decision,
            "blocked": True,
            "executed": False,
            "policy_decision": decision,
            "reason": reason,
            "result": rendered_result,
        }

    if executor is not None:
        rendered_result = str(executor())
    elif result is not None:
        rendered_result = result
    else:
        rendered_result = f"stubbed result for {tool}({json.dumps(args)})"

    latency_ms = max(0, int((time.perf_counter() - started) * 1000))
    emit_event(
        "tool_call",
        {
            "tool": tool,
            "arguments": args,
            "result": rendered_result,
            "latency_ms": latency_ms,
            "status": status,
        },
        policy_decision=decision,
    )
    return {
        "tool": tool,
        "status": status,
        "blocked": False,
        "executed": True,
        "policy_decision": decision,
        "result": rendered_result,
    }


def model_call(
    model: str,
    messages: list[dict[str, Any]],
    *,
    temperature: float = 0.2,
    response_text: str | None = None,
    executor: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Pre-check policy, optionally run a model call, and emit a `model_call` event."""
    started = time.perf_counter()

    policy_cfg = _load_policy_config()
    decision: str | None = None
    reason: str | None = None
    if policy_cfg is not None:
        decision, reason = _precheck_model(policy_cfg, model)

    if decision == "denied":
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        emit_event(
            "model_call",
            {
                "model": model,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_usd": 0.0,
                "latency_ms": latency_ms,
                "temperature": temperature,
            },
            policy_decision="denied",
        )
        return {
            "model": model,
            "content": "",
            "blocked": True,
            "executed": False,
            "policy_decision": "denied",
            "reason": reason,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        }

    prompt_chars = sum(len(str(msg.get("content", ""))) for msg in messages)
    prompt_tokens = max(1, prompt_chars // 4)
    if executor is not None:
        reply = str(executor())
    elif response_text is not None:
        reply = response_text
    else:
        reply = f"[stub:{model}] completed response for {len(messages)} message(s)"
    completion_tokens = max(1, len(reply) // 4)
    latency_ms = max(0, int((time.perf_counter() - started) * 1000))

    emit_event(
        "model_call",
        {
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_usd": 0.0,
            "latency_ms": latency_ms,
            "temperature": temperature,
        },
        policy_decision=decision,
    )
    return {
        "model": model,
        "content": reply,
        "blocked": False,
        "executed": True,
        "policy_decision": decision,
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
