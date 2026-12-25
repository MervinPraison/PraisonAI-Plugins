"""Feedback Reflection Plugin: a negative reaction becomes one note on the next turn.

When a user reacts to a bot chat with a thumbs-down, that user's next turn in the
same chat gets one short note asking the agent to reconsider. A cooldown keeps a
burst of reactions from repeating it, and ``feedback()`` returns the recorded verdicts.

Nothing happens until the operator grants the conversation hooks in
``~/.praisonai/config.yaml`` (``allow_surfaces`` needs praisonaiagents 1.10+)::

    plugins:
      enabled: [feedback_reflection]
      feedback_reflection:
        allow_surfaces: [before_agent, after_agent]
        # Optional, shown with the defaults:
        negative: ["👎", "❌"]
        positive: ["👍", "✅", "❤"]
        cooldown_seconds: 300

Where no ``praisonai.plugins`` entry point is installed for it, also register it
before the first ``Agent`` is created::

    get_plugin_manager().register(FeedbackReflectionPlugin())

Limits:
  - Only the Discord adapter sends reactions today, and only when its channel sets
    ``events: [reactions]``.
  - The reaction event does not say whose message it is on, so the note is worded
    with care.
  - Agents that run on a ``cli_backend`` never fire ``after_agent``, so they get no notes.
  - Core gives every ``before_agent`` plugin the original prompt and keeps the last
    rewrite. Do not combine this with a plugin that redacts prompts there: on a turn
    with a note, the unredacted prompt can reach the model.
  - Core logs that the rewritten prompt "is discarded"; the agent does apply it.
"""
from __future__ import annotations

import re
import time
from collections import OrderedDict, deque
from threading import Lock
from typing import Any

from praisonaiagents._logging import get_logger
from praisonaiagents.hooks.types import HookResult
from praisonaiagents.plugins.plugin import Plugin, PluginHook, PluginInfo, PluginType
from praisonaiagents.session.context import SessionContext, get_session_context

logger = get_logger(__name__)

_LIMIT = 1000
_NOTE = (
    "The user reacted negatively in this chat after your previous reply. "
    "If that was about your answer, reconsider it and correct course."
)
# Variation selector and skin tones: they change how an emoji looks, not what it means.
_EMOJI_STYLE = re.compile("[\ufe0f\U0001f3fb-\U0001f3ff]")

_Key = tuple[str, str, str]


def _normalise(emoji: Any) -> str:
    return _EMOJI_STYLE.sub("", str(emoji or "")).strip()


def _key(platform: Any, chat_id: Any, user_id: Any) -> _Key | None:
    """One user in one chat, or None when any part is unknown (never a shared key)."""
    key = (str(platform or ""), str(chat_id or ""), str(user_id or ""))
    return key if all(key) else None


def _session_key(session: SessionContext) -> _Key | None:
    return _key(session.platform, session.chat_id, session.user_id)


def _put(store: OrderedDict[_Key, Any], key: _Key, value: Any) -> None:
    store[key] = value
    store.move_to_end(key)
    if len(store) > _LIMIT:
        store.popitem(last=False)


class FeedbackReflectionPlugin(Plugin):
    """Turn a user's negative reaction into one note on their next turn."""

    def __init__(self) -> None:
        self._negative = frozenset({"👎", "❌"})
        self._positive = frozenset({"👍", "✅", "❤"})
        self._cooldown = 300.0
        # Reactions arrive on another thread than the turns; one lock guards all state.
        self._lock = Lock()
        self._answered: OrderedDict[_Key, bool] = OrderedDict()
        self._turn: OrderedDict[_Key, SessionContext] = OrderedDict()
        self._pending: OrderedDict[_Key, tuple[str, str]] = OrderedDict()
        self._noted_at: OrderedDict[_Key, float] = OrderedDict()
        self._feedback: deque[dict[str, Any]] = deque(maxlen=_LIMIT)

    @property
    def info(self) -> PluginInfo:
        return PluginInfo(
            name="feedback_reflection",
            version="1.0.0",
            description="Turns a negative reaction into one note on that user's next turn.",
            author="PraisonAI",
            hooks=[PluginHook.REACTION_RECEIVED, PluginHook.BEFORE_AGENT, PluginHook.AFTER_AGENT],
            plugin_type=PluginType.HOOK,
        )

    def on_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Apply ``negative``, ``positive`` and ``cooldown_seconds``; ignore invalid values."""
        for name in ("negative", "positive"):
            value = config.get(name)
            if isinstance(value, list) and all(isinstance(e, str) and _normalise(e) for e in value):
                setattr(self, f"_{name}", frozenset(map(_normalise, value)))
            elif value is not None:
                logger.warning(f"[FEEDBACK] ignoring invalid {name}: expected a list of emoji")
        value = config.get("cooldown_seconds")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            self._cooldown = value
        elif value is not None:
            logger.warning("[FEEDBACK] ignoring invalid cooldown_seconds: expected a number >= 0")
        return config

    def reaction_received(self, payload: dict[str, Any]) -> None:
        kind = payload.get("kind")
        key = _key(payload.get("platform"), payload.get("chat_id"), payload.get("user_id"))
        if key is None or kind not in ("reaction_added", "reaction_removed"):
            return
        emoji = _normalise(payload.get("emoji"))
        if emoji in self._negative:
            verdict = "negative"
        elif emoji in self._positive:
            verdict = "positive"
        else:
            verdict = "neutral"
        message_id = str(payload.get("message_id") or "")
        source = (message_id, emoji)
        with self._lock:
            if key not in self._answered:
                return
            self._feedback.append({
                "time": time.time(),
                "kind": kind,
                "platform": key[0],
                "chat_id": key[1],
                "user_id": key[2],
                "message_id": message_id,
                "emoji": emoji,
                "verdict": verdict,
            })
            if kind == "reaction_removed":
                if self._pending.get(key) == source:
                    del self._pending[key]
            elif verdict == "negative":
                noted_at = self._noted_at.get(key)
                if noted_at is None or time.monotonic() - noted_at >= self._cooldown:
                    _put(self._pending, key, source)

    def before_agent(self, prompt: str, context: dict[str, Any]) -> HookResult | None:
        session = get_session_context()
        key = _session_key(session)
        if key is None:
            return None
        with self._lock:
            # The bot sets one context per turn. Agents called within that turn share it
            # and must not take a note meant for the user's next message.
            if self._turn.get(key) is session:
                return None
            _put(self._turn, key, session)
            if self._pending.pop(key, None) is None:
                return None
            _put(self._noted_at, key, time.monotonic())
        # The agent reads only modified_input; a returned string would be dropped.
        return HookResult(decision="allow", modified_input={"prompt": f"{prompt}\n\n{_NOTE}"})

    def after_agent(self, response: str, context: dict[str, Any]) -> None:
        key = _session_key(get_session_context())
        if key is not None:
            with self._lock:
                _put(self._answered, key, True)

    def feedback(self) -> list[dict[str, Any]]:
        """Return a copy of the latest 1,000 reactions to answered chats, oldest first.

        Kept in memory only. Entries hold user and chat ids, never message text.
        """
        with self._lock:
            return [dict(entry) for entry in self._feedback]
