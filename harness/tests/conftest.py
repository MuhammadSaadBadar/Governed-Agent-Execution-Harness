"""Shared pytest fixtures for database, queue, and FastAPI API tests."""

from __future__ import annotations

import os
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app.api.main import create_app
from app.db.base import Base
from app.db.session import create_db_engine, create_session_factory


class RecordingRunQueue:
    """In-memory RunQueue test double that records enqueued run IDs."""

    def __init__(self) -> None:
        self.enqueued_run_ids: list[uuid.UUID] = []
        self.fail_with: Exception | None = None
        self.closed = False

    def enqueue_run(self, run_id: uuid.UUID) -> str:
        """Record an enqueued run ID or raise `fail_with` if configured."""
        if self.fail_with is not None:
            raise self.fail_with
        self.enqueued_run_ids.append(run_id)
        return f"test-job-{len(self.enqueued_run_ids)}"

    def close(self) -> None:
        """Mark the queue as closed."""
        self.closed = True


@pytest.fixture()
def db_engine(tmp_path: Path) -> Generator[Engine, None, None]:
    """Provide an isolated database engine (Postgres if TEST_DATABASE_URL is set, else SQLite)."""
    database_url = os.getenv("TEST_DATABASE_URL")
    if database_url:
        engine = create_db_engine(database_url)
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
    else:
        db_file = tmp_path / "test_harness.db"
        engine = create_db_engine(
            f"sqlite:///{db_file}",
            connect_args={"check_same_thread": False},
        )
        Base.metadata.create_all(bind=engine)

    try:
        yield engine
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture()
def db_session(db_engine: Engine) -> Generator[Session, None, None]:
    """Provide a database session bound to the isolated test engine."""
    session_factory = create_session_factory(db_engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def run_queue() -> RecordingRunQueue:
    """Provide an isolated in-memory RunQueue recording enqueued runs."""
    return RecordingRunQueue()


@pytest.fixture()
def client(
    db_engine: Engine,
    run_queue: RecordingRunQueue,
) -> Generator[TestClient, None, None]:
    """Provide a FastAPI TestClient wired to isolated DB and queue fixtures."""
    app = create_app(engine=db_engine, run_queue=run_queue)
    with TestClient(app) as test_client:
        yield test_client
