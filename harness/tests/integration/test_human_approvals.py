"""End-to-end integration tests for Phase 3 Step 9 human approval gates."""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Engine

from app.config import Settings
from app.db.session import create_session_factory
from app.worker.approvals import ApprovalRejectedError, ApprovalTimeoutError
from app.worker.jobs import execute_run
from tests.integration.test_policy_enforcement import (
    MOCK_AGENT_SCRIPT,
    PolicyAwareSubprocessRuntime,
)


def _setup_approval_agent(client: TestClient, *, name: str) -> str:
    policy_id = client.post(
        "/policies",
        json={
            "name": f"approval-policy-{name}",
            "tools": {
                "allow": ["http_get"],
                "deny": ["execute_shell"],
                "require_approval": ["send_email"],
            },
            "models": {"allow": ["ollama/llama3"]},
            "limits": {"max_cost_per_run_usd": 0.50, "max_tool_calls": 50, "max_runtime_s": 120},
        },
    ).json()["id"]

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


def _wait_for_pending_approval(
    client: TestClient,
    run_id: uuid.UUID,
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        run_resp = client.get(f"/runs/{run_id}")
        if run_resp.status_code == 200 and run_resp.json()["status"] == "awaiting_approval":
            approvals = client.get(
                "/approvals", params={"status": "pending", "run_id": str(run_id)}
            )
            if approvals.status_code == 200 and approvals.json():
                return dict(approvals.json()[0])
        time.sleep(0.05)
    raise AssertionError(f"Run {run_id} did not enter awaiting_approval within {timeout_s}s")


def test_approval_gate_pauses_and_approve_resumes_to_completion(
    client: TestClient,
    db_engine: Engine,
    tmp_path: Path,
) -> None:
    """`send_email` pauses the run, approving resumes execution, and audit logs record both."""
    agent_id = _setup_approval_agent(client, name="approve-resume-agent")
    run_id = uuid.UUID(
        client.post("/runs", json={"agent_id": agent_id, "task": "Send report"}).json()["id"]
    )

    runtime = PolicyAwareSubprocessRuntime()
    settings = Settings(
        runs_dir=str(tmp_path / "runs"),
        sandbox_timeout_s=15,
        policy_abort_on_deny=False,
        approval_gate_enabled=True,
        approval_timeout_s=15,
        approval_poll_interval_s=0.05,
    )

    worker_errors: list[Exception] = []
    session_factory = create_session_factory(db_engine)

    def _run_worker() -> None:
        session = session_factory()
        try:
            execute_run(session, run_id, runtime=runtime, settings=settings)
        except Exception as exc:
            worker_errors.append(exc)
        finally:
            session.close()

    thread = threading.Thread(target=_run_worker, daemon=True)
    thread.start()

    pending = _wait_for_pending_approval(client, run_id)
    approve_resp = client.post(
        f"/runs/{run_id}/approve",
        json={
            "approval_id": pending["id"],
            "decision": "approved",
            "decided_by": "student",
            "reason": "verified recipient",
        },
    )
    assert approve_resp.status_code == 200
    assert approve_resp.json()["status"] == "approved"
    assert approve_resp.json()["decided_by"] == "student"

    thread.join(timeout=15)
    assert not thread.is_alive()
    assert worker_errors == []
    assert len(runtime.cleaned_up) == 1

    final_run = client.get(f"/runs/{run_id}").json()
    assert final_run["status"] == "completed"
    assert final_run["output"]["executed_tools"] == ["http_get", "send_email"]

    events = client.get(f"/runs/{run_id}/events").json()
    lifecycle = [e["payload"] for e in events if e["event_type"] == "run_lifecycle"]
    assert lifecycle == [
        {"from": "pending", "to": "running"},
        {"from": "running", "to": "awaiting_approval"},
        {"from": "awaiting_approval", "to": "running"},
        {"from": "running", "to": "completed"},
    ]
    human_events = [e for e in events if e["event_type"] == "human_decision"]
    assert len(human_events) == 1
    assert human_events[0]["payload"]["decision"] == "approved"
    assert human_events[0]["payload"]["decided_by"] == "student"


def test_approval_gate_rejection_fails_run_and_cleans_up_container(
    client: TestClient,
    db_engine: Engine,
    tmp_path: Path,
) -> None:
    """Rejecting `send_email` terminates the sandbox, fails the run, and logs rejection."""
    agent_id = _setup_approval_agent(client, name="reject-agent")
    run_id = uuid.UUID(
        client.post("/runs", json={"agent_id": agent_id, "task": "Send risky email"}).json()["id"]
    )

    runtime = PolicyAwareSubprocessRuntime()
    settings = Settings(
        runs_dir=str(tmp_path / "runs"),
        sandbox_timeout_s=15,
        policy_abort_on_deny=False,
        approval_gate_enabled=True,
        approval_timeout_s=15,
        approval_poll_interval_s=0.05,
    )

    worker_errors: list[Exception] = []
    session_factory = create_session_factory(db_engine)

    def _run_worker() -> None:
        session = session_factory()
        try:
            execute_run(session, run_id, runtime=runtime, settings=settings)
        except Exception as exc:
            worker_errors.append(exc)
        finally:
            session.close()

    thread = threading.Thread(target=_run_worker, daemon=True)
    thread.start()

    pending = _wait_for_pending_approval(client, run_id)
    reject_resp = client.post(
        f"/runs/{run_id}/approve",
        json={
            "approval_id": pending["id"],
            "decision": "rejected",
            "decided_by": "reviewer",
            "reason": "external recipient not allowed",
        },
    )
    assert reject_resp.status_code == 200
    assert reject_resp.json()["status"] == "rejected"

    # Re-deciding an already-decided approval returns 409
    duplicate_resp = client.post(
        f"/runs/{run_id}/approve",
        json={"approval_id": pending["id"], "decision": "approved"},
    )
    assert duplicate_resp.status_code == 409

    thread.join(timeout=15)
    assert not thread.is_alive()
    assert len(worker_errors) == 1
    assert isinstance(worker_errors[0], ApprovalRejectedError)
    assert len(runtime.cleaned_up) == 1

    final_run = client.get(f"/runs/{run_id}").json()
    assert final_run["status"] == "failed"
    assert final_run["error"] == "approval_rejected"

    events = client.get(f"/runs/{run_id}/events").json()
    human_events = [e for e in events if e["event_type"] == "human_decision"]
    assert len(human_events) == 1
    assert human_events[0]["payload"]["decision"] == "rejected"


def test_approval_gate_timeout_auto_rejects_and_kills_container(
    client: TestClient,
    db_engine: Engine,
    tmp_path: Path,
) -> None:
    """An unanswered approval times out, auto-rejects, kills/cleans container, and fails run."""
    agent_id = _setup_approval_agent(client, name="timeout-approval-agent")
    run_id = uuid.UUID(
        client.post("/runs", json={"agent_id": agent_id, "task": "Unattended email"}).json()["id"]
    )

    runtime = PolicyAwareSubprocessRuntime()
    settings = Settings(
        runs_dir=str(tmp_path / "runs"),
        sandbox_timeout_s=15,
        policy_abort_on_deny=False,
        approval_gate_enabled=True,
        approval_timeout_s=1,
        approval_poll_interval_s=0.05,
    )

    session_factory = create_session_factory(db_engine)
    session = session_factory()
    try:
        try:
            execute_run(session, run_id, runtime=runtime, settings=settings)
            raise AssertionError("Expected ApprovalTimeoutError")
        except ApprovalTimeoutError:
            pass
    finally:
        session.close()

    assert len(runtime.cleaned_up) == 1
    final_run = client.get(f"/runs/{run_id}").json()
    assert final_run["status"] == "failed"
    assert final_run["error"] == "approval_timeout"

    run_approvals = client.get(f"/runs/{run_id}/approvals").json()
    assert len(run_approvals) == 1
    assert run_approvals[0]["status"] == "rejected"
    assert run_approvals[0]["decided_by"] == "system"
    assert run_approvals[0]["reason"] == "approval_timeout"


def test_approve_endpoint_not_found_and_state_errors(client: TestClient) -> None:
    """Unknown runs/approvals return 404."""
    resp = client.post(
        f"/runs/{uuid.uuid4()}/approve",
        json={"approval_id": str(uuid.uuid4()), "decision": "approved"},
    )
    assert resp.status_code == 404
    assert client.get(f"/runs/{uuid.uuid4()}/approvals").status_code == 404
