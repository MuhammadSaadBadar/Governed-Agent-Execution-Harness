"""Unit tests for DockerRuntime isolation controls and container lifecycle."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
import requests

from app.sandbox.docker_runtime import DockerRuntime, build_container_kwargs
from app.sandbox.interface import (
    CONTAINER_DATA_DIR,
    CONTAINER_EVENTS_DIR,
    CONTAINER_EVENTS_FILE,
    CONTAINER_OUTPUT_FILE,
    CONTAINER_POLICY_DIR,
    CONTAINER_POLICY_FILE,
    SandboxError,
    SandboxSpec,
)


class FakeContainer:
    """Minimal Docker container test double."""

    def __init__(
        self,
        container_id: str,
        *,
        exit_code: int = 0,
        raise_timeout: bool = False,
        stdout: bytes = b"ok\n",
        stderr: bytes = b"",
    ) -> None:
        self.id = container_id
        self._exit_code = exit_code
        self._raise_timeout = raise_timeout
        self._stdout = stdout
        self._stderr = stderr
        self.killed = False
        self.removed_force = False
        self.wait_timeouts: list[int] = []

    def wait(self, timeout: int) -> dict[str, int]:
        self.wait_timeouts.append(timeout)
        if self._raise_timeout:
            raise requests.exceptions.ReadTimeout("container wait timed out")
        return {"StatusCode": self._exit_code}

    def logs(self, *, stdout: bool = True, stderr: bool = False) -> bytes:
        if stdout and not stderr:
            return self._stdout
        if stderr and not stdout:
            return self._stderr
        return self._stdout + self._stderr

    def kill(self) -> None:
        self.killed = True

    def remove(self, *, force: bool = False) -> None:
        self.removed_force = force


class FakeContainersAPI:
    """Fake `docker_client.containers` manager."""

    def __init__(self, container: FakeContainer) -> None:
        self._container = container
        self.last_run_kwargs: dict[str, Any] = {}

    def run(self, **kwargs: Any) -> FakeContainer:
        self.last_run_kwargs = kwargs
        return self._container

    def get(self, container_id: str) -> FakeContainer:
        assert container_id == self._container.id
        return self._container


class FakeDockerClient:
    """Fake Docker SDK client."""

    def __init__(self, container: FakeContainer) -> None:
        self.containers = FakeContainersAPI(container)


def test_build_container_kwargs_enforces_part_f1_controls(tmp_path: Path) -> None:
    """All Spec Part F1 security settings are applied on container launch."""
    events_dir = tmp_path / "run_events"
    data_dir = tmp_path / "readonly_data"
    policy_dir = tmp_path / "readonly_policy"
    run_id = uuid.uuid4()

    spec = SandboxSpec(
        run_id=run_id,
        image="harness-agent-sandbox:latest",
        entrypoint="/app/mock_agent/main.py",
        task="inspect docs",
        events_dir=events_dir,
        timeout_s=30,
        memory_mb=256,
        cpus=0.5,
        network_mode="none",
        data_dir=data_dir,
        policy_dir=policy_dir,
    )
    kwargs = build_container_kwargs(spec)

    assert kwargs["image"] == "harness-agent-sandbox:latest"
    assert kwargs["command"] == ["python", "/app/mock_agent/main.py"]
    assert kwargs["detach"] is True
    assert kwargs["user"] == "1000:1000"
    assert kwargs["network_mode"] == "none"
    assert kwargs["mem_limit"] == "256m"
    assert kwargs["memswap_limit"] == "256m"
    assert kwargs["nano_cpus"] == 500_000_000
    assert kwargs["read_only"] is True
    assert kwargs["tmpfs"] == {"/tmp": "rw,noexec,nosuid,size=64m"}
    assert kwargs["privileged"] is False
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["security_opt"] == ["no-new-privileges:true"]
    assert kwargs["pids_limit"] == 64

    volumes = kwargs["volumes"]
    assert volumes[str(events_dir.resolve())] == {"bind": CONTAINER_EVENTS_DIR, "mode": "rw"}
    assert volumes[str(data_dir.resolve())] == {"bind": CONTAINER_DATA_DIR, "mode": "ro"}
    assert volumes[str(policy_dir.resolve())] == {"bind": CONTAINER_POLICY_DIR, "mode": "ro"}
    assert all("docker.sock" not in host_path for host_path in volumes)

    env = kwargs["environment"]
    assert env["HARNESS_RUN_ID"] == str(run_id)
    assert env["HARNESS_TASK"] == "inspect docs"
    assert env["HARNESS_EVENTS_FILE"] == CONTAINER_EVENTS_FILE
    assert env["HARNESS_OUTPUT_FILE"] == CONTAINER_OUTPUT_FILE
    assert env["HARNESS_POLICY_FILE"] == CONTAINER_POLICY_FILE


def test_build_container_kwargs_rejects_host_network(tmp_path: Path) -> None:
    """Host network mode is explicitly forbidden."""
    spec = SandboxSpec(
        run_id=uuid.uuid4(),
        image="harness-agent-sandbox:latest",
        entrypoint="/app/mock_agent/main.py",
        task="bad net",
        events_dir=tmp_path / "events",
        network_mode="host",
    )
    with pytest.raises(SandboxError, match="Host network mode"):
        build_container_kwargs(spec)


def test_docker_runtime_start_wait_and_cleanup(tmp_path: Path) -> None:
    """DockerRuntime starts, waits cleanly, and force-removes container on cleanup."""
    fake_container = FakeContainer("cid-123", exit_code=0, stdout=b"done\n")
    runtime = DockerRuntime(client=FakeDockerClient(fake_container))

    spec = SandboxSpec(
        run_id=uuid.uuid4(),
        image="harness-agent-sandbox:latest",
        entrypoint="/app/mock_agent/main.py",
        task="ok task",
        events_dir=tmp_path / "events",
        timeout_s=15,
    )
    handle = runtime.start(spec)
    result = runtime.wait(handle, timeout_s=15)
    runtime.cleanup(handle)

    assert handle.container_id == "cid-123"
    assert result.exit_code == 0
    assert result.timed_out is False
    assert result.stdout == "done\n"
    assert fake_container.wait_timeouts == [15]
    assert fake_container.removed_force is True


def test_docker_runtime_timeout_and_kill(tmp_path: Path) -> None:
    """ReadTimeout from Docker wait reports timed_out=True and kill terminates container."""
    fake_container = FakeContainer("cid-sleep", raise_timeout=True)
    runtime = DockerRuntime(client=FakeDockerClient(fake_container))

    spec = SandboxSpec(
        run_id=uuid.uuid4(),
        image="harness-agent-sandbox:latest",
        entrypoint="/app/mock_agent/main.py",
        task="sleep:10",
        events_dir=tmp_path / "events",
        timeout_s=1,
    )
    handle = runtime.start(spec)
    result = runtime.wait(handle, timeout_s=1)
    runtime.kill(handle)
    runtime.cleanup(handle)

    assert result.timed_out is True
    assert result.exit_code == -1
    assert fake_container.killed is True
    assert fake_container.removed_force is True
