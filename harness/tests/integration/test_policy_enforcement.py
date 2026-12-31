"""End-to-end integration tests for Phase 2 Step 7 policy enforcement."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.sandbox.interface import SandboxHandle, SandboxResult, SandboxSpec
from app.worker.enforcement import PolicyViolationError
from app.worker.jobs import execute_run

HARNESS_DIR = Path(__file__).resolve().parents[2]
MOCK_AGENT_SCRIPT = HARNESS_DIR / "agents" / "mock_agent" / "main.py"


class PolicyAwareSubprocessRuntime:
    """Test SandboxRuntime running `mock_agent` with mounted events and policy paths."""

    def __init__(self) -> None:
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self.cleaned_up: list[str] = []

    def start(self, spec: SandboxSpec) -> SandboxHandle:
        spec.events_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            **spec.extra_env,
            "HARNESS_RUN_ID": str(spec.run_id),
            "HARNESS_TASK": spec.task,
            "HARNESS_EVENTS_FILE": str(spec.events_dir / "events.jsonl"),
            "HARNESS_OUTPUT_FILE": str(spec.events_dir / "output.json"),
        }
        if spec.policy_dir is not None:
            env["HARNESS_POLICY_FILE"] = str(spec.policy_dir / "policy.json")

        proc = subprocess.Popen(
            [sys.executable, spec.entrypoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        cid = f"proc-{proc.pid}"
        self._procs[cid] = proc
        return SandboxHandle(container_id=cid, run_id=spec.run_id, events_dir=spec.events_dir)

    def wait(self, handle: SandboxHandle, timeout_s: int) -> SandboxResult:
        proc = self._procs[handle.container_id]
        started = time.perf_counter()
        stdout, stderr = proc.communicate(timeout=timeout_s)
        return SandboxResult(
            exit_code=proc.returncode,
            timed_out=False,
            stdout=stdout,
            stderr=stderr,
            duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
        )

    def kill(self, handle: SandboxHandle) -> None:
        proc = self._procs[handle.container_id]
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    def cleanup(self, handle: SandboxHandle) -> None:
        proc = self._procs.pop(handle.container_id, None)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self.cleaned_up.append(handle.container_id)


def _setup_governed_mock_agent(client: TestClient, *, name: str) -> str:
    policy_resp = client.post(
        "/policies",
        json={
            "name": "basic-policy",
            "tools": {
                "allow": ["http_get", "read_file"],
                "deny": ["execute_shell", "write_file"],
                "require_approval": ["send_email"],
            },
            "models": {"allow": ["ollama/llama3"]},
            "limits": {
                "max_cost_per_run_usd": 0.50,
                "max_tool_calls": 50,
                "max_runtime_s": 120,
            },
        },
    )
    assert policy_resp.status_code == 201
    policy_id = policy_resp.json()["id"]

    agent_resp = client.post(
        "/agents",
        json={
            "name": name,
            "entrypoint": str(MOCK_AGENT_SCRIPT),
            "policy_id": policy_id,
        },
    )
    assert agent_resp.status_code == 201
    return str(agent_resp.json()["id"])


def test_mock_agent_execute_shell_denied_never_executes_and_aborts_run(
    client: TestClient,
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Denied `execute_shell` never executes, is logged, and aborts run with `policy_denied`."""
    agent_id = _setup_governed_mock_agent(client, name="governed-mock-abort")
    run_resp = client.post(
        "/runs",
        json={"agent_id": agent_id, "task": "Test policy denial"},
    )
    assert run_resp.status_code == 201
    run_id = uuid.UUID(run_resp.json()["id"])

    runs_dir = tmp_path / "runs"
    runtime = PolicyAwareSubprocessRuntime()
    settings = Settings(
        runs_dir=str(runs_dir),
        sandbox_timeout_s=10,
        policy_abort_on_deny=True,
        approval_gate_enabled=False,
    )

    with pytest.raises(PolicyViolationError, match="policy_denied"):
        execute_run(db_session, run_id, runtime=runtime, settings=settings)

    assert len(runtime.cleaned_up) == 1

    # Verify run failed with exact reason `policy_denied`
    final_run = client.get(f"/runs/{run_id}").json()
    assert final_run["status"] == "failed"
    assert final_run["error"] == "policy_denied"

    # Verify deny-listed tool NEVER executed in mock_agent
    output_file = runs_dir / str(run_id) / "output.json"
    mock_output = json.loads(output_file.read_text(encoding="utf-8"))
    assert mock_output["executed_tools"] == ["http_get"]
    assert "execute_shell" not in mock_output["executed_tools"]

    # Verify authoritative policy_check events in the audit timeline
    events = client.get(f"/runs/{run_id}/events").json()
    checks = [e for e in events if e["event_type"] == "policy_check"]
    assert [(c["payload"]["name"], c["payload"]["decision"]) for c in checks] == [
        ("http_get", "allowed"),
        ("ollama/llama3", "allowed"),
        ("execute_shell", "denied"),
        ("send_email", "requires_approval"),
    ]


def test_mock_agent_continues_when_policy_abort_on_deny_disabled(
    client: TestClient,
    db_session: Session,
    tmp_path: Path,
) -> None:
    """With `policy_abort_on_deny=False`, run completes while still blocking & logging denials."""
    agent_id = _setup_governed_mock_agent(client, name="governed-mock-continue")
    run_resp = client.post(
        "/runs",
        json={"agent_id": agent_id, "task": "Test non-abort policy mode"},
    )
    assert run_resp.status_code == 201
    run_id = uuid.UUID(run_resp.json()["id"])

    runtime = PolicyAwareSubprocessRuntime()
    settings = Settings(
        runs_dir=str(tmp_path / "runs"),
        sandbox_timeout_s=10,
        policy_abort_on_deny=False,
        approval_gate_enabled=False,
    )
    execute_run(db_session, run_id, runtime=runtime, settings=settings)

    final_run = client.get(f"/runs/{run_id}").json()
    assert final_run["status"] == "completed"
    assert final_run["output"]["executed_tools"] == ["http_get"]
    assert "execute_shell" not in final_run["output"]["executed_tools"]

    events = client.get(f"/runs/{run_id}/events").json()
    denied_checks = [
        e
        for e in events
        if e["event_type"] == "policy_check" and e["payload"]["decision"] == "denied"
    ]
    assert len(denied_checks) == 1
    assert denied_checks[0]["payload"]["name"] == "execute_shell"
