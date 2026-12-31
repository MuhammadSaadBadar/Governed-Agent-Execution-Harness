"""Evaluator registry and factory wiring built-in evaluators."""

from __future__ import annotations

from app.config import Settings
from app.eval.evaluators import (
    ContainsEvaluator,
    ExactMatchEvaluator,
    LLMJudgeEvaluator,
    PolicyCleanEvaluator,
    PythonAssertEvaluator,
    SemanticSimilarityEvaluator,
)
from app.eval.interface import Evaluator
from app.llm.gateway import LiteLLMGateway, LLMGateway
from app.sandbox.docker_runtime import DockerRuntime
from app.sandbox.interface import SandboxRuntime


class UnknownEvaluatorError(KeyError):
    """Raised when an eval suite references an unregistered evaluator name."""


class EvaluatorRegistry:
    """Registry mapping evaluator names to Evaluator implementations."""

    def __init__(self) -> None:
        self._evaluators: dict[str, Evaluator] = {}

    def register(self, evaluator: Evaluator) -> None:
        """Register an evaluator instance under its `.name`."""
        self._evaluators[evaluator.name] = evaluator

    def get(self, name: str) -> Evaluator:
        """Retrieve a registered evaluator or raise UnknownEvaluatorError."""
        if name not in self._evaluators:
            raise UnknownEvaluatorError(
                f"Unknown evaluator '{name}'. Available: {sorted(self._evaluators)}"
            )
        return self._evaluators[name]

    def has(self, name: str) -> bool:
        """Return True if an evaluator name is registered."""
        return name in self._evaluators

    def names(self) -> list[str]:
        """Return sorted list of registered evaluator names."""
        return sorted(self._evaluators)


def build_default_registry(
    *,
    settings: Settings | None = None,
    llm_gateway: LLMGateway | None = None,
    sandbox_runtime: SandboxRuntime | None = None,
) -> EvaluatorRegistry:
    """Build a registry pre-populated with all 6 Spec Part H1 evaluators."""
    resolved_settings = settings or Settings()
    resolved_llm: LLMGateway = llm_gateway or LiteLLMGateway(
        ollama_base_url=resolved_settings.ollama_base_url
    )
    resolved_sandbox: SandboxRuntime = sandbox_runtime or DockerRuntime()

    registry = EvaluatorRegistry()
    registry.register(ExactMatchEvaluator())
    registry.register(ContainsEvaluator())
    registry.register(PolicyCleanEvaluator())
    registry.register(PythonAssertEvaluator(resolved_sandbox, resolved_settings))
    registry.register(SemanticSimilarityEvaluator(resolved_llm))
    registry.register(
        LLMJudgeEvaluator(resolved_llm, default_model=resolved_settings.default_model)
    )
    return registry
