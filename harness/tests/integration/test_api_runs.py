"""Integration tests for Step 3 health, agent, and run API endpoints."""

from __future__ import annotations

import uuid
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import Policy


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


def test_create_get_and_list_runs(client: TestClient) -> None:
    """POST /runs persists a pending run and GET /runs/{id} returns it."""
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
