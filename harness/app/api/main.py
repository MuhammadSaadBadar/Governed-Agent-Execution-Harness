"""FastAPI application factory for the Governed Agent Execution Harness."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine

from app.api.routes import agents, health, runs
from app.config import Settings, configure_logging
from app.db.session import create_db_engine, create_session_factory


def create_app(
    settings: Settings | None = None,
    engine: Engine | None = None,
) -> FastAPI:
    """Create and wire a FastAPI application instance with injected dependencies."""
    resolved_settings = settings or Settings()
    configure_logging(resolved_settings.log_level)

    owns_engine = engine is None
    db_engine = engine or create_db_engine(resolved_settings.database_url)
    session_factory = create_session_factory(db_engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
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

    app.include_router(health.router)
    app.include_router(agents.router)
    app.include_router(runs.router)

    return app
