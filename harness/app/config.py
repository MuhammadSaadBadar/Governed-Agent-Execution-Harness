"""Application configuration and structured logging setup."""

from __future__ import annotations

import logging
from typing import cast

import structlog
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or a local `.env` file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = "postgresql+psycopg://harness:harness@localhost:5432/harness"

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Sandbox
    sandbox_image: str = "harness-agent-sandbox:latest"
    sandbox_timeout_s: int = 120
    sandbox_memory_mb: int = 256
    sandbox_cpus: float = 0.5
    runs_dir: str = "/var/harness/runs"

    # LLM
    default_model: str = "ollama/llama3"
    ollama_base_url: str = "http://host.docker.internal:11434"
    gemini_api_key: str | None = None
    groq_api_key: str | None = None
    openrouter_api_key: str | None = None

    # Policy & Approvals
    policy_abort_on_deny: bool = True
    approval_gate_enabled: bool = True
    approval_timeout_s: int = 600
    approval_poll_interval_s: float = 0.25

    # App
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"


def configure_logging(log_level: str = "INFO") -> None:
    """Configure JSON structured logging with contextvars support."""
    level_value = getattr(logging, log_level.upper(), logging.INFO)
    level = cast(int, level_value) if isinstance(level_value, int) else logging.INFO

    logging.basicConfig(level=level, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
