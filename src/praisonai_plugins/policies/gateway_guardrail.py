"""Gateway Guardrail Plugin: inbound admission and outbound on-channel redaction.

``pii_guardrail`` redacts raw model text on ``AFTER_LLM``. This plugin works on
the gateway boundary instead: it denies unwanted inbound messages on
``message_received`` and redacts the final channel payload on
``message_sending``. Public and unclassified channels also get phone-number redaction.

Core does not treat plugins from this package as first-party. Conversation
hooks stay suppressed until the operator grants access with
``plugins.gateway_guardrail.allow_conversation: true``. Without that grant the
plugin does nothing.

Optional environment configuration:
  - ``PRAISONAI_GATEWAY_DENIED_SENDERS``: comma-separated sender ids to deny.
  - ``PRAISONAI_GATEWAY_BLOCKED_TERMS``: comma-separated inbound terms to deny.
  - ``PRAISONAI_GATEWAY_MAX_INBOUND``: max inbound length (0 = unlimited).
"""
from __future__ import annotations

import os
import re
from collections import OrderedDict
from ipaddress import IPv4Address
from threading import Lock
from typing import Any

from praisonaiagents._logging import get_logger
from praisonaiagents.plugins.plugin import Plugin, PluginDecision, PluginHook, PluginInfo, PluginType

logger = get_logger(__name__)

_PRIVATE_CHANNEL_TYPES = frozenset({"dm", "private", "direct", "direct_message"})
_CHANNEL_LIMIT = 4096
_BASE_PATTERNS = (
    re.compile(  # common API token prefixes
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
        r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
    ),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),  # US SSN
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),  # email
    re.compile(r"\b(?:\d[ -]?){13,16}\b"),  # card-like digit runs
)
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ().-]{7,}\d\b")


def _redact_phone(match: re.Match[str]) -> str:
    value = match.group()
    try:
        IPv4Address(value)
    except ValueError:
        return "[REDACTED]"
    return value


def _env_set(name: str) -> set[str]:
    return {s.strip().lower() for s in os.environ.get(name, "").split(",") if s.strip()}


class GatewayGuardrailPlugin(Plugin):
    """Deny unwanted inbound messages and redact the outbound channel payload."""

    def __init__(self) -> None:
        self._denied_senders = _env_set("PRAISONAI_GATEWAY_DENIED_SENDERS")
        self._blocked_terms = _env_set("PRAISONAI_GATEWAY_BLOCKED_TERMS")
        try:
            self._max_inbound = int(os.environ.get("PRAISONAI_GATEWAY_MAX_INBOUND") or 0)
        except ValueError:
            self._max_inbound = 0
        # Outbound events carry channel_id but not channel_type; learn it inbound.
        self._channel_types: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._channel_lock = Lock()

    @property
    def info(self) -> PluginInfo:
        return PluginInfo(
            name="gateway_guardrail",
            version="1.0.0",
            description="Inbound admission and outbound on-channel redaction for the gateway.",
            author="PraisonAI",
            hooks=[PluginHook.MESSAGE_RECEIVED, PluginHook.MESSAGE_SENDING],
            plugin_type=PluginType.POLICY,
        )

    def before_message(self, message: dict[str, Any]) -> PluginDecision | None:
        sender = str(message.get("sender_id") or "").lower()
        content = str(message.get("content") or "")
        channel_id, channel_type = message.get("channel_id"), message.get("channel_type")
        if channel_id and channel_type:
            key = (str(message.get("platform") or ""), str(channel_id))
            with self._channel_lock:
                self._channel_types[key] = str(channel_type).lower()
                self._channel_types.move_to_end(key)
                if len(self._channel_types) > _CHANNEL_LIMIT:
                    self._channel_types.popitem(last=False)
        reason = None
        if sender and sender in self._denied_senders:
            reason = "sender not permitted on this channel"
        elif self._max_inbound and len(content) > self._max_inbound:
            reason = "inbound message exceeds size limit"
        elif any(term in content.lower() for term in self._blocked_terms):
            reason = "inbound content is blocklisted"
        if reason is None:
            return None
        logger.warning(f"[GATEWAY] inbound denied ({reason}) platform={message.get('platform')}")
        return PluginDecision.deny(reason)

    def after_message(self, message: dict[str, Any]) -> dict[str, Any]:
        content = message.get("content")
        if not isinstance(content, str) or not content:
            return message
        channel_type = message.get("channel_type")
        if not channel_type:
            key = (str(message.get("platform") or ""), str(message.get("channel_id") or ""))
            with self._channel_lock:
                channel_type = self._channel_types.get(key, "")
        redacted = content
        for pattern in _BASE_PATTERNS:
            redacted = pattern.sub("[REDACTED]", redacted)
        if str(channel_type).lower() not in _PRIVATE_CHANNEL_TYPES:
            redacted = _PHONE.sub(_redact_phone, redacted)
        if redacted == content:
            return message
        logger.warning(f"[GATEWAY] outbound payload redacted platform={message.get('platform')}")
        return {**message, "content": redacted}
