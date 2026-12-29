"""Unit tests for strict Pydantic validation and JSONL event ingestion."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.ingestor import EventValidationError, ingest_jsonl_events, parse_event_line
from app.db.models import Agent, Event, Run, RunStatus


def _create_run(db: Session) -> Run:
    agent = Agent(name="audit-agent", entrypoint="mock_agent/main.py")
    db.add(agent)
    db.flush()
    run = Run(agent_id=agent.id, task="audit test", status=RunStatus.RUNNING.value)
    db.add(run)
    db.commit()
    return run


def test_ingest_valid_jsonl_events_assigns_sequential_seq(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Valid tool_call, model_call, and policy_check lines ingest with sequential seq."""
    run = _create_run(db_session)
    events_file = tmp_path / "events.jsonl"
    lines = [
        {
            "timestamp": "2026-12-29T12:00:00+00:00",
            "event_type": "tool_call",
            "payload": {
                "tool": "http_get",
                "arguments": {"url": "https://example.com"},
                "result": "200 OK",
                "latency_ms": 42,
                "status": "ok",
            },
        },
        {
            "event_type": "model_call",
            "payload": {
                "model": "ollama/llama3",
                "prompt_tokens": 120,
                "completion_tokens": 80,
                "cost_usd": 0.0,
                "latency_ms": 900,
                "temperature": 0.2,
            },
        },
        {
            "event_type": "policy_check",
            "policy_decision": "denied",
            "payload": {
                "subject": "tool",
                "name": "execute_shell",
                "decision": "denied",
                "reason": "tool in deny_tools",
                "policy": "basic-policy@v1",
            },
        },
    ]
    events_file.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")

    ingested = ingest_jsonl_events(db_session, run.id, events_file)
    db_session.commit()

    assert len(ingested) == 3
    stored = list(
        db_session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.seq)).all()
    )
    assert [event.seq for event in stored] == [1, 2, 3]
    assert [event.event_type for event in stored] == ["tool_call", "model_call", "policy_check"]
    assert stored[2].policy_decision == "denied"


def test_ingest_missing_events_file_returns_empty(
    db_session: Session,
    tmp_path: Path,
) -> None:
    """Missing events.jsonl file returns an empty list without error."""
    run = _create_run(db_session)
    assert ingest_jsonl_events(db_session, run.id, tmp_path / "missing.jsonl") == []


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not valid json",
        json.dumps(["not", "an", "object"]),
        json.dumps({"event_type": "unknown_type", "payload": {}}),
        json.dumps({"event_type": "tool_call", "payload": {"tool": "http_get"}}),
        json.dumps(
            {
                "event_type": "tool_call",
                "payload": {
                    "tool": "http_get",
                    "arguments": {},
                    "result": "ok",
                    "latency_ms": -5,
                    "status": "ok",
                },
            }
        ),
        json.dumps(
            {
                "event_type": "tool_call",
                "unexpected_key": "injected",
                "payload": {
                    "tool": "http_get",
                    "arguments": {},
                    "result": "ok",
                    "latency_ms": 1,
                    "status": "ok",
                },
            }
        ),
    ],
)
def test_parse_event_line_rejects_invalid_untrusted_records(bad_line: str) -> None:
    """Malformed JSON or schema-violating sandbox events raise EventValidationError."""
    with pytest.raises(EventValidationError):
        parse_event_line(bad_line, line_number=1)
