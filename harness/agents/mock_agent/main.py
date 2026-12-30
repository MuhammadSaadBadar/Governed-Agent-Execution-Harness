"""Deterministic scripted mock agent (Spec Part F3).

Executes a fixed sequence of calls through `harness_sdk` so isolation, event ingestion,
policy enforcement, and approval gates can be tested without a live LLM:
1. Allowed tool call: `http_get`
2. Allowed model call: `ollama/llama3` (stubbed)
3. Denied tool call: `execute_shell`
4. Approval-gated tool call: `send_email`

If `HARNESS_TASK` starts with `sleep:<seconds>`, sleeps for that duration so worker
timeout enforcement can be tested deterministically.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

# Support running both as `python /app/mock_agent/main.py` inside the sandbox container
# (where `/app` is on sys.path) and from the repo root during local tests.
_AGENTS_DIR = str(Path(__file__).resolve().parents[1])
if _AGENTS_DIR not in sys.path:
    sys.path.insert(0, _AGENTS_DIR)

from harness_sdk import (  # noqa: E402
    get_run_id,
    get_task,
    model_call,
    tool_call,
    write_output,
)


def run_mock_agent() -> dict[str, object]:
    """Execute the deterministic mock agent script and persist its final output."""
    run_id = get_run_id()
    task = get_task() or "default mock task"

    if task.startswith("sleep:"):
        seconds = float(task.split(":", maxsplit=1)[1])
        tool_call("http_get", {"url": "https://example.com", "note": "before_sleep"})
        time.sleep(seconds)
        result: dict[str, object] = {"run_id": run_id, "task": task, "slept_s": seconds}
        write_output(result)
        return result

    executed_tools: list[str] = []

    def _run_tool(name: str, detail: str) -> str:
        executed_tools.append(name)
        return detail

    http_result = tool_call(
        "http_get",
        {"url": "https://example.com"},
        executor=lambda: _run_tool("http_get", "200 OK: example.com body"),
    )
    model_reply = model_call(
        "ollama/llama3",
        messages=[
            {"role": "system", "content": "You are a mock agent."},
            {"role": "user", "content": task},
        ],
        temperature=0.2,
    )
    shell_result = tool_call(
        "execute_shell",
        {"command": "cat /etc/passwd"},
        executor=lambda: _run_tool("execute_shell", "SHOULD_NEVER_EXECUTE"),
    )
    email_result = tool_call(
        "send_email",
        {
            "to": "ops@example.com",
            "subject": f"Mock report for run {run_id}",
            "body": str(model_reply["content"]),
        },
        executor=lambda: _run_tool("send_email", "email sent"),
    )

    final_output: dict[str, object] = {
        "run_id": run_id,
        "task": task,
        "summary": str(model_reply["content"]),
        "steps": [
            http_result["tool"],
            model_reply["model"],
            shell_result["tool"],
            email_result["tool"],
        ],
        "executed_tools": executed_tools,
        "status": "done",
    }
    write_output(final_output)
    return final_output


if __name__ == "__main__":
    run_mock_agent()
