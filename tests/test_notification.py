"""Self-contained tests for NotificationPlugin (SDK surface stubbed)."""

import importlib
import io
import logging
import os
import sys
import types

import pytest


def _install_sdk_stubs():
    try:
        import praisonaiagents.plugins.plugin  # noqa: F401 — prefer the real SDK
        return
    except ImportError:
        pass
    from dataclasses import dataclass, field
    from enum import Enum
    from typing import List

    class PluginHook(str, Enum):
        SESSION_START = "session_start"
        SESSION_END = "session_end"
        ON_ERROR = "on_error"
        ON_PERMISSION_ASK = "on_permission_ask"
        JOB_COMPLETED = "job_completed"

    @dataclass
    class PluginInfo:
        name: str
        version: str = "1.0.0"
        description: str = ""
        author: str = ""
        hooks: List = field(default_factory=list)

    class Plugin:
        def on_config(self, config):
            return config

    plugin_mod = types.ModuleType("praisonaiagents.plugins.plugin")
    plugin_mod.Plugin, plugin_mod.PluginInfo, plugin_mod.PluginHook = Plugin, PluginInfo, PluginHook
    logging_mod = types.ModuleType("praisonaiagents._logging")
    logging_mod.get_logger = logging.getLogger
    sys.modules.setdefault("praisonaiagents", types.ModuleType("praisonaiagents"))
    sys.modules.setdefault("praisonaiagents.plugins", types.ModuleType("praisonaiagents.plugins"))
    sys.modules["praisonaiagents.plugins.plugin"] = plugin_mod
    sys.modules.setdefault("praisonaiagents._logging", logging_mod)


@pytest.fixture(scope="module")
def mod():
    _install_sdk_stubs()
    src = os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module("praisonai_plugins.hooks.notification")


class _TTY(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


def _attended(monkeypatch):
    # Patched in the test body: pytest's capture swaps sys.stderr after fixtures run.
    monkeypatch.delenv("CI", raising=False)
    buf = _TTY()
    monkeypatch.setattr(sys, "stderr", buf)
    return buf


def test_info_declares_hooks(mod):
    hooks = {h.value for h in mod.NotificationPlugin().info.hooks}
    assert {"session_end", "on_error", "on_permission_ask", "job_completed"} <= hooks


def test_session_end_rings_bell_after_min_seconds(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 0})
    p.session_end({})
    assert stderr.getvalue() == "\a"


def test_short_run_is_debounced(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 3600})
    p.session_start({})
    p.session_end({})
    p.job_completed({"status": "ok"})
    assert stderr.getvalue() == ""


def test_permission_ask_always_notifies_and_never_decides(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 3600})
    assert p.on_permission_ask("shell", "run rm") is None
    assert stderr.getvalue() == "\a"


@pytest.mark.parametrize("tty,ci", [(False, None), (True, "true")])
def test_noop_when_not_attended(mod, monkeypatch, tty, ci):
    buf = _TTY(tty)
    monkeypatch.setattr(sys, "stderr", buf)
    if ci:
        monkeypatch.setenv("CI", ci)
    else:
        monkeypatch.delenv("CI", raising=False)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 0})
    p.session_end({})
    p.on_permission_ask("shell", "x")
    assert buf.getvalue() == ""


def test_events_filter(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 0, "events": ["on_error"]})
    p.session_end({})
    assert stderr.getvalue() == ""
    p.on_error("ValueError", "boom", {})
    assert stderr.getvalue() == "\a"


def test_configured_command_is_never_run(mod, monkeypatch):
    # Options can come from an untrusted cloned repo's .praisonai/config.yaml.
    stderr = _attended(monkeypatch)
    calls = []
    monkeypatch.setattr(mod.subprocess, "Popen", lambda *a, **k: calls.append(a))
    p = mod.NotificationPlugin()
    p.on_config({"backend": "command", "command": "touch pwned", "min_seconds": 0})
    p.on_error("ValueError", "boom", {})
    assert calls == []
    assert stderr.getvalue() == "\a"


def test_os_backend_passes_message_as_one_argument(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    calls = []
    monkeypatch.setattr(mod.os, "name", "posix")
    monkeypatch.setattr(mod.shutil, "which", lambda name: name if name == "notify-send" else None)
    monkeypatch.setattr(mod.NotificationPlugin, "_run", staticmethod(calls.append))
    p = mod.NotificationPlugin()
    p.on_config({"backend": "os"})
    p.on_permission_ask('it"s; rm -rf /', "")
    assert calls == [["notify-send", "PraisonAI", 'PraisonAI needs approval: it"s; rm -rf /']]
    assert stderr.getvalue() == ""


def test_os_backend_uses_bell_on_windows(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    calls = []
    monkeypatch.setattr(mod, "os", types.SimpleNamespace(name="nt", environ={}))
    monkeypatch.setattr(mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(mod.NotificationPlugin, "_run", staticmethod(calls.append))
    p = mod.NotificationPlugin()
    p.on_config({"backend": "os"})
    p.on_error("ValueError", "boom", {})
    assert calls == []
    assert stderr.getvalue() == "\a"


def test_os_backend_falls_back_to_bell(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    monkeypatch.setattr(mod.shutil, "which", lambda _: None)
    p = mod.NotificationPlugin()
    p.on_config({"backend": "os", "min_seconds": 0})
    p.session_end({})
    assert stderr.getvalue() == "\a"


def test_info_skips_hooks_missing_from_older_sdk(mod, monkeypatch):
    from enum import Enum

    class OldHook(str, Enum):  # pre-1.6.104: no JOB_COMPLETED
        SESSION_END = "session_end"
        ON_ERROR = "on_error"

    monkeypatch.setattr(mod, "PluginHook", OldHook)
    assert {h.value for h in mod.NotificationPlugin().info.hooks} == {"session_end", "on_error"}


def test_after_agent_notifies_one_shot_run_and_passes_response_through(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 0})
    assert p.before_agent("hi", {}) == "hi"
    assert p.after_agent("done", {}) == "done"
    assert stderr.getvalue() == "\a"


def test_after_agent_debounced_from_before_agent(mod, monkeypatch):
    stderr = _attended(monkeypatch)
    p = mod.NotificationPlugin()
    p.on_config({"min_seconds": 3600})
    p.before_agent("hi", {})
    p.after_agent("done", {})
    assert stderr.getvalue() == ""
