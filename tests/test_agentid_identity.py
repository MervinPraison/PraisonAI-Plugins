"""Tests for the AgentIDIdentityPlugin.

Every test injects a fake transport; a socket guard asserts that no test
reaches the network. Covers agent-name → agent_id resolution, the trust
floor, unverified identities, registry errors in both fail modes, the verdict
cache, protected-tool gating, and entry-point registration.
"""

import socket
from importlib.metadata import entry_points
from unittest.mock import patch

import pytest
from praisonaiagents.plugins.plugin import PluginDecision, PluginType

from praisonai_plugins.policies.agentid_identity import (
    VERIFY_PATH,
    AgentIDIdentityPlugin,
    AgentIDTransportError,
)

ENV_VARS = (
    "AGENTID_AGENT_ID",
    "AGENTID_AGENT_MAP",
    "AGENTID_MIN_TRUST_LEVEL",
    "AGENTID_PROTECTED_TOOLS",
    "AGENTID_UNMAPPED",
    "AGENTID_ON_ERROR",
    "AGENTID_API_KEY",
    "AGENTID_BASE_URL",
    "AGENTID_CACHE_TTL",
    "AGENTID_TIMEOUT",
)


@pytest.fixture(autouse=True)
def _no_network():
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network used")):
        yield


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)


class FakeRegistry:
    """Records calls and answers from a per-agent table."""

    def __init__(self, table=None, status=200, error=None):
        self.table = table or {}
        self.status = status
        self.error = error
        self.calls = []
        self.timeouts = []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append((url, payload, headers))
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        agent_id = payload["agent_id"]
        if agent_id not in self.table:
            return 200, {"verified": False, "agent_id": agent_id, "error": "Agent not found"}
        return self.status, self.table[agent_id]


def verified(level, receipt="abc123"):
    return {"verified": True, "trust_level": level, "trust_level_label": f"L{level}", "receipt": {"hash": receipt}}


def test_info_is_policy_with_agent_and_tool_hooks():
    info = AgentIDIdentityPlugin(transport=FakeRegistry()).info
    assert info.name == "agentid_identity"
    assert info.plugin_type == PluginType.POLICY
    assert {h.value for h in info.hooks} == {"before_agent", "before_tool"}


def test_unmapped_agent_is_allowed_by_default_and_registry_not_called():
    registry = FakeRegistry()
    plugin = AgentIDIdentityPlugin(transport=registry)
    assert plugin.before_agent("hi", {"agent_name": "Researcher"}) is None
    assert registry.calls == []


def test_unmapped_agent_denied_when_configured(monkeypatch):
    monkeypatch.setenv("AGENTID_UNMAPPED", "deny")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry())
    decision = plugin.before_agent("hi", {"agent_name": "Researcher"})
    assert isinstance(decision, PluginDecision) and decision.is_denied()
    assert "Researcher" in decision.reason


def test_verified_agent_at_or_above_floor_is_allowed(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_MIN_TRUST_LEVEL", "2")
    registry = FakeRegistry({"agent_aaaa": verified(2)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    url, payload, headers = registry.calls[0]
    assert url.endswith(VERIFY_PATH) and url.startswith("https://getagentid.dev")
    assert payload == {"agent_id": "agent_aaaa"}
    assert "Authorization" not in headers


def test_agent_below_trust_floor_is_denied(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_MIN_TRUST_LEVEL", "3")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry({"agent_aaaa": verified(2)}))
    decision = plugin.before_agent("hi", {"agent_name": "Any"})
    assert isinstance(decision, PluginDecision) and decision.is_denied()
    assert "L2" in decision.reason and "L3" in decision.reason


def test_unverified_agent_is_denied(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry({"agent_aaaa": {"verified": False, "trust_level": 1}}))
    decision = plugin.before_agent("hi", {"agent_name": "Any"})
    assert decision.is_denied() and "not verified" in decision.reason


def test_unknown_agent_id_is_denied(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_missing")
    decision = AgentIDIdentityPlugin(transport=FakeRegistry()).before_agent("hi", {"agent_name": "Any"})
    assert decision.is_denied()


def test_agent_map_takes_precedence_over_default(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_default")
    monkeypatch.setenv("AGENTID_AGENT_MAP", "Researcher=agent_r, Writer = agent_w")
    registry = FakeRegistry({"agent_r": verified(4), "agent_w": verified(1), "agent_default": verified(1)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    plugin.before_agent("hi", {"agent_name": "Researcher"})
    plugin.before_agent("hi", {"agent_name": "Writer"})
    plugin.before_agent("hi", {"agent_name": "Other"})
    assert [c[1]["agent_id"] for c in registry.calls] == ["agent_r", "agent_w", "agent_default"]


def test_registry_unreachable_denies_by_default(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry(error=AgentIDTransportError("timed out")))
    decision = plugin.before_agent("hi", {"agent_name": "Any"})
    assert decision.is_denied() and "timed out" in decision.reason


def test_registry_unreachable_allows_when_configured(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_ON_ERROR", "allow")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry(error=AgentIDTransportError("timed out")))
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None


def test_non_200_is_treated_as_error_not_as_verified(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    registry = FakeRegistry({"agent_aaaa": {"error": "Rate limit exceeded"}}, status=429)
    decision = AgentIDIdentityPlugin(transport=registry).before_agent("hi", {"agent_name": "Any"})
    assert decision.is_denied() and "429" in decision.reason


def test_error_verdicts_are_not_cached(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    registry = FakeRegistry(error=AgentIDTransportError("down"))
    plugin = AgentIDIdentityPlugin(transport=registry)
    plugin.before_agent("hi", {"agent_name": "Any"})
    registry.error = None
    registry.table = {"agent_aaaa": verified(3)}
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    assert len(registry.calls) == 2


def test_verdict_is_cached_within_ttl(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_CACHE_TTL", "300")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    for _ in range(3):
        assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    assert len(registry.calls) == 1


def test_cache_ttl_zero_verifies_every_time(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_CACHE_TTL", "0")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    plugin.before_agent("hi", {"agent_name": "Any"})
    plugin.before_agent("hi", {"agent_name": "Any"})
    assert len(registry.calls) == 2


def test_api_key_is_sent_as_bearer(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_API_KEY", "test-key-not-real")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    AgentIDIdentityPlugin(transport=registry).before_agent("hi", {"agent_name": "Any"})
    assert registry.calls[0][2]["Authorization"] == "Bearer test-key-not-real"


def test_custom_base_url_is_used(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_BASE_URL", "https://registry.example.test/")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    AgentIDIdentityPlugin(transport=registry).before_agent("hi", {"agent_name": "Any"})
    assert registry.calls[0][0] == "https://registry.example.test" + VERIFY_PATH


def test_unprotected_tools_pass_without_identity():
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry())
    assert plugin.before_tool("web_search", {"q": "x"}) is None


def test_protected_tool_denied_without_verified_agent(monkeypatch):
    monkeypatch.setenv("AGENTID_PROTECTED_TOOLS", "send_payment,delete_file")
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry())
    decision = plugin.before_tool("send_payment", {"amount": 5})
    assert decision.is_denied() and "send_payment" in decision.reason
    assert plugin.before_tool("web_search", {}) is None


def test_protected_tool_allowed_after_verified_agent(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_PROTECTED_TOOLS", "*")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    assert plugin.before_tool("anything", {}) is None


def test_protected_tool_denied_when_agent_dropped_below_floor(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    monkeypatch.setenv("AGENTID_MIN_TRUST_LEVEL", "3")
    monkeypatch.setenv("AGENTID_PROTECTED_TOOLS", "spend")
    monkeypatch.setenv("AGENTID_CACHE_TTL", "0")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    plugin = AgentIDIdentityPlugin(transport=registry)
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    registry.table["agent_aaaa"] = verified(2)
    decision = plugin.before_tool("spend", {})
    assert decision.is_denied() and "L2" in decision.reason


def test_trust_floor_is_clamped_to_1_4(monkeypatch):
    monkeypatch.setenv("AGENTID_MIN_TRUST_LEVEL", "9")
    assert AgentIDIdentityPlugin(transport=FakeRegistry()).min_trust_level == 4
    monkeypatch.setenv("AGENTID_MIN_TRUST_LEVEL", "garbage")
    assert AgentIDIdentityPlugin(transport=FakeRegistry()).min_trust_level == 1


def test_timeout_default_and_override(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    registry = FakeRegistry({"agent_aaaa": verified(3)})
    AgentIDIdentityPlugin(transport=registry).before_agent("hi", {"agent_name": "Any"})
    assert registry.timeouts == [30.0]
    monkeypatch.setenv("AGENTID_TIMEOUT", "45")
    AgentIDIdentityPlugin(transport=registry).before_agent("hi", {"agent_name": "Any"})
    assert registry.timeouts[-1] == 45.0


def test_receipt_reference_prefers_proof_url(monkeypatch):
    monkeypatch.setenv("AGENTID_AGENT_ID", "agent_aaaa")
    live_shape = {
        "verified": True,
        "trust_level": 2,
        "receipt": {"hash": {"receipt_id": "r-1", "data_hash": "d" * 64, "verification_url": "https://getagentid.dev/proof/r-1"}},
    }
    plugin = AgentIDIdentityPlugin(transport=FakeRegistry({"agent_aaaa": live_shape}))
    assert plugin.before_agent("hi", {"agent_name": "Any"}) is None
    assert plugin.verify("agent_aaaa")["receipt"] == "https://getagentid.dev/proof/r-1"
    flat = FakeRegistry({"agent_aaaa": verified(2, receipt="abc123")})
    assert AgentIDIdentityPlugin(transport=flat).verify("agent_aaaa")["receipt"] == "abc123"


def test_entry_point_registered():
    (point,) = entry_points(group="praisonai.plugins", name="agentid_identity")
    assert point.load() is AgentIDIdentityPlugin
