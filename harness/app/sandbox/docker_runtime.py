"""Docker-backed SandboxRuntime enforcing Spec Part F1 isolation controls.

Note (Spec Part F4): Plain Docker shares the host Linux kernel and is not a
complete VM-grade security boundary; stronger isolation (e.g., gVisor `runsc`)
can be plugged in behind the `SandboxRuntime` protocol.
"""

from __future__ import annotations

import time
from typing import Any

import docker
import requests
import structlog
from docker.errors import APIError, NotFound

from app.sandbox.interface import (
    CONTAINER_DATA_DIR,
    CONTAINER_EVENTS_DIR,
    CONTAINER_EVENTS_FILE,
    CONTAINER_OUTPUT_FILE,
    CONTAINER_POLICY_DIR,
    CONTAINER_POLICY_FILE,
    SandboxError,
    SandboxHandle,
    SandboxResult,
    SandboxSpec,
)

logger = structlog.get_logger(__name__)

SANDBOX_USER = "1000:1000"
SANDBOX_PIDS_LIMIT = 64
SANDBOX_TMPFS_SPEC = "rw,noexec,nosuid,size=64m"


def build_container_kwargs(spec: SandboxSpec) -> dict[str, Any]:
    """Build hardened Docker `containers.run` keyword arguments from a SandboxSpec."""
    if spec.network_mode == "host":
        raise SandboxError("Host network mode is forbidden for sandbox containers")
    if spec.memory_mb <= 0:
        raise SandboxError("memory_mb must be positive")
    if spec.cpus <= 0:
        raise SandboxError("cpus must be positive")
    if spec.timeout_s <= 0:
        raise SandboxError("timeout_s must be positive")

    events_host_path = str(spec.events_dir.resolve())
    if "docker.sock" in events_host_path:
        raise SandboxError("Mounting the Docker socket into a sandbox is forbidden")

    volumes: dict[str, dict[str, str]] = {
        events_host_path: {"bind": CONTAINER_EVENTS_DIR, "mode": "rw"},
    }
    if spec.data_dir is not None:
        data_host_path = str(spec.data_dir.resolve())
        if "docker.sock" in data_host_path:
            raise SandboxError("Mounting the Docker socket into a sandbox is forbidden")
        volumes[data_host_path] = {"bind": CONTAINER_DATA_DIR, "mode": "ro"}

    if spec.policy_dir is not None:
        policy_host_path = str(spec.policy_dir.resolve())
        if "docker.sock" in policy_host_path:
            raise SandboxError("Mounting the Docker socket into a sandbox is forbidden")
        volumes[policy_host_path] = {"bind": CONTAINER_POLICY_DIR, "mode": "ro"}

    environment: dict[str, str] = {
        **spec.extra_env,
        "HARNESS_RUN_ID": str(spec.run_id),
        "HARNESS_TASK": spec.task,
        "HARNESS_EVENTS_FILE": CONTAINER_EVENTS_FILE,
        "HARNESS_OUTPUT_FILE": CONTAINER_OUTPUT_FILE,
    }
    if spec.policy_dir is not None:
        environment["HARNESS_POLICY_FILE"] = CONTAINER_POLICY_FILE

    command: list[str] | None = ["python", spec.entrypoint] if spec.entrypoint else None

    return {
        "image": spec.image,
        "command": command,
        "detach": True,
        "user": SANDBOX_USER,
        "network_mode": spec.network_mode,
        "mem_limit": f"{spec.memory_mb}m",
        "memswap_limit": f"{spec.memory_mb}m",
        "nano_cpus": int(spec.cpus * 1_000_000_000),
        "read_only": True,
        "tmpfs": {"/tmp": SANDBOX_TMPFS_SPEC},
        "privileged": False,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "pids_limit": SANDBOX_PIDS_LIMIT,
        "volumes": volumes,
        "environment": environment,
        "labels": {
            "harness.managed": "true",
            "harness.run_id": str(spec.run_id),
        },
    }


def _decode_logs(raw: Any) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return str(raw) if raw is not None else ""


class DockerRuntime:
    """SandboxRuntime implementation backed by the Docker SDK for Python."""

    def __init__(self, client: Any | None = None) -> None:
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = docker.from_env()
        return self._client

    def start(self, spec: SandboxSpec) -> SandboxHandle:
        """Create and start a hardened ephemeral sandbox container."""
        spec.events_dir.mkdir(parents=True, exist_ok=True)
        kwargs = build_container_kwargs(spec)
        container = self._get_client().containers.run(**kwargs)
        handle = SandboxHandle(
            container_id=str(container.id),
            run_id=spec.run_id,
            events_dir=spec.events_dir,
        )
        logger.info(
            "sandbox_started",
            run_id=str(spec.run_id),
            container_id=handle.container_id,
            image=spec.image,
            network_mode=spec.network_mode,
        )
        return handle

    def wait(self, handle: SandboxHandle, timeout_s: int) -> SandboxResult:
        """Wait up to `timeout_s` seconds for the container to exit."""
        started = time.perf_counter()
        container = self._get_client().containers.get(handle.container_id)
        try:
            response = container.wait(timeout=timeout_s)
            exit_code = int(response.get("StatusCode", -1))
            timed_out = False
        except (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectionError,
            TimeoutError,
        ):
            exit_code = -1
            timed_out = True

        stdout = _decode_logs(container.logs(stdout=True, stderr=False))
        stderr = _decode_logs(container.logs(stdout=False, stderr=True))
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))

        logger.info(
            "sandbox_wait_finished",
            run_id=str(handle.run_id),
            container_id=handle.container_id,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=duration_ms,
        )
        return SandboxResult(
            exit_code=exit_code,
            timed_out=timed_out,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
        )

    def kill(self, handle: SandboxHandle) -> None:
        """Force-kill a running sandbox container."""
        try:
            container = self._get_client().containers.get(handle.container_id)
            container.kill()
            logger.warning(
                "sandbox_killed",
                run_id=str(handle.run_id),
                container_id=handle.container_id,
            )
        except NotFound:
            return
        except APIError as exc:
            # Container may already have exited between wait timeout and kill.
            if exc.status_code in (404, 409):
                return
            raise

    def cleanup(self, handle: SandboxHandle) -> None:
        """Force-remove the ephemeral sandbox container so none leak."""
        try:
            container = self._get_client().containers.get(handle.container_id)
            container.remove(force=True)
            logger.info(
                "sandbox_cleaned_up",
                run_id=str(handle.run_id),
                container_id=handle.container_id,
            )
        except NotFound:
            return
