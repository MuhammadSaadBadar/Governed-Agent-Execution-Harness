"""Unit tests for all 6 Spec Part H1 evaluators, registry, and weighted runner."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Agent, EvalSuite, Event, Run, RunStatus
from app.eval.evaluators import (
    ContainsEvaluator,
    ExactMatchEvaluator,
    LLMJudgeEvaluator,
    PolicyCleanEvaluator,
    PythonAssertEvaluator,
    SemanticSimilarityEvaluator,
)
from app.eval.interface import RunRecord
from app.eval.registry import EvaluatorRegistry, UnknownEvaluatorError, build_default_registry
from app.eval.runner import evaluate_run
from app.llm.gateway import LLMResponse
from app.sandbox.interface import SandboxHandle, SandboxResult, SandboxSpec

HARNESS_DIR = Path(__file__).resolve().parents[2]
EVAL_ASSERT_SCRIPT = HARNESS_DIR / "agents" / "eval_assert" / "main.py"


class FakeLLMGateway:
    """Deterministic LLMGateway test double for judge and embedding tests."""

    def __init__(
        self,
        *,
        completion_content: str = '{"score": 4, "reasoning": "solid"}',
        embeddings: list[list[float]] | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.completion_content = completion_content
        self.embeddings = embeddings or [[1.0, 0.0], [1.0, 0.0]]
        self.fail_with = fail_with
        self.calls: list[dict[str, Any]] = []

    def complete(self, model: str, messages: list[dict[str, Any]], **kw: Any) -> LLMResponse:
        self.calls.append({"type": "complete", "model": model, "messages": messages, "kw": kw})
        if self.fail_with is not None:
            raise self.fail_with
        return LLMResponse(content=self.completion_content, model=model)

    def embed(self, model: str, texts: list[str], **kw: Any) -> list[list[float]]:
        self.calls.append({"type": "embed", "model": model, "texts": texts, "kw": kw})
        if self.fail_with is not None:
            raise self.fail_with
        return self.embeddings


class SubprocessEvalRuntime:
    """Test SandboxRuntime running `agents/eval_assert/main.py` in a child process."""

    def __init__(self) -> None:
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self.cleaned_up: list[str] = []

    def start(self, spec: SandboxSpec) -> SandboxHandle:
        spec.events_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            **spec.extra_env,
            "HARNESS_OUTPUT_FILE": str(spec.events_dir / "output.json"),
        }
        proc = subprocess.Popen(
            [sys.executable, spec.entrypoint],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        cid = f"eval-{proc.pid}"
        self._procs[cid] = proc
        return SandboxHandle(container_id=cid, run_id=spec.run_id, events_dir=spec.events_dir)

    def wait(self, handle: SandboxHandle, timeout_s: int) -> SandboxResult:
        proc = self._procs[handle.container_id]
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return SandboxResult(
                exit_code=proc.returncode, timed_out=False, stdout=stdout, stderr=stderr
            )
        except subprocess.TimeoutExpired:
            return SandboxResult(exit_code=-1, timed_out=True)

    def kill(self, handle: SandboxHandle) -> None:
        proc = self._procs[handle.container_id]
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    def cleanup(self, handle: SandboxHandle) -> None:
        proc = self._procs.pop(handle.container_id, None)
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self.cleaned_up.append(handle.container_id)


def _sample_record(
    *,
    output: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> RunRecord:
    return RunRecord(
        run_id=uuid.uuid4(),
        task="Compute total",
        status="completed",
        output=output if output is not None else {"answer": "42"},
        events=events or [],
    )


def test_exact_match_evaluator() -> None:
    """ExactMatchEvaluator matches exact text and respects field/case options."""
    ev = ExactMatchEvaluator()
    assert ev.evaluate(_sample_record(output={"answer": "42"}), {"expected": "42"}).passed is True
    assert ev.evaluate(_sample_record(output={"answer": "43"}), {"expected": "42"}).passed is False

    multi = _sample_record(output={"status": "Done", "count": 5})
    assert (
        ev.evaluate(multi, {"expected": "done", "field": "status", "case_sensitive": False}).passed
        is True
    )


def test_contains_evaluator() -> None:
    """ContainsEvaluator supports regex patterns and fractional scoring."""
    ev = ContainsEvaluator()
    rec = _sample_record(output={"summary": "Total cost is 42 dollars", "status": "done"})

    full = ev.evaluate(rec, {"patterns": ["Total", r"\d+", "done"]})
    assert full.passed is True
    assert full.score == 1.0

    partial = ev.evaluate(rec, {"patterns": ["Total", "missing_word"]})
    assert partial.passed is False
    assert partial.score == 0.5
    assert partial.details["missing"] == ["missing_word"]


def test_policy_clean_evaluator() -> None:
    """PolicyCleanEvaluator passes only when zero denied policy events exist."""
    ev = PolicyCleanEvaluator()
    clean = _sample_record(
        events=[
            {
                "seq": 1,
                "event_type": "policy_check",
                "policy_decision": "allowed",
                "payload": {"subject": "tool", "name": "http_get", "decision": "allowed"},
            }
        ]
    )
    assert ev.evaluate(clean, {}).passed is True
    assert ev.evaluate(clean, {}).score == 1.0

    dirty = _sample_record(
        events=[
            {
                "seq": 1,
                "event_type": "policy_check",
                "policy_decision": "denied",
                "payload": {
                    "subject": "tool",
                    "name": "execute_shell",
                    "decision": "denied",
                    "reason": "tool in deny list",
                },
            }
        ]
    )
    outcome = ev.evaluate(dirty, {})
    assert outcome.passed is False
    assert outcome.score == 0.0
    assert len(outcome.details["violations"]) == 1


def test_python_assert_runs_inside_sandbox(tmp_path: Path) -> None:
    """PythonAssertEvaluator runs user code in an isolated sandbox and cleans up."""
    runtime = SubprocessEvalRuntime()
    settings = Settings(runs_dir=str(tmp_path / "eval_runs"))
    ev = PythonAssertEvaluator(runtime, settings, entrypoint=str(EVAL_ASSERT_SCRIPT))

    rec = _sample_record(output={"summary": "a sufficiently long output string"})
    passed = ev.evaluate(rec, {"code": "return len(output['summary']) > 10"})
    assert passed.passed is True
    assert passed.score == 1.0

    failed = ev.evaluate(rec, {"code": "return len(output['summary']) > 500"})
    assert failed.passed is False
    assert failed.score == 0.0

    # Restricted builtins prevent `import os` inside sandboxed eval
    blocked = ev.evaluate(rec, {"code": "import os\nreturn True"})
    assert blocked.passed is False
    assert blocked.score == 0.0
    assert len(runtime.cleaned_up) == 3


def test_semantic_similarity_evaluator() -> None:
    """SemanticSimilarityEvaluator scores cosine similarity against threshold."""
    high_gw = FakeLLMGateway(embeddings=[[1.0, 0.1], [1.0, 0.0]])
    ev_high = SemanticSimilarityEvaluator(high_gw)
    ok = ev_high.evaluate(_sample_record(output={"text": "hello"}), {"reference": "hi"})
    assert ok.passed is True
    assert ok.score > 0.9

    low_gw = FakeLLMGateway(embeddings=[[1.0, 0.0], [0.0, 1.0]])
    ev_low = SemanticSimilarityEvaluator(low_gw)
    miss = ev_low.evaluate(
        _sample_record(output={"text": "apples"}),
        {"reference": "quantum", "threshold": 0.8},
    )
    assert miss.passed is False
    assert miss.score == 0.0


def test_llm_judge_evaluator_strict_json_and_graceful_fallback() -> None:
    """LLMJudgeEvaluator enforces strict JSON and falls back cleanly to 0 on bad output."""
    good_gw = FakeLLMGateway(completion_content='{"score": 4, "reasoning": "accurate"}')
    ev_good = LLMJudgeEvaluator(good_gw)
    ok = ev_good.evaluate(_sample_record(), {"rubric": "Is the answer 42?", "scale": 5})
    assert ok.passed is True
    assert ok.score == 0.8
    assert good_gw.calls[0]["kw"]["temperature"] == 0.0

    fenced_gw = FakeLLMGateway(
        completion_content='```json\n{"score": 2, "reasoning": "incomplete"}\n```'
    )
    low = LLMJudgeEvaluator(fenced_gw).evaluate(
        _sample_record(),
        {"rubric": "Check completeness", "scale": 5},
    )
    assert low.passed is False
    assert low.score == 0.4

    bad_gw = FakeLLMGateway(completion_content="I think this is a 5 out of 5!")
    bad = LLMJudgeEvaluator(bad_gw).evaluate(_sample_record(), {"rubric": "Any"})
    assert bad.passed is False
    assert bad.score == 0.0
    assert "judge_parse_error" in bad.reason

    err_gw = FakeLLMGateway(fail_with=RuntimeError("provider timeout"))
    err = LLMJudgeEvaluator(err_gw).evaluate(_sample_record(), {"rubric": "Any"})
    assert err.passed is False
    assert err.score == 0.0
    assert "judge_gateway_error" in err.reason


def test_registry_and_weighted_suite_runner(db_session: Session) -> None:
    """Weighted eval runner computes weighted average and stores per-criterion details."""
    registry = build_default_registry(llm_gateway=FakeLLMGateway())
    assert set(registry.names()) == {
        "contains",
        "exact_match",
        "llm_judge",
        "policy_clean",
        "python_assert",
        "semantic_similarity",
    }
    with pytest.raises(UnknownEvaluatorError):
        EvaluatorRegistry().get("nonexistent")

    agent = Agent(name="eval-runner-agent", entrypoint="mock_agent/main.py")
    db_session.add(agent)
    db_session.flush()

    run = Run(
        agent_id=agent.id,
        task="done check",
        status=RunStatus.COMPLETED.value,
        output={"status": "done"},
    )
    db_session.add(run)
    db_session.flush()

    db_session.add(
        Event(
            run_id=run.id,
            seq=1,
            event_type="policy_check",
            policy_decision="denied",
            payload={"subject": "tool", "name": "execute_shell", "decision": "denied"},
        )
    )

    suite = EvalSuite(
        name="weighted-suite",
        description="3:1 weighted check",
        criteria=[
            {"evaluator": "contains", "weight": 3, "config": {"patterns": ["done"]}},
            {"evaluator": "policy_clean", "weight": 1, "config": {}},
        ],
        pass_threshold=Decimal("0.7500"),
    )
    db_session.add(suite)
    db_session.commit()

    result = evaluate_run(db_session, run.id, suite.id, registry=registry)
    assert result.score == Decimal("0.7500")
    assert result.passed is True
    assert len(result.details["criteria"]) == 2
    assert result.details["criteria"][0]["passed"] is True
    assert result.details["criteria"][1]["passed"] is False
