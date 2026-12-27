"""Redis/RQ job queue interface and FastAPI dependency."""

from __future__ import annotations

import uuid
from typing import Protocol, cast

import redis
from fastapi import Request
from rq import Queue

RUNS_QUEUE_NAME = "runs"


class RunQueue(Protocol):
    """Queue abstraction for scheduling runs to background workers."""

    def enqueue_run(self, run_id: uuid.UUID) -> str:
        """Enqueue a run by ID and return the created job ID."""
        ...

    def close(self) -> None:
        """Release underlying queue resources."""
        ...


class RQRunQueue:
    """RQ-backed run queue using Redis."""

    def __init__(self, redis_url: str, queue_name: str = RUNS_QUEUE_NAME) -> None:
        self._redis: redis.Redis = redis.Redis.from_url(redis_url)
        self._queue = Queue(name=queue_name, connection=self._redis)

    def enqueue_run(self, run_id: uuid.UUID) -> str:
        """Enqueue `process_run` for the given run ID and return the RQ job ID."""
        job = self._queue.enqueue("app.worker.jobs.process_run", str(run_id))
        return str(job.id)

    def close(self) -> None:
        """Close the Redis client connection."""
        self._redis.close()


def get_queue(request: Request) -> RunQueue:
    """FastAPI dependency returning the injected RunQueue from app state."""
    return cast(RunQueue, request.app.state.run_queue)
