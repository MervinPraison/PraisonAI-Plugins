"""
Notification Plugin for PraisonAI Agents.

A passive lifecycle observer that pings an attended terminal user when a run
finishes (``SESSION_END``, or ``AFTER_AGENT`` for one-shot Agent/CLI runs),
errors (``ON_ERROR``), a background job completes (``JOB_COMPLETED``), or the
run pauses for approval (``ON_PERMISSION_ASK``).

``SESSION_END`` is only emitted by the bot/session runtime. For a plain
``Agent`` / one-shot CLI run the completion signal is ``AFTER_AGENT``, which
the SDK gates behind ``plugins.notification.allow_conversation: true`` for
third-party plugins. This plugin never reads or rewrites the prompt/response;
it returns both unchanged. Hooks missing from the installed SDK are skipped.

It never makes decisions: ``on_permission_ask`` always returns ``None`` so the
normal approval flow is unchanged. It is inert when stderr is not a TTY or
``CI`` is set (headless, piped, gateway/bot processes), and completion events
are debounced by ``min_seconds`` so short runs do not ping.

Configuration (read from ``on_config``):
    backend: ``"bell"`` (default, writes ``\\a`` to stderr), ``"os"``
        (``notify-send`` / ``osascript`` when available, else bell) or
        ``"command"`` (runs ``command``).
    command: Command template for the ``"command"`` backend, formatted with
        ``{event}``, ``{title}`` and ``{message}``; run without a shell.
    events: Events to notify on. Default: all of ``session_end``,
        ``on_error``, ``job_completed``, ``on_permission_ask``.
    min_seconds: Minimum run duration before completion events notify.
        Default ``10``. Errors and approval prompts always notify.
"""

from praisonaiagents.plugins.plugin import Plugin, PluginInfo, PluginHook
from praisonaiagents._logging import get_logger
from typing import Any, Dict, Optional
import os
import shlex
import shutil
import subprocess
import sys
import time

logger = get_logger(__name__)

_ALL_EVENTS = frozenset({"session_end", "on_error", "job_completed", "on_permission_ask"})
_DEBOUNCED = frozenset({"session_end", "job_completed"})
_HOOK_NAMES = ("SESSION_START", "SESSION_END", "BEFORE_AGENT", "AFTER_AGENT",
               "ON_ERROR", "ON_PERMISSION_ASK", "JOB_COMPLETED")


def _is_attended() -> bool:
    """True only for an interactive terminal session outside CI."""
    if os.environ.get("CI"):
        return False
    try:
        return sys.stderr.isatty()
    except Exception:
        return False


class NotificationPlugin(Plugin):
    """Terminal bell / desktop notification on key lifecycle moments."""

    def __init__(self) -> None:
        self._backend: str = "bell"
        self._command: Optional[str] = None
        self._events = set(_ALL_EVENTS)
        self._min_seconds: float = 10.0
        self._started_at: float = time.monotonic()

    @property
    def info(self) -> PluginInfo:
        return PluginInfo(
            name="notification",
            version="1.0.0",
            description=(
                "Rings the terminal bell or sends a desktop notification when "
                "an interactive run finishes, errors, or needs approval."
            ),
            author="PraisonAI",
            # Older SDKs lack some members (e.g. JOB_COMPLETED < 1.6.104).
            hooks=[h for h in (getattr(PluginHook, n, None) for n in _HOOK_NAMES) if h is not None],
        )

    def on_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        try:
            if config.get("backend") in ("bell", "os", "command"):
                self._backend = config["backend"]
            if isinstance(config.get("command"), str):
                self._command = config["command"]
            if isinstance(config.get("events"), (list, tuple, set)):
                self._events = {str(e) for e in config["events"]} & _ALL_EVENTS
            if "min_seconds" in config:
                self._min_seconds = max(0.0, float(config["min_seconds"]))
        except Exception as e:  # noqa: BLE001 — config must never break the runtime
            logger.debug(f"[NOTIFY] config parse error (non-fatal): {e}")
        return config

    # -- lifecycle hooks -------------------------------------------------

    def session_start(self, context: Dict[str, Any]) -> None:
        self._started_at = time.monotonic()

    def session_end(self, context: Dict[str, Any]) -> None:
        self._notify("session_end", "PraisonAI run finished")

    def before_agent(self, prompt: str, context: Dict[str, Any]) -> str:
        self._started_at = time.monotonic()
        return prompt

    def after_agent(self, response: str, context: Dict[str, Any]) -> str:
        self._notify("session_end", "PraisonAI run finished")
        return response

    def on_error(self, error_type: str, error_message: str, context: Dict[str, Any]) -> None:
        self._notify("on_error", f"PraisonAI run error: {error_type or error_message}".strip())

    def on_permission_ask(self, target: str, reason: str) -> Optional[bool]:
        self._notify("on_permission_ask", f"PraisonAI needs approval: {target or reason}")
        return None  # observe only; never auto-approve or deny

    def job_completed(self, payload: Dict[str, Any]) -> None:
        status = (payload or {}).get("status") or "done"
        self._notify("job_completed", f"PraisonAI job {status}")

    # -- delivery --------------------------------------------------------

    def _notify(self, event: str, message: str) -> None:
        if event not in self._events or not _is_attended():
            return
        if event in _DEBOUNCED and time.monotonic() - self._started_at < self._min_seconds:
            return
        try:
            if self._backend == "command" and self._command:
                fields = {"event": event, "title": "PraisonAI", "message": message}
                self._run([arg.format(**fields) for arg in shlex.split(self._command)])
            elif self._backend == "os" and self._os_notify(message):
                pass
            else:
                sys.stderr.write("\a")
                sys.stderr.flush()
        except Exception as e:  # noqa: BLE001 — notifications must never break a run
            logger.debug(f"[NOTIFY] delivery failed (non-fatal): {e}")

    def _os_notify(self, message: str) -> bool:
        if shutil.which("notify-send"):
            self._run(["notify-send", "PraisonAI", message])
            return True
        if shutil.which("osascript"):
            script = f"display notification {_applescript_str(message)} with title \"PraisonAI\""
            self._run(["osascript", "-e", script])
            return True
        return False

    @staticmethod
    def _run(argv: list) -> None:
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def _applescript_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
