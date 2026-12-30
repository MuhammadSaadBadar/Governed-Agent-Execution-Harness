"""Unit tests for policy schema loading and pure `evaluate()` rules (Spec Part E)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.policy.evaluator import (
    ActionSubject,
    DecisionOutcome,
    PolicyAction,
    RunUsage,
    evaluate,
)
from app.policy.loader import (
    PolicyLoadError,
    load_policy_from_dict,
    load_policy_from_file,
    load_policy_from_text,
)
from app.policy.models import ModelRules, PolicyConfig, PolicyLimits, ToolRules

SPEC_EXAMPLE_YAML = """
name: basic-policy
version: 1
tools:
  allow: [http_get, read_file]
  deny: [execute_shell, write_file]
  require_approval: [send_email]
models:
  allow: [ollama/llama3, gemini/gemini-1.5-flash]
data_scopes: [public_docs]
network:
  allow_hosts: [api.example.com]
limits:
  max_cost_per_run_usd: 0.50
  max_tool_calls: 50
  max_runtime_s: 120
"""


def test_load_policy_from_yaml_matches_spec_part_e1() -> None:
    """YAML policy matching Spec Part E1 parses into typed fields cleanly."""
    doc = load_policy_from_text(SPEC_EXAMPLE_YAML)
    assert doc.name == "basic-policy"
    assert doc.version == 1
    assert doc.tools.allow == ["http_get", "read_file"]
    assert doc.tools.deny == ["execute_shell", "write_file"]
    assert doc.tools.require_approval == ["send_email"]
    assert doc.models.allow == ["ollama/llama3", "gemini/gemini-1.5-flash"]
    assert doc.data_scopes == ["public_docs"]
    assert doc.network.allow_hosts == ["api.example.com"]
    assert doc.limits.max_cost_per_run_usd == 0.50
    assert doc.limits.max_tool_calls == 50
    assert doc.limits.max_runtime_s == 120


def test_load_policy_from_json_and_file(tmp_path: Path) -> None:
    """JSON string and file-based policy loading both succeed."""
    payload = {
        "name": "json-policy",
        "tools": {"allow": ["http_get"]},
        "models": {"allow": ["ollama/llama3"]},
    }
    doc_from_text = load_policy_from_text(json.dumps(payload))
    assert doc_from_text.name == "json-policy"

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text(SPEC_EXAMPLE_YAML, encoding="utf-8")
    doc_from_file = load_policy_from_file(policy_file)
    assert doc_from_file.name == "basic-policy"

    with pytest.raises(PolicyLoadError, match="not found"):
        load_policy_from_file(tmp_path / "does_not_exist.yaml")


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "   \n  ",
        "name: [unclosed",
        "- not-a-mapping",
        json.dumps({"tools": {"allow": ["http_get"]}}),  # missing name
        json.dumps({"name": "   "}),  # blank name
        json.dumps({"name": "bad", "unknown_field": True}),  # extra field forbidden
        json.dumps({"name": "bad", "tools": {"allowed": ["http_get"]}}),  # typo in tools
        json.dumps({"name": "bad", "tools": {"allow": [""]}}),  # blank tool name
        json.dumps({"name": "bad", "limits": {"max_cost_per_run_usd": -0.1}}),
        json.dumps({"name": "bad", "limits": {"max_tool_calls": -1}}),
        json.dumps({"name": "bad", "limits": {"max_runtime_s": 0}}),
    ],
)
def test_load_policy_rejects_invalid_documents(bad_text: str) -> None:
    """Malformed YAML/JSON or schema violations raise PolicyLoadError."""
    with pytest.raises(PolicyLoadError):
        load_policy_from_text(bad_text)


def test_load_policy_from_dict_rejects_non_dict() -> None:
    """Non-mapping objects fail loudly."""
    with pytest.raises(PolicyLoadError):
        load_policy_from_dict(["not", "a", "dict"])


def test_evaluate_tool_branches_and_precedence() -> None:
    """Tool rules follow exact order: deny > require_approval > allow > default deny."""
    policy = PolicyConfig(
        tools=ToolRules(
            allow=["http_get", "dual_deny_allow", "dual_approval_allow"],
            deny=["execute_shell", "dual_deny_allow", "dual_deny_approval"],
            require_approval=["send_email", "dual_deny_approval", "dual_approval_allow"],
        ),
    )

    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "execute_shell")).decision
        == DecisionOutcome.DENIED
    )
    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "dual_deny_allow")).decision
        == DecisionOutcome.DENIED
    )
    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "dual_deny_approval")).decision
        == DecisionOutcome.DENIED
    )
    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "send_email")).decision
        == DecisionOutcome.REQUIRES_APPROVAL
    )
    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "dual_approval_allow")).decision
        == DecisionOutcome.REQUIRES_APPROVAL
    )
    assert (
        evaluate(policy, PolicyAction(ActionSubject.TOOL, "http_get")).decision
        == DecisionOutcome.ALLOWED
    )

    default_denied = evaluate(policy, PolicyAction(ActionSubject.TOOL, "unlisted_tool"))
    assert default_denied.decision == DecisionOutcome.DENIED
    assert "default deny" in default_denied.reason


def test_evaluate_model_allowlist_and_default_deny() -> None:
    """Model calls are allowed only when listed in models.allow."""
    policy = PolicyConfig(models=ModelRules(allow=["ollama/llama3", "gemini/gemini-1.5-flash"]))

    allowed = evaluate(policy, PolicyAction(ActionSubject.MODEL, "ollama/llama3"))
    assert allowed.decision == DecisionOutcome.ALLOWED

    denied = evaluate(policy, PolicyAction(ActionSubject.MODEL, "openai/gpt-4o"))
    assert denied.decision == DecisionOutcome.DENIED
    assert "default deny" in denied.reason


def test_evaluate_limits_enforcement() -> None:
    """Exceeding cost, tool-call count, or runtime aborts with reason `limit_exceeded`."""
    policy = PolicyConfig(
        tools=ToolRules(allow=["http_get"]),
        models=ModelRules(allow=["ollama/llama3"]),
        limits=PolicyLimits(
            max_cost_per_run_usd=0.50,
            max_tool_calls=3,
            max_runtime_s=60,
        ),
    )

    # Exact safe boundary stays allowed
    ok = evaluate(
        policy,
        PolicyAction(
            ActionSubject.TOOL,
            "http_get",
            usage=RunUsage(cost_usd=0.50, tool_calls=2, runtime_s=60.0),
        ),
    )
    assert ok.decision == DecisionOutcome.ALLOWED

    # Cost exceeded denies even an allowed model
    over_cost = evaluate(
        policy,
        PolicyAction(
            ActionSubject.MODEL,
            "ollama/llama3",
            usage=RunUsage(cost_usd=0.51, tool_calls=0, runtime_s=1.0),
        ),
    )
    assert over_cost.decision == DecisionOutcome.DENIED
    assert over_cost.reason == "limit_exceeded"

    # Tool-call limit hit on next tool call
    over_tools = evaluate(
        policy,
        PolicyAction(
            ActionSubject.TOOL,
            "http_get",
            usage=RunUsage(cost_usd=0.0, tool_calls=3, runtime_s=1.0),
        ),
    )
    assert over_tools.decision == DecisionOutcome.DENIED
    assert over_tools.reason == "limit_exceeded"

    # Runtime exceeded denies next action
    over_runtime = evaluate(
        policy,
        PolicyAction(
            ActionSubject.TOOL,
            "http_get",
            usage=RunUsage(cost_usd=0.0, tool_calls=0, runtime_s=60.5),
        ),
    )
    assert over_runtime.decision == DecisionOutcome.DENIED
    assert over_runtime.reason == "limit_exceeded"

    # Direct cost subject check
    cost_ok = evaluate(
        policy,
        PolicyAction(ActionSubject.COST, "run_cost", usage=RunUsage(cost_usd=0.25)),
    )
    assert cost_ok.decision == DecisionOutcome.ALLOWED

    cost_over = evaluate(
        policy,
        PolicyAction(ActionSubject.COST, "run_cost", usage=RunUsage(cost_usd=0.75)),
    )
    assert cost_over.decision == DecisionOutcome.DENIED
    assert cost_over.reason == "limit_exceeded"
