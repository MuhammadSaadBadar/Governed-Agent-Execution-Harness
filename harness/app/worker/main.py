"""Worker process entrypoint: crash recovery followed by RQ work loop."""

from __future__ import annotations

import os
import uuid

import redis
import structlog
from rq import SimpleWorker, Worker

from app.config import Settings, configure_logging
from app.db.session import create_db_engine, create_session_factory
from app.worker.jobs import recover_stuck_runs
from app.worker.queue import RUNS_QUEUE_NAME

logger = structlog.get_logger(__name__)


def run_startup_recovery(settings: Settings) -> list[uuid.UUID]:
    """Fail any stuck `running` runs from a prior crashed worker process."""
    engine = create_db_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    session = session_factory()
    try:
        return recover_stuck_runs(session)
    finally:
        session.close()
        engine.dispose()


def start_worker(settings: Settings | None = None) -> None:
    """Start the RQ worker listening on the `runs` queue."""
    resolved = settings or Settings()
    configure_logging(resolved.log_level)

    run_startup_recovery(resolved)

    redis_conn = redis.Redis.from_url(resolved.redis_url)
    worker_cls = SimpleWorker if os.name == "nt" else Worker
    worker = worker_cls([RUNS_QUEUE_NAME], connection=redis_conn)
    logger.info("worker_starting", queue=RUNS_QUEUE_NAME, worker_class=worker_cls.__name__)
    try:
        worker.work()
    finally:
        redis_conn.close()


if __name__ == "__main__":
    start_worker()
