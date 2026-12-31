"""Swappable LLMGateway protocol and LiteLLM-backed implementation (Spec Part B4 & C)."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Protocol

import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class LLMResponse:
    """Normalized completion returned by an LLMGateway."""

    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0


class LLMGateway(Protocol):
    """Minimal swappable LLM interface for real agents and evaluators."""

    def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        **kw: Any,
    ) -> LLMResponse:
        """Generate a chat completion for the given model and messages."""
        ...

    def embed(
        self,
        model: str,
        texts: list[str],
        **kw: Any,
    ) -> list[list[float]]:
        """Return embedding vectors for each input text."""
        ...


class LiteLLMGateway:
    """LLMGateway implementation delegating to LiteLLM."""

    def __init__(self, *, ollama_base_url: str | None = None) -> None:
        self._ollama_base_url = ollama_base_url

    def _inject_provider_kwargs(self, model: str, kw: dict[str, Any]) -> dict[str, Any]:
        merged = dict(kw)
        if model.startswith("ollama/") and self._ollama_base_url and "api_base" not in merged:
            merged["api_base"] = self._ollama_base_url
        return merged

    def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        **kw: Any,
    ) -> LLMResponse:
        """Invoke `litellm.completion` and return a normalized LLMResponse."""
        import litellm

        started = time.perf_counter()
        call_kwargs = self._inject_provider_kwargs(model, kw)
        response = litellm.completion(model=model, messages=messages, **call_kwargs)
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))

        choice = response.choices[0]
        content = str(choice.message.content or "")
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

        try:
            cost_usd = float(litellm.completion_cost(completion_response=response))
        except Exception:
            cost_usd = 0.0

        logger.info(
            "llm_completion",
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
        )
        return LLMResponse(
            content=content,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
        )

    def embed(
        self,
        model: str,
        texts: list[str],
        **kw: Any,
    ) -> list[list[float]]:
        """Invoke `litellm.embedding` and return one float vector per text."""
        import litellm

        call_kwargs = self._inject_provider_kwargs(model, kw)
        response = litellm.embedding(model=model, input=texts, **call_kwargs)
        vectors: list[list[float]] = []
        for item in response.data:
            raw_vec = item["embedding"] if isinstance(item, dict) else item.embedding
            vectors.append([float(x) for x in raw_vec])
        return vectors
