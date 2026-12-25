"""Tests for the GatewayAuditPlugin (durable metadata-only activity trail)."""

import importlib
import os
import sys
import time

import pytest

pytest.importorskip("praisonaiagents")

SRC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

audit_mod = importlib.import_module("praisonai_plugins.observability.gateway_audit")


@pytest.fixture
def plugin(tmp_path):
    p = audit_mod.GatewayAuditPlugin(db_path=str(tmp_path / "audit.db"))
    yield p
    p.on_shutdown()


def test_tool_events_never_rewrite_or_store_args(plugin):
    assert plugin.before_tool("shell", {"cmd": "rm -rf /tmp/x"}) is None
    assert plugin.after_tool("shell", {"error": "boom"}) is None

    events = plugin.query()
    assert events[0]["detail"] == {"tool": "shell", "outcome": "error"}
    assert events[1]["detail"] == {"tool": "shell"}
    assert "rm -rf" not in str(events)


def test_error_and_filters(plugin):
    assert plugin.on_error("ValueError", "secret detail", {"k": "v"}) is None
    plugin.record("tool_call", {"tool": "x"})

    assert plugin.query(kind="error")[0]["detail"] == {"type": "ValueError"}
    assert "secret detail" not in str(plugin.query())
    assert plugin.query(kind="tool_call", limit=5)[0]["detail"] == {"tool": "x"}
    assert plugin.query(since=time.time() + 60) == []


def test_survives_restart_and_prunes_expired(tmp_path):
    db = str(tmp_path / "audit.db")
    first = audit_mod.GatewayAuditPlugin(db_path=db)
    first.record("tool_call", {"tool": "kept"})
    first._conn.execute("INSERT INTO audit_events (ts, kind) VALUES (?, 'old')",
                        (time.time() - 400 * 86400,))
    first._conn.commit()
    first.on_shutdown()

    second = audit_mod.GatewayAuditPlugin(db_path=db)
    kinds = [e["kind"] for e in second.query()]
    second.on_shutdown()
    assert kinds == ["tool_call"]


def test_message_events_store_metadata_only(plugin):
    message = {"content": "private text", "platform": "telegram", "channel_id": 0,
               "channel_type": "dm", "sender_id": "u1", "session_id": "", "message_id": None}
    assert plugin.before_message(message) is None
    assert plugin.message_sent({"content": "private text", "platform": "slack"}) is None
    assert plugin.message_undelivered(
        {"content": "private text", "error": "x" * 200 + "y" * 300, "notice_delivered": True}) is None

    assert [(e["kind"], e["detail"]) for e in plugin.query()] == [
        ("message_undelivered", {"error": "x" * 200, "notice_delivered": True}),
        ("message_sent", {"platform": "slack"}),
        ("message_received", {"platform": "telegram", "channel_id": "0", "sender_id": "u1"}),
    ]
    assert "private text" not in str(plugin.query())


def test_delivery_error_is_masked_before_it_is_cut(plugin, monkeypatch):
    error = "Forbidden: " + "x" * 169 + " Bearer " + "a" * 40
    plugin.message_undelivered({"error": error})
    monkeypatch.setitem(sys.modules, "praisonaiagents.secrets", None)  # SDK without the masker
    plugin.message_undelivered({"error": error})

    assert [e["detail"]["error"] for e in plugin.query()] == [
        "Forbidden", "Forbidden: " + "x" * 169 + " [REDACTED]"]


def _wire(plugin, options=None):
    from praisonaiagents.hooks.registry import HookRegistry
    from praisonaiagents.plugins.manager import PluginManager

    manager = PluginManager()
    assert manager.register(plugin)
    if options:
        manager.set_plugin_options({"gateway_audit": options})
    registry = HookRegistry()
    manager.wire_into_hook_registry(registry)
    return registry


def test_message_hooks_not_wired_without_grant(plugin):
    from praisonaiagents.hooks.types import HookEvent

    registry = _wire(plugin)
    for event in (HookEvent.BEFORE_TOOL, HookEvent.AFTER_TOOL, HookEvent.ON_ERROR):
        assert registry.has_hooks(event)
    for event in (HookEvent.MESSAGE_RECEIVED, HookEvent.MESSAGE_SENT,
                  HookEvent.MESSAGE_UNDELIVERED):
        assert not registry.has_hooks(event)


@pytest.mark.parametrize("grant", [
    {"allow_conversation": True},
    {"allow_surfaces": ["message_received", "message_sent", "message_undelivered"]},
])
def test_granted_message_events_are_recorded_through_sdk_bridge(plugin, grant):
    from praisonaiagents.hooks import HookRunner
    from praisonaiagents.hooks.events import (
        MessageReceivedInput, MessageSentInput, MessageUndeliveredInput)
    from praisonaiagents.hooks.types import HookEvent

    runner = HookRunner(_wire(plugin, grant))
    base = {"session_id": "s1", "cwd": "", "timestamp": "", "platform": "telegram",
            "channel_id": "c1", "content": "private text"}
    for event, cls, extra in (
        (HookEvent.MESSAGE_RECEIVED, MessageReceivedInput, {"sender_id": "u1", "message_id": "m1"}),
        (HookEvent.MESSAGE_SENT, MessageSentInput, {"message_id": "m2"}),
        (HookEvent.MESSAGE_UNDELIVERED, MessageUndeliveredInput, {"error": "chat not found"}),
    ):
        data = cls(event_name=event.value, **base, **extra)
        result, = runner.execute_sync(event, data)
        assert result.success
        assert data.content == "private text"

    common = {"platform": "telegram", "channel_id": "c1", "session_id": "s1"}
    assert [(e["kind"], e["detail"]) for e in plugin.query()] == [
        ("message_undelivered", {**common, "error": "chat not found", "notice_delivered": False}),
        ("message_sent", {**common, "message_id": "m2"}),
        ("message_received", {**common, "sender_id": "u1", "message_id": "m1"}),
    ]
    assert "private text" not in str(plugin.query())


def test_failed_commit_rolls_back_and_warns_once(plugin, monkeypatch):
    plugin.record("tool_call", {"tool": "warmup"})
    real = plugin._conn
    warnings = []
    monkeypatch.setattr(audit_mod.logger, "warning", lambda msg, *a, **k: warnings.append(msg))

    class _FailingCommit:
        def __getattr__(self, name):
            return getattr(real, name)

        def commit(self):
            raise audit_mod.sqlite3.OperationalError("database is locked")

    plugin._conn = _FailingCommit()
    plugin.record("tool_call", {"tool": "lost1"})
    plugin.record("tool_call", {"tool": "lost2"})
    assert len(warnings) == 1
    assert not real.in_transaction  # write lock released

    plugin._conn = real
    plugin.record("tool_call", {"tool": "after"})
    assert [e["detail"]["tool"] for e in plugin.query()] == ["after", "warmup"]
