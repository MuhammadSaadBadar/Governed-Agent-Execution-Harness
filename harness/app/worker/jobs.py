"""Background worker job handlers, sandbox orchestration, and crash recovery."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit.ingestor import ingest_jsonl_events
from app.config import Settings, configure_logging
from app.db.models import Agent, Policy, Run, RunStatus
from app.db.session import create_db_engine, create_session_factory
from app.eval.registry import EvaluatorRegistry, build_default_registry
from app.eval.runner import evaluate_run
from app.sandbox.docker_runtime import DockerRuntime
from app.sandbox.interface import (
    SandboxExecutionError,
    SandboxHandle,
    SandboxResult,
    SandboxRuntime,
    SandboxSpec,
    SandboxTimeoutError,
)
from app.worker.approvals import ApprovalError, handle_approval_request
from app.worker.enforcement import PolicyViolationError, enforce_and_ingest_events
from app.worker.state_machine import transition_run

logger = structlog.get_logger(__name__)

STUCK_RUN_ERROR = "worker_crashed_before_completion"

RunExecutor = Callable[[Run], dict[str, Any]]


def _read_sandbox_output(output_file: Path, stdout: str, exit_code: int) -> dict[str, Any]:
    """Read structured JSON output from the sandbox run directory if present."""
    if output_file.exists():
        raw = json.loads(output_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Sandbox output.json must contain a JSON object")
        return raw
    return {"exit_code": exit_code, "stdout": stdout.strip()}


def _write_policy_snapshot(policy_dir: Path, policy: Policy) -> None:
    """Write an immutable read-only policy snapshot for sandbox SDK pre-checks."""
    policy_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "id": str(policy.id),
        "name": policy.name,
        "version": policy.version,
        "config": policy.config,
    }
    (policy_dir / "policy.json").write_text(json.dumps(snapshot, indent=2), encoding="utf-8")


def _wait_with_approval_monitor(
    db: Session,
    run: Run,
    policy: Policy,
    runtime: SandboxRuntime,
    handle: SandboxHandle,
    spec: SandboxSpec,
    settings: Settings,
) -> tuple[SandboxResult, set[str]]:
    """Wait on a running sandbox while monitoring for human-approval requests."""
    approved_tools: set[str] = set()
    handled_requests: set[str] = set()
    total_wait_cap = spec.timeout_s + settings.approval_timeout_s + 5

    active_started = time.monotonic()
    active_elapsed = 0.0

    with ThreadPoolExecutor(max_workers=1) as pool:
        wait_future = pool.submit(runtime.wait, handle, total_wait_cap)

        while not wait_future.done():
            for req_path in sorted(spec.events_dir.glob("approval_request_*.json")):
                if req_path.name in handled_requests:
                    continue
                handled_requests.add(req_path.name)
                active_elapsed += time.monotonic() - active_started

                tool_name, decision = handle_approval_request(
                    db,
                    run,
                    policy,
                    spec.events_dir,
                    req_path,
                    timeout_s=settings.approval_timeout_s,
                    poll_interval_s=settings.approval_poll_interval_s,
                )
                if decision == "approved":
                    approved_tools.add(tool_name)
                active_started = time.monotonic()

            current_active = active_elapsed + (time.monotonic() - active_started)
            if current_active >= spec.timeout_s:
                runtime.kill(handle)
                result = SandboxResult(
                    exit_code=-1,
                    timed_out=True,
                    duration_ms=int(current_active * 1000),
                )
                return result, approved_tools

            time.sleep(min(0.05, settings.approval_poll_interval_s))

        result = wait_future.result()
        return result, approved_tools


def run_in_sandbox(
    db: Session,
    run: Run,
    agent: Agent,
    runtime: SandboxRuntime,
    settings: Settings,
) -> dict[str, Any]:
    """Run an agent in an ephemeral sandbox, enforce policy, approvals & timeout, and clean up."""
    runs_root = Path(settings.runs_dir)
    events_dir = runs_root / str(run.id)
    events_dir.mkdir(parents=True, exist_ok=True)

    policy: Policy | None = db.get(Policy, agent.policy_id) if agent.policy_id is not None else None
    policy_dir: Path | None = None
    extra_env: dict[str, str] = {}
    enable_approvals = policy is not None and settings.approval_gate_enabled

    if policy is not None:
        policy_dir = runs_root / f"{run.id}_policy"
        _write_policy_snapshot(policy_dir, policy)
        if enable_approvals:
            extra_env["HARNESS_APPROVAL_WAIT"] = "1"
            extra_env["HARNESS_APPROVAL_TIMEOUT_S"] = str(settings.approval_timeout_s)

    spec = SandboxSpec(
        run_id=run.id,
        image=settings.sandbox_image,
        entrypoint=agent.entrypoint,
        task=run.task,
        events_dir=events_dir,
        timeout_s=settings.sandbox_timeout_s,
        memory_mb=settings.sandbox_memory_mb,
        cpus=settings.sandbox_cpus,
        network_mode="none",
        policy_dir=policy_dir,
        extra_env=extra_env,
    )

    handle = runtime.start(spec)
    approved_tools: set[str] = set()
    approval_error: ApprovalError | None = None
    result: SandboxResult | None = None

    try:
        if enable_approvals and policy is not None:
            try:
                result, approved_tools = _wait_with_approval_monitor(
                    db,
                    run,
                    policy,
                    runtime,
                    handle,
                    spec,
                    settings,
                )
            except ApprovalError as exc:
                approval_error = exc
                runtime.kill(handle)
        else:
            result = runtime.wait(handle, timeout_s=spec.timeout_s)
            if result.timed_out:
                runtime.kill(handle)
    finally:
        runtime.cleanup(handle)

    events_file = events_dir / "events.jsonl"
    abort_reason: str | None = None
    violations: list[str] = []
    discrepancies: list[str] = []
    runtime_s = (result.duration_ms / 1000.0) if result is not None else 0.0

    if policy is not None:
        enforcement = enforce_and_ingest_events(
            db,
            run.id,
            events_file,
            policy,
            abort_on_deny=settings.policy_abort_on_deny,
            runtime_s=runtime_s,
            approved_tools=approved_tools,
        )
        run.total_cost_usd = enforcement.total_cost_usd
        abort_reason = enforcement.abort_reason
        violations = enforcement.violations
        discrepancies = enforcement.discrepancies
    else:
        ingest_jsonl_events(db, run.id, events_file)

    db.commit()

    if approval_error is not None:
        raise approval_error

    assert result is not None
    if result.timed_out:
        raise SandboxTimeoutError(f"Sandbox timed out after {spec.timeout_s}s for run '{run.id}'")

    if abort_reason is not None:
        raise PolicyViolationError(
            abort_reason,
            violations=violations,
            discrepancies=discrepancies,
        )

    if result.exit_code != 0:
        raise SandboxExecutionError(
            f"Sandbox exited with code {result.exit_code}: {result.stderr.strip()}",
            exit_code=result.exit_code,
            stderr=result.stderr,
        )

    return _read_sandbox_output(events_dir / "output.json", result.stdout, result.exit_code)


def recover_stuck_runs(db: Session) -> list[uuid.UUID]:
    """Mark any runs left in `running` state after a worker crash as `failed`."""
    stmt = select(Run).where(Run.status == RunStatus.RUNNING.value)
    stuck_runs = list(db.scalars(stmt).all())
    recovered_ids: list[uuid.UUID] = []

    for run in stuck_runs:
        transition_run(db, run, RunStatus.FAILED, error=STUCK_RUN_ERROR)
        recovered_ids.append(run.id)

    if recovered_ids:
        db.commit()
        logger.warning(
            "recovered_stuck_runs",
            count=len(recovered_ids),
            run_ids=[str(rid) for rid in recovered_ids],
        )
    else:
        logger.info("startup_recovery_clean", count=0)

    return recovered_ids


def execute_run(
    db: Session,
    run_id: uuid.UUID,
    *,
    runtime: SandboxRuntime | None = None,
    settings: Settings | None = None,
    executor: RunExecutor | None = None,
    eval_registry: EvaluatorRegistry | None = None,
) -> Run:
    """Execute a pending run through `pending -> running -> completed` (or `failed`)."""
    structlog.contextvars.bind_contextvars(run_id=str(run_id))
    try:
        run = db.get(Run, run_id)
        if run is None:
            raise LookupError(f"Run '{run_id}' not found")

        agent = db.get(Agent, run.agent_id)
        if agent is None:
            raise LookupError(f"Agent '{run.agent_id}' not found for run '{run_id}'")

        transition_run(db, run, RunStatus.RUNNING)
        db.commit()
        logger.info("run_execution_started", agent_id=str(run.agent_id))

        resolved_settings = settings or Settings()
        resolved_runtime: SandboxRuntime | None = runtime

        try:
            if executor is not None:
                output = executor(run)
            else:
                resolved_runtime = runtime or DockerRuntime()
                output = run_in_sandbox(db, run, agent, resolved_runtime, resolved_settings)
        except Exception as exc:
            db.rollback()
            failed_run = db.get(Run, run_id)
            if failed_run is not None and failed_run.status in (
                RunStatus.RUNNING.value,
                RunStatus.AWAITING_APPROVAL.value,
            ):
                transition_run(db, failed_run, RunStatus.FAILED, error=str(exc))
                db.commit()
            logger.error("run_execution_failed", error=str(exc))
            raise

        active_run = db.get(Run, run_id)
        assert active_run is not None
        transition_run(db, active_run, RunStatus.COMPLETED, output=output)
        db.commit()
        db.refresh(active_run)
        logger.info("run_execution_completed", latency_ms=active_run.total_latency_ms)

        if agent.eval_suite_id is not None:
            registry = eval_registry or build_default_registry(
                settings=resolved_settings,
                sandbox_runtime=resolved_runtime,
            )
            eval_result = evaluate_run(db, active_run.id, agent.eval_suite_id, registry=registry)
            logger.info(
                "run_auto_evaluated",
                suite_id=str(agent.eval_suite_id),
                score=float(eval_result.score),
                passed=eval_result.passed,
            )

        return active_run
    finally:
        structlog.contextvars.unbind_contextvars("run_id")


def process_run(run_id_str: str) -> str:
    """RQ job entrypoint that loads Settings, runs the sandbox, and returns final status."""
    settings = Settings()
    configure_logging(settings.log_level)

    engine = create_db_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    session = session_factory()
    try:
        run = execute_run(session, uuid.UUID(run_id_str), settings=settings)
        return run.status
    finally:
        session.close()
        engine.dispose()
