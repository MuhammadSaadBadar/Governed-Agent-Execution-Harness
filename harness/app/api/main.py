"""FastAPI application factory for the Governed Agent Execution Harness."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from app.api.routes import agents, approvals, evals, health, policies, runs
from app.config import Settings, configure_logging
from app.db.session import create_db_engine, create_session_factory
from app.eval.registry import EvaluatorRegistry, build_default_registry
from app.llm.gateway import LLMGateway
from app.sandbox.interface import SandboxRuntime
from app.worker.queue import RQRunQueue, RunQueue
from app.worker.state_machine import InvalidStateTransitionError


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
    run_queue: RunQueue | None = None,
    eval_registry: EvaluatorRegistry | None = None,
    llm_gateway: LLMGateway | None = None,
    sandbox_runtime: SandboxRuntime | None = None,
) -> FastAPI:
    """Create and wire a FastAPI application instance with injected dependencies."""
    resolved_settings = settings or Settings()
    configure_logging(resolved_settings.log_level)

    owns_engine = engine is None
    db_engine = engine or create_db_engine(resolved_settings.database_url)
    session_factory = create_session_factory(db_engine)

    owns_queue = run_queue is None
    queue: RunQueue = run_queue or RQRunQueue(resolved_settings.redis_url)

    registry = eval_registry or build_default_registry(
        settings=resolved_settings,
        llm_gateway=llm_gateway,
        sandbox_runtime=sandbox_runtime,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_queue:
                queue.close()
            if owns_engine:
                db_engine.dispose()

    app = FastAPI(
        title="Governed Agent Execution Harness",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.engine = db_engine
    app.state.session_factory = session_factory
    app.state.run_queue = queue
    app.state.eval_registry = registry

    @app.exception_handler(InvalidStateTransitionError)
    async def _handle_invalid_transition(
        _request: Request, exc: InvalidStateTransitionError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    app.include_router(health.router)
    app.include_router(agents.router)
    app.include_router(policies.router)
    app.include_router(evals.router)
    app.include_router(approvals.router)
    app.include_router(runs.router)

    return app
