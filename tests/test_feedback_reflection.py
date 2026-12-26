"""Tests for the FeedbackReflectionPlugin.

Every turn and reaction goes through the real ``PluginManager``, ``HookRegistry``
and ``HookRunner``; one test also runs a real ``Agent`` with a stubbed model call.
"""

import asyncio
from types import SimpleNamespace

import pytest
from praisonaiagents import Agent
from praisonaiagents.hooks.events import AfterAgentInput, BeforeAgentInput, PlatformEventInput
from praisonaiagents.hooks.registry import HookRegistry
from praisonaiagents.hooks.runner import HookRunner
from praisonaiagents.hooks.types import HookEvent
from praisonaiagents.plugins.manager import PluginManager
from praisonaiagents.plugins.plugin import PluginType
from praisonaiagents.session.context import clear_session_context, set_session_context

from praisonai_plugins.hooks import feedback_reflection as mod
from praisonai_plugins.hooks.feedback_reflection import FeedbackReflectionPlugin

GRANT = {"allow_surfaces": ["before_agent", "after_agent"]}


def noted(prompt):
    return f"{prompt}\n\n{mod._NOTE}"


class Bot:
    """Drives one plugin the way the gateway does."""

    def __init__(self, **options):
        self.plugin = FeedbackReflectionPlugin()
        self.registry = HookRegistry()
        self.runner = HookRunner(self.registry)
        manager = PluginManager()
        assert manager.register(self.plugin)
        manager.set_plugin_options({"feedback_reflection": options})
        manager.apply_plugin_options()
        manager.wire_into_hook_registry(self.registry)

    def fire(self, event, data):
        results = self.runner.execute_sync(event, data)
        # The runner reports a raising hook as a denial instead of raising.
        assert all(r.success for r in results), [r.error for r in results]
        return results

    def turn(self, prompt, platform="discord", chat="c1", user="u1"):
        """Run one user turn in its own session context, as the bot does."""
        token = set_session_context(platform=platform, chat_id=chat, user_id=user)
        try:
            return self.run(prompt)
        finally:
            clear_session_context(token)

    def run(self, prompt):
        """Run one agent and return the prompt it would use."""
        common = {"session_id": "s", "cwd": ".", "timestamp": "0", "agent_name": "bot"}
        for result in self.fire(HookEvent.BEFORE_AGENT, BeforeAgentInput(
                event_name=HookEvent.BEFORE_AGENT, prompt=prompt, **common)):
            # Same read-back as Agent: only modified_input counts.
            if result.output and result.output.modified_input:
                prompt = result.output.modified_input["prompt"]
        self.fire(HookEvent.AFTER_AGENT, AfterAgentInput(
            event_name=HookEvent.AFTER_AGENT, prompt=prompt, response="ok", **common))
        return prompt

    def react(self, emoji="👎", kind="reaction_added", platform="discord", chat="c1", user="u1",
              message="m1"):
        """Fire a reaction outside any session context, as the bot does."""
        assert self.fire(HookEvent.REACTION_RECEIVED, PlatformEventInput(
            session_id="", cwd=".", event_name=HookEvent.REACTION_RECEIVED, timestamp="0",
            agent_name="bot", kind=kind, platform=platform, chat_id=chat, user_id=user,
            message_id=message, emoji=emoji))


@pytest.fixture
def bot():
    return Bot(**GRANT)


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    # The wall clock runs backwards here: the cooldown must not depend on it.
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1e9 - now[0]))
    return now


def test_info():
    info = FeedbackReflectionPlugin().info
    assert info.name == "feedback_reflection"
    assert info.plugin_type == PluginType.HOOK
    assert {h.value for h in info.hooks} == {"reaction_received", "before_agent", "after_agent"}


def test_negative_reaction_adds_note_once_to_that_users_next_turn(bot):
    others = [{"user": "u2"}, {"chat": "c2"}, {"platform": "slack"}]
    for other in [{}, *others]:
        assert bot.turn("q1", **other) == "q1"
    bot.react()
    for other in others:
        assert bot.turn("q2", **other) == "q2"
    assert bot.turn("q2") == noted("q2")
    assert bot.turn("q3") == "q3"


@pytest.mark.parametrize("method", ["chat", "achat"])
def test_note_reaches_the_model_through_a_real_agent(bot, monkeypatch, tmp_path, method):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PRAISONAI_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    agent = Agent(name="bot", instructions="x", hooks=bot.registry)
    sent = []

    def complete(messages=None, *args, **kwargs):
        sent.append([m["content"] for m in messages if m["role"] == "user"][-1])
        message = SimpleNamespace(content="ok", tool_calls=None, role="assistant", reasoning_content=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop", index=0)],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            model="stub")

    async def acomplete(*args, **kwargs):
        return complete(*args, **kwargs)

    monkeypatch.setattr(agent, "_chat_completion", complete)
    monkeypatch.setattr(agent, "_achat_completion_with_retry", acomplete)

    def ask(prompt):
        token = set_session_context(platform="discord", chat_id="c1", user_id="u1")
        try:
            reply = getattr(agent, method)(prompt)
            if method == "achat":
                asyncio.run(reply)
        finally:
            clear_session_context(token)

    ask("q1")
    bot.react()
    ask("q2")
    ask("q3")
    assert sent == ["q1", noted("q2"), "q3"]


@pytest.mark.parametrize("emoji", ["👎", "👎🏽", "❌", "❌\ufe0f"])
def test_negative_emoji_variants(bot, emoji):
    bot.turn("q1")
    bot.react(emoji)
    assert bot.turn("q2") == noted("q2")


@pytest.mark.parametrize("emoji, verdict", [
    ("👍🏿", "positive"), ("❤\ufe0f", "positive"), ("🎉", "neutral"), ("<:no:123>", "neutral"),
    ("", "neutral"), (None, "neutral"),
])
def test_other_emoji_add_no_note(bot, emoji, verdict):
    bot.turn("q1")
    bot.react(emoji)
    assert bot.plugin.feedback()[0]["verdict"] == verdict
    assert bot.turn("q2") == "q2"


def test_no_note_before_any_answer(bot):
    bot.react()
    assert bot.turn("q1") == "q1"
    assert bot.plugin.feedback() == []


@pytest.mark.parametrize("missing", ["platform", "chat", "user"])
def test_incomplete_identity_is_ignored(bot, missing):
    bot.turn("q1", **{missing: ""})
    bot.react(**{missing: ""})
    assert bot.turn("q2", **{missing: ""}) == "q2"
    assert not bot.plugin._answered and not bot.plugin.feedback()


def test_removal_cancels_only_the_matching_reaction(bot):
    bot.turn("q1")
    bot.react()
    bot.react(kind="reaction_removed", message="other")
    bot.react(kind="reaction_removed", emoji="❌")
    assert bot.turn("q2") == noted("q2")
    bot.plugin._noted_at.clear()
    bot.react()
    bot.react(kind="reaction_removed")
    assert bot.turn("q3") == "q3"


@pytest.mark.parametrize("kind, recorded", [("reaction_removed", 1), ("message_edited", 0)])
def test_only_an_added_reaction_adds_a_note(bot, kind, recorded):
    bot.turn("q1")
    bot.react(kind=kind)
    assert bot.turn("q2") == "q2"
    assert [entry["kind"] for entry in bot.plugin.feedback()] == [kind] * recorded


def test_agents_called_within_a_turn_do_not_take_the_note(bot):
    bot.turn("q1")
    token = set_session_context(platform="discord", chat_id="c1", user_id="u1")
    try:
        assert bot.run("q2") == "q2"
        bot.react()
        assert bot.run("sub-agent task") == "sub-agent task"
    finally:
        clear_session_context(token)
    assert bot.turn("q3") == noted("q3")


def test_cooldown_is_per_user(bot, clock):
    bot.turn("q1")
    bot.turn("q1", user="u2")
    bot.react()
    assert bot.turn("q2") == noted("q2")
    clock[0] = 299.0
    bot.react()
    bot.react(user="u2")
    assert bot.turn("q3") == "q3"
    assert bot.turn("q3", user="u2") == noted("q3")
    clock[0] = 300.0
    bot.react()
    assert bot.turn("q4") == noted("q4")


def test_without_grant_the_plugin_is_inert():
    bot = Bot()
    assert not bot.registry.has_hooks(HookEvent.BEFORE_AGENT)
    assert not bot.registry.has_hooks(HookEvent.AFTER_AGENT)
    bot.turn("q1")
    bot.react()
    assert bot.turn("q2") == "q2"
    assert bot.plugin.feedback() == []


def test_options_replace_the_defaults():
    bot = Bot(**GRANT, negative=["💩", "👎🏽"], positive=[], cooldown_seconds=0)
    bot.turn("q1")
    for emoji, expected in (("💩", noted("q")), ("👎", noted("q")), ("❌", "q")):
        bot.react(emoji)
        assert bot.turn("q") == expected
    bot.react("👍")
    assert bot.plugin.feedback()[-1]["verdict"] == "neutral"


@pytest.mark.parametrize("options", [
    {"negative": "👎👍"}, {"negative": [1]}, {"negative": [""]}, {"positive": {"👎": 1}},
    {"cooldown_seconds": -1}, {"cooldown_seconds": float("nan")}, {"cooldown_seconds": True},
    {"cooldown_seconds": "5"},
])
def test_invalid_options_keep_the_defaults(options):
    plugin, default = FeedbackReflectionPlugin(), FeedbackReflectionPlugin()
    plugin.on_config(options)  # called directly: the manager would hide an exception
    for name in ("_negative", "_positive", "_cooldown"):
        assert getattr(plugin, name) == getattr(default, name)


def test_state_is_bounded_and_drops_the_oldest(bot, monkeypatch):
    monkeypatch.setattr(mod, "_LIMIT", 2)
    for user in ("u1", "u2", "u1", "u3"):  # u1 is active again, so u2 is the oldest
        bot.turn("q1", user=user)
    for user in ("u1", "u3"):
        bot.react(user=user)
    assert [key[2] for key in bot.plugin._answered] == ["u1", "u3"]
    assert [key[2] for key in bot.plugin._turn] == ["u1", "u3"]
    assert [key[2] for key in bot.plugin._pending] == ["u1", "u3"]
    assert bot.plugin._feedback.maxlen == 1000
    for user in ("u4", "u5", "u6"):
        bot.turn("q1", user=user)
        bot.react(user=user)
        assert bot.turn("q2", user=user) == noted("q2")
    assert [key[2] for key in bot.plugin._noted_at] == ["u5", "u6"]


def test_feedback_returns_a_copy_without_message_text(bot, clock):
    bot.turn("secret question")
    bot.react()
    entry, = bot.plugin.feedback()
    assert entry == {
        "time": 1e9, "kind": "reaction_added", "platform": "discord", "chat_id": "c1",
        "user_id": "u1", "message_id": "m1", "emoji": "👎", "verdict": "negative",
    }
    entry["verdict"] = "changed"
    assert bot.plugin.feedback()[0]["verdict"] == "negative"


def test_entry_point_registered():
    from importlib.metadata import entry_points

    value, = [ep.value for ep in entry_points(group="praisonai.plugins") if ep.name == "feedback_reflection"]
    assert value == "praisonai_plugins.hooks.feedback_reflection:FeedbackReflectionPlugin"
