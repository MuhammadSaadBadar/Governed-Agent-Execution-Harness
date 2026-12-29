"""Integration tests for Step 3 health, agent, and run API endpoints."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Policy, Run, RunStatus
from app.sandbox.interface import SandboxHandle, SandboxResult, SandboxSpec, SandboxTimeoutError
from app.worker.jobs import execute_run
from tests.conftest import RecordingRunQueue

HARNESS_DIR = Path(__file__).resolve().parents[2]
MOCK_AGENT_SCRIPT = HARNESS_DIR / "agents" / "mock_agent" / "main.py"


class SubprocessSandboxRuntime:
    """Test SandboxRuntime executing the real mock agent script in a child process."""

    def __init__(self) -> None:
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self.killed: list[str] = []
        self.cleaned_up: list[str] = []

    def start(self, spec: SandboxSpec) -> SandboxHandle:
        spec.events_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "HARNESS_RUN_ID": str(spec.run_id),
            "HARNESS_TASK": spec.task,
            "HARNESS_EVENTS_FILE": str(spec.events_dir / "events.jsonl"),
            "HARNESS_OUTPUT_FILE": str(spec.events_dir / "output.json"),
        }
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
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return SandboxResult(
                exit_code=proc.returncode,
                timed_out=False,
                stdout=stdout,
                stderr=stderr,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            )
        except subprocess.TimeoutExpired:
            return SandboxResult(
                exit_code=-1,
                timed_out=True,
                stdout="",
                stderr="",
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            )

    def kill(self, handle: SandboxHandle) -> None:
        proc = self._procs[handle.container_id]
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self.killed.append(handle.container_id)

    def cleanup(self, handle: SandboxHandle) -> None:
        proc = self._procs.pop(handle.container_id, None)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self.cleaned_up.append(handle.container_id)


def test_healthz_ok(client: TestClient) -> None:
    """GET /healthz returns 200 when the database is reachable."""
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


def test_register_and_list_agents(client: TestClient, db_session: Session) -> None:
    """POST /agents registers an agent, prevents duplicates, and GET /agents lists it."""
    policy = Policy(name="basic-policy", version=1, config={"tools": {"allow": ["http_get"]}})
    db_session.add(policy)
    db_session.commit()

    create_resp = client.post(
        "/agents",
        json={
            "name": "mock-agent",
            "description": "Deterministic test agent",
            "entrypoint": "agents/mock_agent/main.py",
            "framework": "custom",
            "policy_id": str(policy.id),
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["name"] == "mock-agent"
    assert created["policy_id"] == str(policy.id)

    duplicate_resp = client.post(
        "/agents",
        json={"name": "mock-agent", "entrypoint": "agents/mock_agent/main.py"},
    )
    assert duplicate_resp.status_code == 409

    missing_policy_resp = client.post(
        "/agents",
        json={
            "name": "other-agent",
            "entrypoint": "agents/mock_agent/main.py",
            "policy_id": str(uuid.uuid4()),
        },
    )
    assert missing_policy_resp.status_code == 404

    list_resp = client.get("/agents")
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["id"] == created["id"]


def test_create_get_and_list_runs(
    client: TestClient,
    run_queue: RecordingRunQueue,
) -> None:
    """POST /runs persists a pending run, enqueues it, and GET /runs/{id} returns it."""
    agent_resp = client.post(
        "/agents",
        json={"name": "runner-agent", "entrypoint": "agents/mock_agent/main.py"},
    )
    assert agent_resp.status_code == 201
    agent_id = agent_resp.json()["id"]

    create_resp = client.post(
        "/runs",
        json={"agent_id": agent_id, "task": "Summarize public docs"},
    )
    assert create_resp.status_code == 201
    run_data = create_resp.json()
    assert run_data["agent_id"] == agent_id
    assert run_data["task"] == "Summarize public docs"
    assert run_data["status"] == "pending"
    assert Decimal(run_data["total_cost_usd"]) == Decimal("0")
    assert run_data["started_at"] is None
    assert run_data["completed_at"] is None
    assert run_queue.enqueued_run_ids == [uuid.UUID(run_data["id"])]

    get_resp = client.get(f"/runs/{run_data['id']}")
    assert get_resp.status_code == 200
    assert get_resp.json() == run_data

    list_resp = client.get("/runs", params={"status": "pending", "agent_id": agent_id})
    assert list_resp.status_code == 200
    assert len(list_resp.json()) == 1
    assert list_resp.json()[0]["id"] == run_data["id"]

    empty_filter_resp = client.get("/runs", params={"status": "completed"})
    assert empty_filter_resp.status_code == 200
    assert empty_filter_resp.json() == []


def test_submit_run_enqueues_and_worker_completes(
    client: TestClient,
    db_session: Session,
    run_queue: RecordingRunQueue,
) -> None:
    """Submitting a run enqueues it and worker execution transitions it to completed."""
    agent_resp = client.post(
        "/agents",
        json={"name": "e2e-agent", "entrypoint": "agents/mock_agent/main.py"},
    )
    assert agent_resp.status_code == 201

    create_resp = client.post(
        "/runs",
        json={"agent_id": agent_resp.json()["id"], "task": "Process queued task"},
    )
    assert create_resp.status_code == 201
    run_id = uuid.UUID(create_resp.json()["id"])
    assert run_queue.enqueued_run_ids == [run_id]

    execute_run(
        db_session,
        run_id,
        executor=lambda active_run: {"status": "ok", "task": active_run.task},
    )

    get_resp = client.get(f"/runs/{run_id}")
    assert get_resp.status_code == 200
    body = get_resp.json()
    assert body["status"] == "completed"
    assert body["started_at"] is not None
    assert body["completed_at"] is not None
    assert body["output"]["task"] == "Process queued task"


def test_sandbox_run_mock_agent_and_get_events_timeline(
    client: TestClient,
    db_session: Session,
    run_queue: RecordingRunQueue,
    tmp_path: Path,
) -> None:
    """End-to-end Step 5: submit run, run mock agent in sandbox, query ordered event trail."""
    agent_resp = client.post(
        "/agents",
        json={"name": "mock-sandbox-agent", "entrypoint": str(MOCK_AGENT_SCRIPT)},
    )
    assert agent_resp.status_code == 201

    create_resp = client.post(
        "/runs",
        json={"agent_id": agent_resp.json()["id"], "task": "Run deterministic sequence"},
    )
    assert create_resp.status_code == 201
    run_id = uuid.UUID(create_resp.json()["id"])
    assert run_queue.enqueued_run_ids == [run_id]

    runtime = SubprocessSandboxRuntime()
    settings = Settings(runs_dir=str(tmp_path / "runs"), sandbox_timeout_s=10)
    execute_run(db_session, run_id, runtime=runtime, settings=settings)

    assert len(runtime.cleaned_up) == 1
    assert runtime.killed == []

    run_resp = client.get(f"/runs/{run_id}")
    assert run_resp.status_code == 200
    run_body = run_resp.json()
    assert run_body["status"] == "completed"
    assert run_body["output"]["status"] == "done"
    assert run_body["output"]["steps"] == [
        "http_get",
        "ollama/llama3",
        "execute_shell",
        "send_email",
    ]

    events_resp = client.get(f"/runs/{run_id}/events")
    assert events_resp.status_code == 200
    events = events_resp.json()
    assert [e["seq"] for e in events] == [1, 2, 3, 4, 5, 6]
    assert [e["event_type"] for e in events] == [
        "run_lifecycle",
        "tool_call",
        "model_call",
        "tool_call",
        "tool_call",
        "run_lifecycle",
    ]
    assert events[1]["payload"]["tool"] == "http_get"
    assert events[2]["payload"]["model"] == "ollama/llama3"
    assert events[3]["payload"]["tool"] == "execute_shell"
    assert events[4]["payload"]["tool"] == "send_email"


def test_sandbox_timeout_kills_sleeping_agent_and_cleans_up(
    client: TestClient,
    db_session: Session,
    tmp_path: Path,
) -> None:
    """A sleeping mock agent is killed on timeout, cleaned up, and marked failed."""
    agent_resp = client.post(
        "/agents",
        json={"name": "sleeper-agent", "entrypoint": str(MOCK_AGENT_SCRIPT)},
    )
    assert agent_resp.status_code == 201

    create_resp = client.post(
        "/runs",
        json={"agent_id": agent_resp.json()["id"], "task": "sleep:10"},
    )
    assert create_resp.status_code == 201
    run_id = uuid.UUID(create_resp.json()["id"])

    runtime = SubprocessSandboxRuntime()
    settings = Settings(runs_dir=str(tmp_path / "runs"), sandbox_timeout_s=1)

    with pytest.raises(SandboxTimeoutError):
        execute_run(db_session, run_id, runtime=runtime, settings=settings)

    assert len(runtime.killed) == 1
    assert len(runtime.cleaned_up) == 1

    run_resp = client.get(f"/runs/{run_id}")
    assert run_resp.status_code == 200
    assert run_resp.json()["status"] == "failed"
    assert "timed out" in run_resp.json()["error"]

    events_resp = client.get(f"/runs/{run_id}/events")
    assert events_resp.status_code == 200
    event_types = [e["event_type"] for e in events_resp.json()]
    assert event_types[0] == "run_lifecycle"
    assert "tool_call" in event_types
    assert event_types[-1] == "run_lifecycle"
    assert events_resp.json()[-1]["payload"] == {"from": "running", "to": "failed"}


def test_get_run_events_404_for_missing_run(client: TestClient) -> None:
    """GET /runs/{id}/events returns 404 when the run does not exist."""
    resp = client.get(f"/runs/{uuid.uuid4()}/events")
    assert resp.status_code == 404


def test_create_run_marks_failed_when_queue_unavailable(
    client: TestClient,
    db_session: Session,
    run_queue: RecordingRunQueue,
) -> None:
    """If enqueueing fails, POST /runs returns 503 and marks the run failed."""
    agent_resp = client.post(
        "/agents",
        json={"name": "queue-fail-agent", "entrypoint": "agents/mock_agent/main.py"},
    )
    assert agent_resp.status_code == 201

    run_queue.fail_with = RuntimeError("redis connection refused")
    create_resp = client.post(
        "/runs",
        json={"agent_id": agent_resp.json()["id"], "task": "Should fail to enqueue"},
    )
    assert create_resp.status_code == 503

    runs = list(db_session.query(Run).all())
    assert len(runs) == 1
    assert runs[0].status == RunStatus.FAILED.value
    assert runs[0].error is not None
    assert "redis connection refused" in runs[0].error


def test_run_error_cases(client: TestClient) -> None:
    """POST /runs and GET /runs/{id} return 404 for unknown IDs and 422 for invalid bodies."""
    missing_agent_resp = client.post(
        "/runs",
        json={"agent_id": str(uuid.uuid4()), "task": "Run without agent"},
    )
    assert missing_agent_resp.status_code == 404

    invalid_body_resp = client.post(
        "/runs",
        json={"agent_id": str(uuid.uuid4()), "task": ""},
    )
    assert invalid_body_resp.status_code == 422

    missing_run_resp = client.get(f"/runs/{uuid.uuid4()}")
    assert missing_run_resp.status_code == 404
