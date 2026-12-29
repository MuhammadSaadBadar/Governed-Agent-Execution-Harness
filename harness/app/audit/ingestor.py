"""JSONL event parser and database ingestor for sandbox event channels."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import structlog
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.audit.schemas import SandboxEventRecord
from app.audit.writer import append_event
from app.db.models import Event

logger = structlog.get_logger(__name__)


class EventValidationError(ValueError):
    """Raised when a sandbox JSONL event line fails JSON or schema validation."""

    def __init__(self, line_number: int, message: str) -> None:
        self.line_number = line_number
        super().__init__(f"Invalid sandbox event on line {line_number}: {message}")


def parse_event_line(raw_line: str, line_number: int) -> SandboxEventRecord:
    """Parse and strictly validate a single JSONL line from a sandbox container."""
    try:
        raw_obj = json.loads(raw_line)
    except json.JSONDecodeError as exc:
        raise EventValidationError(line_number, f"malformed JSON ({exc.msg})") from exc

    if not isinstance(raw_obj, dict):
        raise EventValidationError(line_number, "event record must be a JSON object")

    try:
        return SandboxEventRecord.model_validate(raw_obj)
    except ValidationError as exc:
        raise EventValidationError(line_number, str(exc)) from exc


def ingest_jsonl_events(
    db: Session,
    run_id: uuid.UUID,
    events_file: Path,
) -> list[Event]:
    """Validate and ingest all JSONL event lines produced by a sandbox run."""
    if not events_file.exists():
        logger.info("sandbox_no_events_file", run_id=str(run_id), path=str(events_file))
        return []

    ingested: list[Event] = []
    with events_file.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            record = parse_event_line(stripped, line_number)
            event = append_event(
                db,
                run_id,
                event_type=record.event_type.value,
                payload=record.payload,
                policy_decision=record.policy_decision,
                timestamp=record.timestamp,
            )
            ingested.append(event)

    logger.info("sandbox_events_ingested", run_id=str(run_id), count=len(ingested))
    return ingested
