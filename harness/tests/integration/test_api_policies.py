"""Integration tests for versioned `/policies` endpoints and agent attachment."""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

YAML_POLICY_V2 = """
name: basic-policy
tools:
  allow: [http_get, read_file]
  deny: [execute_shell]
  require_approval: [send_email]
models:
  allow: [ollama/llama3]
limits:
  max_cost_per_run_usd: 1.00
  max_tool_calls: 25
  max_runtime_s: 90
"""


def test_create_versioned_policies_and_immutability(client: TestClient) -> None:
    """POST /policies auto-increments version for the same name and keeps v1 immutable."""
    v1_resp = client.post(
        "/policies",
        json={
            "name": "basic-policy",
            "tools": {"allow": ["http_get"], "deny": ["execute_shell"]},
            "models": {"allow": ["ollama/llama3"]},
            "limits": {"max_cost_per_run_usd": 0.50, "max_tool_calls": 10, "max_runtime_s": 60},
        },
    )
    assert v1_resp.status_code == 201
    v1 = v1_resp.json()
    assert v1["name"] == "basic-policy"
    assert v1["version"] == 1
    assert v1["config"]["tools"]["allow"] == ["http_get"]

    v2_resp = client.post(
        "/policies",
        content=YAML_POLICY_V2,
        headers={"Content-Type": "application/x-yaml"},
    )
    assert v2_resp.status_code == 201
    v2 = v2_resp.json()
    assert v2["name"] == "basic-policy"
    assert v2["version"] == 2
    assert v2["config"]["tools"]["allow"] == ["http_get", "read_file"]
    assert v2["config"]["tools"]["require_approval"] == ["send_email"]

    # Version 1 remains unchanged
    get_v1 = client.get(f"/policies/{v1['id']}")
    assert get_v1.status_code == 200
    assert get_v1.json()["version"] == 1
    assert get_v1.json()["config"]["tools"]["allow"] == ["http_get"]

    # List returns newest version first
    list_resp = client.get("/policies", params={"name": "basic-policy"})
    assert list_resp.status_code == 200
    listed = list_resp.json()
    assert [item["version"] for item in listed] == [2, 1]


def test_policy_validation_and_not_found_errors(client: TestClient) -> None:
    """Invalid policies return 422 with clear error messages; unknown IDs return 404."""
    bad_field = client.post(
        "/policies",
        json={"name": "bad-policy", "tools": {"allowed": ["http_get"]}},
    )
    assert bad_field.status_code == 422
    assert "allowed" in bad_field.json()["detail"]

    bad_limit = client.post(
        "/policies",
        json={"name": "bad-limit", "limits": {"max_cost_per_run_usd": -5}},
    )
    assert bad_limit.status_code == 422
    assert "max_cost_per_run_usd" in bad_limit.json()["detail"]

    bad_yaml = client.post(
        "/policies",
        content="name: [broken",
        headers={"Content-Type": "application/x-yaml"},
    )
    assert bad_yaml.status_code == 422

    missing = client.get(f"/policies/{uuid.uuid4()}")
    assert missing.status_code == 404


def test_attach_policy_to_agent(client: TestClient) -> None:
    """Policies can be attached at agent registration and updated to newer versions."""
    p1 = client.post(
        "/policies",
        json={"name": "agent-policy", "tools": {"allow": ["http_get"]}},
    ).json()
    p2 = client.post(
        "/policies",
        json={"name": "agent-policy", "tools": {"allow": ["http_get", "read_file"]}},
    ).json()

    agent_resp = client.post(
        "/agents",
        json={
            "name": "governed-agent",
            "entrypoint": "/app/mock_agent/main.py",
            "policy_id": p1["id"],
        },
    )
    assert agent_resp.status_code == 201
    agent = agent_resp.json()
    assert agent["policy_id"] == p1["id"]

    upgrade_resp = client.put(
        f"/agents/{agent['id']}/policy",
        json={"policy_id": p2["id"]},
    )
    assert upgrade_resp.status_code == 200
    assert upgrade_resp.json()["policy_id"] == p2["id"]

    missing_agent = client.put(
        f"/agents/{uuid.uuid4()}/policy",
        json={"policy_id": p2["id"]},
    )
    assert missing_agent.status_code == 404

    missing_policy = client.put(
        f"/agents/{agent['id']}/policy",
        json={"policy_id": str(uuid.uuid4())},
    )
    assert missing_policy.status_code == 404
