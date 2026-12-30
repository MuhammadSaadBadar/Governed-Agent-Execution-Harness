"""Swappable sandbox runtime protocol and data types (Spec Part B4)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

CONTAINER_EVENTS_DIR = "/run_events"
CONTAINER_DATA_DIR = "/data"
CONTAINER_POLICY_DIR = "/run_policy"
CONTAINER_EVENTS_FILE = f"{CONTAINER_EVENTS_DIR}/events.jsonl"
CONTAINER_OUTPUT_FILE = f"{CONTAINER_EVENTS_DIR}/output.json"
CONTAINER_POLICY_FILE = f"{CONTAINER_POLICY_DIR}/policy.json"


class SandboxError(RuntimeError):
    """Base error raised for sandbox lifecycle failures."""


class SandboxTimeoutError(SandboxError):
    """Raised when a sandbox container exceeds its wall-clock timeout."""


class SandboxExecutionError(SandboxError):
    """Raised when a sandbox container exits with a non-zero exit code."""

    def __init__(self, message: str, *, exit_code: int, stderr: str = "") -> None:
        self.exit_code = exit_code
        self.stderr = stderr
        super().__init__(message)


@dataclass(frozen=True)
class SandboxSpec:
    """Configuration for launching a single isolated agent container."""

    run_id: uuid.UUID
    image: str
    entrypoint: str
    task: str
    events_dir: Path
    timeout_s: int = 120
    memory_mb: int = 256
    cpus: float = 0.5
    network_mode: str = "none"
    data_dir: Path | None = None
    policy_dir: Path | None = None
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SandboxHandle:
    """Reference to a running or completed sandbox container."""

    container_id: str
    run_id: uuid.UUID
    events_dir: Path


@dataclass(frozen=True)
class SandboxResult:
    """Result returned when waiting for a sandbox container to finish."""

    exit_code: int
    timed_out: bool
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0


class SandboxRuntime(Protocol):
    """Interface for starting, waiting on, killing, and cleaning up sandboxes."""

    def start(self, spec: SandboxSpec) -> SandboxHandle:
        """Start an isolated sandbox container for the given spec."""
        ...

    def wait(self, handle: SandboxHandle, timeout_s: int) -> SandboxResult:
        """Wait up to `timeout_s` seconds for the sandbox container to exit."""
        ...

    def kill(self, handle: SandboxHandle) -> None:
        """Forcefully terminate a running sandbox container."""
        ...

    def cleanup(self, handle: SandboxHandle) -> None:
        """Remove an ephemeral sandbox container after execution."""
        ...
