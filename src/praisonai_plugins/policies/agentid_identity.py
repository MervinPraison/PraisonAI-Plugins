"""AgentID identity policy for PraisonAI Agents.

Verifies an agent's registered identity against the AgentID registry
(https://getagentid.dev) before the agent runs and, optionally, before it
calls protected tools. Verification below the configured trust floor, an
unverified identity, or (by default) an unreachable registry all deny the
action through the standard ``PluginDecision`` path; nothing here changes
core behaviour.

Identity is per agent, not per process, so the mapping from a PraisonAI agent
``name`` to its ``agent_id`` is configuration:

    AGENTID_AGENT_ID          one id applied to every agent (single-agent setups)
    AGENTID_AGENT_MAP         ``"Researcher=agent_ab12...,Writer=agent_cd34..."``
    AGENTID_MIN_TRUST_LEVEL   integer 1-4; default 1 (any verified agent)
    AGENTID_PROTECTED_TOOLS   comma list of tool names that require a verified
                              identity; ``*`` for every tool; default: none
    AGENTID_UNMAPPED          ``allow`` (default) or ``deny`` for agents without
                              a configured id
    AGENTID_ON_ERROR          ``deny`` (default) or ``allow`` when the registry
                              cannot be reached or answers with an error
    AGENTID_API_KEY           optional bearer key (raises the verify quota);
                              never logged
    AGENTID_BASE_URL          default ``https://getagentid.dev``
    AGENTID_CACHE_TTL         seconds a verdict is reused; default 300
    AGENTID_TIMEOUT           seconds to wait for the registry; default 30

Transport is injectable (``AgentIDIdentityPlugin(transport=...)``) so the
decision logic is testable without network access. The default transport is
the standard library; no new dependency is added.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

from praisonaiagents.plugins.plugin import (
    Plugin,
    PluginDecision,
    PluginHook,
    PluginInfo,
    PluginType,
)

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://getagentid.dev"
VERIFY_PATH = "/api/v1/agents/verify"
DEFAULT_CACHE_TTL = 300
DEFAULT_TIMEOUT = 30

Transport = Callable[[str, Dict[str, Any], Dict[str, str], float], Tuple[int, Dict[str, Any]]]


class AgentIDTransportError(Exception):
    """The registry could not be reached or did not answer with JSON."""


def _http_transport(
    url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout: float
) -> Tuple[int, Dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    for key, value in headers.items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - https URL built from config
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, OSError):
            data = {}
        return exc.code, data
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AgentIDTransportError(str(exc)) from exc


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _parse_agent_map(raw: str) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, agent_id = item.split("=", 1)
        if name.strip() and agent_id.strip():
            mapping[name.strip()] = agent_id.strip()
    return mapping


def _receipt_ref(receipt: Any) -> Optional[str]:
    """A printable reference to the registry's signed receipt, for audit logs."""
    if not isinstance(receipt, dict):
        return None
    ref = receipt.get("hash")
    if isinstance(ref, dict):
        ref = ref.get("verification_url") or ref.get("receipt_id") or ref.get("data_hash")
    if ref is None:
        ref = receipt.get("verification_url") or receipt.get("receipt_id") or receipt.get("compound_digest")
    return str(ref) if ref is not None else None


def _parse_level(raw: str, default: int = 1) -> int:
    try:
        level = int(raw)
    except ValueError:
        return default
    return min(4, max(1, level))


class AgentIDIdentityPlugin(Plugin):
    """Deny agent runs and protected tool calls that lack a verified AgentID."""

    def __init__(self, transport: Optional[Transport] = None) -> None:
        self._transport: Transport = transport or _http_transport
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._local = threading.local()
        self._load_config()

    # ------------------------------------------------------------------ config
    def _load_config(self) -> None:
        self.base_url = (_env("AGENTID_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = _env("AGENTID_API_KEY")
        self.default_agent_id = _env("AGENTID_AGENT_ID")
        self.agent_map = _parse_agent_map(_env("AGENTID_AGENT_MAP"))
        self.min_trust_level = _parse_level(_env("AGENTID_MIN_TRUST_LEVEL", "1"))
        protected = _env("AGENTID_PROTECTED_TOOLS")
        self.protect_all_tools = protected == "*"
        self.protected_tools = (
            set() if self.protect_all_tools else {t.strip() for t in protected.split(",") if t.strip()}
        )
        self.deny_unmapped = _env("AGENTID_UNMAPPED", "allow").lower() == "deny"
        self.allow_on_error = _env("AGENTID_ON_ERROR", "deny").lower() == "allow"
        try:
            self.cache_ttl = max(0, int(_env("AGENTID_CACHE_TTL", str(DEFAULT_CACHE_TTL))))
        except ValueError:
            self.cache_ttl = DEFAULT_CACHE_TTL
        try:
            self.timeout = max(1.0, float(_env("AGENTID_TIMEOUT", str(DEFAULT_TIMEOUT))))
        except ValueError:
            self.timeout = float(DEFAULT_TIMEOUT)

    @property
    def info(self) -> PluginInfo:
        return PluginInfo(
            name="agentid_identity",
            version="1.0.0",
            description=(
                "Verifies each agent's AgentID (getagentid.dev) and denies runs or "
                "protected tool calls below the configured trust level."
            ),
            author="AgentID",
            hooks=[PluginHook.BEFORE_AGENT, PluginHook.BEFORE_TOOL],
            plugin_type=PluginType.POLICY,
        )

    # ------------------------------------------------------------------- hooks
    def before_agent(self, prompt: str, context: Dict[str, Any]):
        agent_name = (context or {}).get("agent_name")
        agent_id = self.resolve_agent_id(agent_name)
        if agent_id is None:
            self._local.current = None
            if self.deny_unmapped:
                return PluginDecision.deny(
                    f"AgentID: no agent_id configured for agent {agent_name!r} "
                    "(set AGENTID_AGENT_ID or AGENTID_AGENT_MAP)"
                )
            return None
        verdict = self.verify(agent_id)
        self._local.current = (agent_id, verdict)
        if not verdict["allowed"]:
            return PluginDecision.deny(verdict["reason"])
        return None

    def before_tool(self, tool_name: str, args: Dict[str, Any]):
        if not (self.protect_all_tools or tool_name in self.protected_tools):
            return None
        current = getattr(self._local, "current", None)
        if current is None:
            return PluginDecision.deny(
                f"AgentID: tool {tool_name!r} requires a verified AgentID and the "
                "calling agent has none configured"
            )
        agent_id, _ = current
        verdict = self.verify(agent_id)
        self._local.current = (agent_id, verdict)
        if not verdict["allowed"]:
            return PluginDecision.deny(verdict["reason"])
        return None

    # -------------------------------------------------------------- resolution
    def resolve_agent_id(self, agent_name: Optional[str]) -> Optional[str]:
        if agent_name and agent_name in self.agent_map:
            return self.agent_map[agent_name]
        return self.default_agent_id or None

    def verify(self, agent_id: str) -> Dict[str, Any]:
        """Return ``{"allowed", "reason", "trust_level", "verified", "receipt"}``.

        Verdicts are cached for ``AGENTID_CACHE_TTL`` seconds per agent_id.
        """
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(agent_id)
            if cached and cached[0] > now:
                return cached[1]

        verdict = self._verify_uncached(agent_id)

        with self._lock:
            if self.cache_ttl > 0 and not verdict.get("transient"):
                self._cache[agent_id] = (now + self.cache_ttl, verdict)
        return verdict

    def _verify_uncached(self, agent_id: str) -> Dict[str, Any]:
        headers: Dict[str, str] = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = f"{self.base_url}{VERIFY_PATH}"
        try:
            status, data = self._transport(url, {"agent_id": agent_id}, headers, self.timeout)
        except AgentIDTransportError as exc:
            return self._error_verdict(agent_id, f"registry unreachable ({exc})")

        if status != 200 or not isinstance(data, dict):
            detail = data.get("error") if isinstance(data, dict) else None
            return self._error_verdict(agent_id, f"registry answered HTTP {status}" + (f": {detail}" if detail else ""))

        verified = bool(data.get("verified"))
        trust_level = data.get("trust_level")
        receipt_hash = _receipt_ref(data.get("receipt"))

        if not verified:
            reason = f"AgentID: {agent_id} is not verified"
            logger.warning("%s (receipt %s)", reason, receipt_hash)
            return self._verdict(False, reason, trust_level, verified, receipt_hash)

        if not isinstance(trust_level, int) or trust_level < self.min_trust_level:
            reason = (
                f"AgentID: {agent_id} is L{trust_level}, below the required L{self.min_trust_level}"
            )
            logger.warning("%s (receipt %s)", reason, receipt_hash)
            return self._verdict(False, reason, trust_level, verified, receipt_hash)

        logger.info("AgentID: %s verified at L%s (receipt %s)", agent_id, trust_level, receipt_hash)
        return self._verdict(True, "verified", trust_level, verified, receipt_hash)

    def _error_verdict(self, agent_id: str, detail: str) -> Dict[str, Any]:
        if self.allow_on_error:
            logger.warning("AgentID: %s for %s; AGENTID_ON_ERROR=allow, continuing", detail, agent_id)
            return self._verdict(True, f"unverified ({detail}); allowed by AGENTID_ON_ERROR", None, None, None, transient=True)
        logger.error("AgentID: %s for %s; denying (AGENTID_ON_ERROR=deny)", detail, agent_id)
        return self._verdict(False, f"AgentID: could not verify {agent_id}: {detail}", None, None, None, transient=True)

    @staticmethod
    def _verdict(
        allowed: bool,
        reason: str,
        trust_level: Any,
        verified: Any,
        receipt_hash: Any,
        transient: bool = False,
    ) -> Dict[str, Any]:
        return {
            "allowed": allowed,
            "reason": reason,
            "trust_level": trust_level,
            "verified": verified,
            "receipt": receipt_hash,
            "transient": transient,
        }
