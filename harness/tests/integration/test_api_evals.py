"""Integration tests for eval suite endpoints, manual evaluation, and worker auto-eval."""

from __future__ import annotations

import uuid
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.eval.registry import build_default_registry
from app.worker.jobs import execute_run
from tests.unit.test_evaluators import FakeLLMGateway


def test_create_list_and_validate_eval_suites(client: TestClient) -> None:
    """POST /eval-suites validates evaluators, rejects duplicates, and GET lists suites."""
    create_resp = client.post(
        "/eval-suites",
        json={
            "name": "basic-suite",
            "description": "Contains + policy clean",
            "criteria": [
                {"evaluator": "contains", "weight": 1, "config": {"patterns": ["done"]}},
                {"evaluator": "policy_clean", "weight": 1, "config": {}},
            ],
            "pass_threshold": 0.8,
        },
    )
    assert create_resp.status_code == 201
    suite = create_resp.json()
    assert suite["name"] == "basic-suite"
    assert Decimal(suite["pass_threshold"]) == Decimal("0.8")

    dup = client.post(
        "/eval-suites",
        json={
            "name": "basic-suite",
            "criteria": [{"evaluator": "policy_clean", "weight": 1, "config": {}}],
        },
    )
    assert dup.status_code == 409

    bad_eval = client.post(
        "/eval-suites",
        json={
            "name": "bad-suite",
            "criteria": [{"evaluator": "not_a_real_eval", "weight": 1, "config": {}}],
        },
    )
    assert bad_eval.status_code == 422
    assert "not_a_real_eval" in bad_eval.json()["detail"]

    listed = client.get("/eval-suites")
    assert listed.status_code == 200
    assert len(listed.json()) == 1


def test_manual_evaluate_run_and_suite_results_trends(
    client: TestClient,
    db_session: Session,
) -> None:
    """POST /runs/{id}/evaluate scores a run and GET /eval-suites/{id}/results aggregates it."""
    suite_id = client.post(
        "/eval-suites",
        json={
            "name": "trend-suite",
            "criteria": [
                {"evaluator": "contains", "weight": 1, "config": {"patterns": ["done"]}},
                {"evaluator": "policy_clean", "weight": 1, "config": {}},
            ],
            "pass_threshold": 0.8,
        },
    ).json()["id"]

    agent_id = client.post(
        "/agents",
        json={"name": "eval-api-agent", "entrypoint": "mock_agent/main.py"},
    ).json()["id"]

    run1_id = client.post("/runs", json={"agent_id": agent_id, "task": "good run"}).json()["id"]
    run2_id = client.post("/runs", json={"agent_id": agent_id, "task": "bad run"}).json()["id"]

    execute_run(
        db_session,
        uuid.UUID(run1_id),
        executor=lambda _r: {"status": "done"},
    )
    execute_run(
        db_session,
        uuid.UUID(run2_id),
        executor=lambda _r: {"status": "incomplete"},
    )

    eval1 = client.post(f"/runs/{run1_id}/evaluate", json={"suite_id": suite_id})
    assert eval1.status_code == 201
    assert eval1.json()["passed"] is True
    assert Decimal(eval1.json()["score"]) == Decimal("1.0000")

    eval2 = client.post(f"/runs/{run2_id}/evaluate", json={"suite_id": suite_id})
    assert eval2.status_code == 201
    assert eval2.json()["passed"] is False
    assert Decimal(eval2.json()["score"]) == Decimal("0.5000")

    # 404 cases
    assert (
        client.post(f"/runs/{uuid.uuid4()}/evaluate", json={"suite_id": suite_id}).status_code
        == 404
    )
    assert (
        client.post(f"/runs/{run1_id}/evaluate", json={"suite_id": str(uuid.uuid4())}).status_code
        == 404
    )
    assert client.get(f"/eval-suites/{uuid.uuid4()}/results").status_code == 404

    results_resp = client.get(f"/eval-suites/{suite_id}/results")
    assert results_resp.status_code == 200
    summary = results_resp.json()
    assert summary["total_runs"] == 2
    assert summary["passed_runs"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["avg_score"] == 0.75
    assert len(summary["results"]) == 2


def test_worker_auto_evaluates_run_when_agent_has_eval_suite(
    client: TestClient,
    db_session: Session,
) -> None:
    """Completing a run for an agent with an attached eval suite auto-records EvalResult."""
    suite_id = client.post(
        "/eval-suites",
        json={
            "name": "auto-eval-suite",
            "criteria": [
                {
                    "evaluator": "exact_match",
                    "weight": 1,
                    "config": {"expected": "42", "field": "answer"},
                },
                {"evaluator": "policy_clean", "weight": 1, "config": {}},
            ],
            "pass_threshold": 1.0,
        },
    ).json()["id"]

    agent_id = client.post(
        "/agents",
        json={"name": "auto-eval-agent", "entrypoint": "mock_agent/main.py"},
    ).json()["id"]

    attach_resp = client.put(
        f"/agents/{agent_id}/eval-suite",
        json={"eval_suite_id": suite_id},
    )
    assert attach_resp.status_code == 200
    assert attach_resp.json()["eval_suite_id"] == suite_id

    run_id = client.post("/runs", json={"agent_id": agent_id, "task": "Answer 42"}).json()["id"]
    registry = build_default_registry(llm_gateway=FakeLLMGateway())
    execute_run(
        db_session,
        uuid.UUID(run_id),
        executor=lambda _r: {"answer": "42"},
        eval_registry=registry,
    )

    results = client.get(f"/eval-suites/{suite_id}/results").json()
    assert results["total_runs"] == 1
    assert results["passed_runs"] == 1
    assert results["pass_rate"] == 1.0
    assert results["results"][0]["run_id"] == run_id
