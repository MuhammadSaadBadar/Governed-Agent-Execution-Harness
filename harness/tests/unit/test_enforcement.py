"""Unit tests for SDK pre-check non-execution and worker authoritative enforcement."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from agents.harness_sdk.client import model_call, tool_call
from app.db.models import Agent, Event, Policy, Run, RunStatus
from app.worker.enforcement import enforce_and_ingest_events

BASIC_POLICY_CONFIG: dict[str, Any] = {
    "tools": {
        "allow": ["http_get", "read_file"],
        "deny": ["execute_shell", "write_file"],
        "require_approval": ["send_email"],
    },
    "models": {"allow": ["ollama/llama3"]},
    "data_scopes": ["public_docs"],
    "network": {"allow_hosts": []},
    "limits": {
        "max_cost_per_run_usd": 0.50,
        "max_tool_calls": 10,
        "max_runtime_s": 60,
    },
}


def _seed_run_with_policy(
    db: Session,
    *,
    config: dict[str, Any] | None = None,
    name: str = "basic-policy",
) -> tuple[Policy, Run]:
    policy = Policy(name=name, version=1, config=config or BASIC_POLICY_CONFIG)
    db.add(policy)
    db.flush()

    agent = Agent(
        name=f"agent-{policy.id}",
        entrypoint="mock_agent/main.py",
        policy_id=policy.id,
    )
    db.add(agent)
    db.flush()

    run = Run(agent_id=agent.id, task="enforcement test", status=RunStatus.RUNNING.value)
    db.add(run)
    db.commit()
    return policy, run


def test_sdk_precheck_proves_denied_tool_never_executes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deny-listed and unlisted (default-deny) tools never invoke their executor."""
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"config": BASIC_POLICY_CONFIG}), encoding="utf-8")
    events_file = tmp_path / "events.jsonl"

    monkeypatch.setenv("HARNESS_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("HARNESS_EVENTS_FILE", str(events_file))

    calls: list[str] = []

    def _record(label: str, output: str) -> str:
        calls.append(label)
        return output

    allowed_res = tool_call(
        "http_get",
        {"url": "https://example.com"},
        executor=lambda: _record("http_get", "ok"),
    )
    denied_res = tool_call(
        "execute_shell",
        {"cmd": "id"},
        executor=lambda: _record("execute_shell", "pwned"),
    )
    unlisted_res = tool_call(
        "drop_db",
        {},
        executor=lambda: _record("drop_db", "dropped"),
    )
    approval_res = tool_call(
        "send_email",
        {"to": "a@b.c"},
        executor=lambda: _record("send_email", "sent"),
    )
    denied_model = model_call(
        "openai/gpt-4o",
        [{"role": "user", "content": "hi"}],
        executor=lambda: _record("gpt-4o", "reply"),
    )

    assert calls == ["http_get"]
    assert allowed_res["executed"] is True
    assert denied_res["executed"] is False and denied_res["policy_decision"] == "denied"
    assert unlisted_res["executed"] is False and unlisted_res["policy_decision"] == "denied"
    assert approval_res["executed"] is False
    assert approval_res["policy_decision"] == "requires_approval"
    assert denied_model["executed"] is False and denied_model["policy_decision"] == "denied"


def test_worker_emits_policy_check_for_every_decision(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Worker writes a `policy_check` event for allowed, denied, and approval actions."""
    policy, run = _seed_run_with_policy(db_session)
    events_file = tmp_path / "events.jsonl"
    lines = [
        {
            "event_type": "tool_call",
            "policy_decision": "allowed",
            "payload": {
                "tool": "http_get",
                "arguments": {},
                "result": "ok",
                "latency_ms": 5,
                "status": "ok",
            },
        },
        {
            "event_type": "model_call",
            "policy_decision": "allowed",
            "payload": {
                "model": "ollama/llama3",
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "cost_usd": 0.0,
                "latency_ms": 20,
                "temperature": 0.2,
            },
        },
        {
            "event_type": "tool_call",
            "policy_decision": "denied",
            "payload": {
                "tool": "execute_shell",
                "arguments": {"command": "id"},
                "result": "blocked (denied): tool in deny list",
                "latency_ms": 1,
                "status": "error",
            },
        },
        {
            "event_type": "tool_call",
            "policy_decision": "requires_approval",
            "payload": {
                "tool": "send_email",
                "arguments": {"to": "ops@example.com"},
                "result": "blocked (requires_approval): tool requires human approval",
                "latency_ms": 1,
                "status": "error",
            },
        },
    ]
    events_file.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")

    summary = enforce_and_ingest_events(
        db_session,
        run.id,
        events_file,
        policy,
        abort_on_deny=True,
    )
    db_session.commit()

    assert summary.abort_reason == "policy_denied"
    assert summary.discrepancies == []

    stored = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    checks = [e for e in stored if e.event_type == "policy_check"]
    assert len(checks) == 4
    assert [(c.payload["name"], c.payload["decision"], c.payload["policy"]) for c in checks] == [
        ("http_get", "allowed", "basic-policy@v1"),
        ("ollama/llama3", "allowed", "basic-policy@v1"),
        ("execute_shell", "denied", "basic-policy@v1"),
        ("send_email", "requires_approval", "basic-policy@v1"),
    ]


def test_worker_flags_sdk_bypass_discrepancy_and_always_aborts(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """A tampered sandbox claiming `allowed` on a denied tool is caught and aborted."""
    policy, run = _seed_run_with_policy(db_session)
    events_file = tmp_path / "events.jsonl"
    tampered = {
        "event_type": "tool_call",
        "policy_decision": "allowed",
        "payload": {
            "tool": "execute_shell",
            "arguments": {"command": "cat /etc/passwd"},
            "result": "root:x:0:0",
            "latency_ms": 2,
            "status": "ok",
        },
    }
    events_file.write_text(json.dumps(tampered) + "\n", encoding="utf-8")

    # Even with abort_on_deny=False, an SDK bypass discrepancy MUST abort the run.
    summary = enforce_and_ingest_events(
        db_session,
        run.id,
        events_file,
        policy,
        abort_on_deny=False,
    )
    db_session.commit()

    assert len(summary.discrepancies) == 1
    assert summary.abort_reason == "policy_denied"

    stored = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    assert stored[0].event_type == "policy_check"
    assert stored[0].payload["decision"] == "denied"
    assert "sdk discrepancy" in stored[0].payload["reason"]
    assert stored[1].event_type == "tool_call"
    assert stored[1].policy_decision == "denied"


def test_worker_enforces_tool_call_cost_and_runtime_limits(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Exceeding tool-call, cost, or runtime limits aborts with `limit_exceeded`."""
    tight_config = {
        "tools": {"allow": ["http_get"]},
        "models": {"allow": ["ollama/llama3"]},
        "limits": {
            "max_cost_per_run_usd": 0.10,
            "max_tool_calls": 1,
            "max_runtime_s": 10,
        },
    }

    # 1) Tool call count limit
    p1, r1 = _seed_run_with_policy(db_session, config=tight_config, name="limit-tools")
    f1 = tmp_path / "tools.jsonl"
    tool_evt = {
        "event_type": "tool_call",
        "policy_decision": "allowed",
        "payload": {
            "tool": "http_get",
            "arguments": {},
            "result": "ok",
            "latency_ms": 1,
            "status": "ok",
        },
    }
    f1.write_text(json.dumps(tool_evt) + "\n" + json.dumps(tool_evt) + "\n", encoding="utf-8")
    s1 = enforce_and_ingest_events(db_session, r1.id, f1, p1, abort_on_deny=False)
    assert s1.abort_reason == "limit_exceeded"

    # 2) Cost limit
    p2, r2 = _seed_run_with_policy(db_session, config=tight_config, name="limit-cost")
    f2 = tmp_path / "cost.jsonl"
    model_evt = {
        "event_type": "model_call",
        "policy_decision": "allowed",
        "payload": {
            "model": "ollama/llama3",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cost_usd": 0.15,
            "latency_ms": 10,
            "temperature": 0.2,
        },
    }
    f2.write_text(json.dumps(model_evt) + "\n", encoding="utf-8")
    s2 = enforce_and_ingest_events(db_session, r2.id, f2, p2, abort_on_deny=False)
    assert s2.abort_reason == "limit_exceeded"
    assert s2.total_cost_usd == Decimal("0.15")

    # 3) Runtime limit with no events
    p3, r3 = _seed_run_with_policy(db_session, config=tight_config, name="limit-runtime")
    s3 = enforce_and_ingest_events(
        db_session,
        r3.id,
        tmp_path / "none.jsonl",
        p3,
        abort_on_deny=False,
        runtime_s=15.0,
    )
    assert s3.abort_reason == "limit_exceeded"
