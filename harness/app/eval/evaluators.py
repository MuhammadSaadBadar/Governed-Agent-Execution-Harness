"""Built-in evaluators implementing Spec Part H1 and H3."""

from __future__ import annotations

import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

import structlog

from app.config import Settings
from app.eval.interface import EvalOutcome, RunRecord, extract_output_text
from app.llm.gateway import LLMGateway
from app.sandbox.interface import SandboxRuntime, SandboxSpec

logger = structlog.get_logger(__name__)

JUDGE_SYSTEM_PROMPT = (
    "You are an impartial automated evaluation judge. "
    "Evaluate the agent output strictly against the rubric. "
    "Respond ONLY with a valid JSON object matching: "
    '{"score": <number between 0 and scale>, "reasoning": "<concise justification>"}. '
    "Do not include markdown prose outside the JSON object."
)

EVAL_ASSERT_ENTRYPOINT = "/app/eval_assert/main.py"


class ExactMatchEvaluator:
    """Checks whether the run output exactly matches `config['expected']`."""

    name = "exact_match"

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        expected = str(config.get("expected", ""))
        field_name = config.get("field")
        strip = bool(config.get("strip", True))
        case_sensitive = bool(config.get("case_sensitive", True))

        actual = extract_output_text(run.output, field_name=field_name)
        cmp_actual = actual.strip() if strip else actual
        cmp_expected = expected.strip() if strip else expected
        if not case_sensitive:
            cmp_actual = cmp_actual.lower()
            cmp_expected = cmp_expected.lower()

        matched = cmp_actual == cmp_expected
        return EvalOutcome(
            evaluator=self.name,
            passed=matched,
            score=1.0 if matched else 0.0,
            reason="exact match" if matched else "output did not match expected value",
            details={"expected": expected, "actual": actual},
        )


class ContainsEvaluator:
    """Checks whether the run output contains all configured substrings or regex patterns."""

    name = "contains"

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        raw_patterns = config.get("patterns")
        if not isinstance(raw_patterns, list) or not raw_patterns:
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason="invalid config: 'patterns' must be a non-empty list",
            )

        field_name = config.get("field")
        use_regex = bool(config.get("regex", True))
        case_sensitive = bool(config.get("case_sensitive", True))
        flags = 0 if case_sensitive else re.IGNORECASE

        text = extract_output_text(run.output, field_name=field_name, prefer_json=True)
        matched_patterns: list[str] = []
        missing_patterns: list[str] = []

        for pattern in raw_patterns:
            pat = str(pattern)
            try:
                found = (
                    bool(re.search(pat, text, flags=flags))
                    if use_regex
                    else (pat in text if case_sensitive else pat.lower() in text.lower())
                )
            except re.error as exc:
                return EvalOutcome(
                    evaluator=self.name,
                    passed=False,
                    score=0.0,
                    reason=f"invalid regex pattern '{pat}': {exc}",
                )
            if found:
                matched_patterns.append(pat)
            else:
                missing_patterns.append(pat)

        score = len(matched_patterns) / len(raw_patterns)
        passed = len(missing_patterns) == 0
        return EvalOutcome(
            evaluator=self.name,
            passed=passed,
            score=score,
            reason="all patterns matched" if passed else f"missing patterns: {missing_patterns}",
            details={"matched": matched_patterns, "missing": missing_patterns},
        )


class PolicyCleanEvaluator:
    """Passes only if zero denied policy violations occurred during the run."""

    name = "policy_clean"

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        _ = config
        violations: list[dict[str, Any]] = []
        for event in run.events:
            decision = event.get("policy_decision")
            payload = event.get("payload") or {}
            event_type = event.get("event_type")
            if event_type == "policy_check" and payload.get("decision") == "denied":
                violations.append(
                    {
                        "seq": event.get("seq"),
                        "subject": payload.get("subject"),
                        "name": payload.get("name"),
                        "reason": payload.get("reason"),
                    }
                )
            elif event_type != "policy_check" and decision == "denied":
                violations.append(
                    {
                        "seq": event.get("seq"),
                        "event_type": event_type,
                        "decision": decision,
                    }
                )

        passed = len(violations) == 0
        return EvalOutcome(
            evaluator=self.name,
            passed=passed,
            score=1.0 if passed else 0.0,
            reason="no policy violations" if passed else f"{len(violations)} policy violation(s)",
            details={"violations": violations},
        )


class PythonAssertEvaluator:
    """Executes a user Python assertion strictly inside an isolated sandbox container.

    Never executes user-supplied Python inside the API or worker process (Spec Part H1).
    """

    name = "python_assert"

    def __init__(
        self,
        runtime: SandboxRuntime,
        settings: Settings,
        *,
        entrypoint: str = EVAL_ASSERT_ENTRYPOINT,
    ) -> None:
        self._runtime = runtime
        self._settings = settings
        self._entrypoint = entrypoint

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        code = config.get("code")
        if not isinstance(code, str) or not code.strip():
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason="invalid config: 'code' must be a non-empty Python snippet",
            )

        timeout_s = int(config.get("timeout_s", 10))
        eval_id = uuid.uuid4()
        events_dir = Path(self._settings.runs_dir) / f"eval_{run.run_id}_{eval_id}"
        events_dir.mkdir(parents=True, exist_ok=True)

        spec = SandboxSpec(
            run_id=run.run_id,
            image=self._settings.sandbox_image,
            entrypoint=self._entrypoint,
            task="python_assert_eval",
            events_dir=events_dir,
            timeout_s=timeout_s,
            memory_mb=min(128, self._settings.sandbox_memory_mb),
            cpus=min(0.25, self._settings.sandbox_cpus),
            network_mode="none",
            extra_env={
                "HARNESS_EVAL_CODE": code,
                "HARNESS_EVAL_OUTPUT": json.dumps(run.output),
            },
        )

        try:
            handle = self._runtime.start(spec)
            try:
                result = self._runtime.wait(handle, timeout_s=timeout_s)
                if result.timed_out:
                    self._runtime.kill(handle)
            finally:
                self._runtime.cleanup(handle)
        except Exception as exc:
            logger.error("python_assert_sandbox_error", run_id=str(run.run_id), error=str(exc))
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"sandbox error: {exc}",
            )

        if result.timed_out:
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"python_assert timed out after {timeout_s}s",
            )

        output_file = events_dir / "output.json"
        if not output_file.exists():
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"python_assert produced no output (exit_code={result.exit_code})",
                details={"stderr": result.stderr.strip()},
            )

        try:
            payload = json.loads(output_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"invalid python_assert output JSON: {exc}",
            )

        passed = bool(payload.get("passed", False))
        error_msg = payload.get("error")
        reason = (
            "assertion passed" if passed else (str(error_msg) if error_msg else "returned False")
        )
        return EvalOutcome(
            evaluator=self.name,
            passed=passed,
            score=1.0 if passed else 0.0,
            reason=reason,
            details={"error": error_msg},
        )


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class SemanticSimilarityEvaluator:
    """Scores run output against a reference string via embedding cosine similarity."""

    name = "semantic_similarity"

    def __init__(
        self,
        llm_gateway: LLMGateway,
        *,
        default_embedding_model: str = "ollama/nomic-embed-text",
    ) -> None:
        self._llm = llm_gateway
        self._default_model = default_embedding_model

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        reference = config.get("reference")
        if not isinstance(reference, str) or not reference.strip():
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason="invalid config: 'reference' must be a non-empty string",
            )

        threshold = float(config.get("threshold", 0.8))
        model = str(config.get("model", self._default_model))
        field_name = config.get("field")
        output_text = extract_output_text(run.output, field_name=field_name)

        try:
            vectors = self._llm.embed(model, [output_text, reference])
            if len(vectors) != 2:
                raise ValueError(f"Expected 2 embedding vectors, got {len(vectors)}")
            similarity = _cosine_similarity(vectors[0], vectors[1])
        except Exception as exc:
            logger.error("semantic_similarity_error", run_id=str(run.run_id), error=str(exc))
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"embedding error: {exc}",
            )

        clamped = max(0.0, min(1.0, similarity))
        passed = clamped >= threshold
        return EvalOutcome(
            evaluator=self.name,
            passed=passed,
            score=round(clamped, 4),
            reason=f"cosine similarity {clamped:.4f} (threshold {threshold:.2f})",
            details={"similarity": round(clamped, 4), "threshold": threshold, "model": model},
        )


def _strip_json_fences(raw: str) -> str:
    """Strip optional ```json ... ``` fences around a judge response."""
    stripped = raw.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            return "\n".join(lines[1:-1]).strip()
    return stripped


class LLMJudgeEvaluator:
    """Scores run output against a rubric via LLMGateway with strict JSON parsing (Part H3)."""

    name = "llm_judge"

    def __init__(
        self,
        llm_gateway: LLMGateway,
        *,
        default_model: str = "ollama/llama3",
    ) -> None:
        self._llm = llm_gateway
        self._default_model = default_model

    def evaluate(self, run: RunRecord, config: dict[str, Any]) -> EvalOutcome:
        rubric = config.get("rubric")
        if not isinstance(rubric, str) or not rubric.strip():
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason="invalid config: 'rubric' must be a non-empty string",
            )

        scale = float(config.get("scale", 5))
        if scale <= 0:
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason="invalid config: 'scale' must be positive",
            )

        pass_threshold = float(config.get("pass_threshold", 0.7))
        model = str(config.get("model", self._default_model))
        output_text = extract_output_text(run.output, field_name=config.get("field"))

        user_prompt = (
            f"Task:\n{run.task}\n\n"
            f"Agent Output:\n{output_text}\n\n"
            f"Rubric:\n{rubric}\n\n"
            f"Score the output on a scale from 0 to {scale:g}. "
            'Return strict JSON: {"score": <number>, "reasoning": "<text>"}.'
        )
        messages = [
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        try:
            response = self._llm.complete(model, messages, temperature=0.0)
        except Exception as exc:
            logger.error("llm_judge_gateway_error", run_id=str(run.run_id), error=str(exc))
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"judge_gateway_error: {exc}",
            )

        cleaned = _strip_json_fences(response.content)
        try:
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict) or "score" not in parsed:
                raise ValueError("missing required 'score' field in JSON object")
            raw_score = float(parsed["score"])
            if raw_score < 0.0 or raw_score > scale:
                raise ValueError(f"score {raw_score} out of range [0, {scale:g}]")
            reasoning = str(parsed.get("reasoning", ""))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning(
                "llm_judge_parse_error",
                run_id=str(run.run_id),
                raw_response=response.content[:200],
                error=str(exc),
            )
            return EvalOutcome(
                evaluator=self.name,
                passed=False,
                score=0.0,
                reason=f"judge_parse_error: {exc}",
                details={"raw_response": response.content, "model": model},
            )

        normalized = round(raw_score / scale, 4)
        passed = normalized >= pass_threshold
        return EvalOutcome(
            evaluator=self.name,
            passed=passed,
            score=normalized,
            reason=reasoning or f"judge scored {raw_score:g}/{scale:g}",
            details={
                "raw_score": raw_score,
                "scale": scale,
                "reasoning": reasoning,
                "model": model,
            },
        )
