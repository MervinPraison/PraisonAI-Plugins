"""Gateway audit plugin: durable SQLite trail of tool calls, tool results, errors and messages.

Stores metadata only: never message text, tool args, tool outputs or error messages. The one
exception is the delivery error of an undelivered message, which is stored with secrets masked by
the SDK and cut to 200 characters (on an SDK without the masker, only the exception type).

Message events are conversation hooks, so the SDK only delivers them when the operator grants them
in ``~/.praisonai/config.yaml``, under ``plugins.gateway_audit``: ``allow_surfaces:
[message_received, message_sent, message_undelivered]`` (praisonaiagents 1.10.0 or later), or the
wider ``allow_conversation: true``.

Env config: ``PRAISONAI_AUDIT_DB`` (``~/.praisonai/gateway_audit.db``),
``PRAISONAI_AUDIT_RETENTION_DAYS`` (30)."""

import contextlib
import json
import os
import sqlite3
import threading
import time
from typing import Any

from praisonaiagents._logging import get_logger
from praisonaiagents.plugins.plugin import Plugin, PluginHook, PluginInfo

logger = get_logger(__name__)

_SCHEMA = """CREATE TABLE IF NOT EXISTS audit_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts);"""
_PRUNE = "DELETE FROM audit_events WHERE ts < ?"
# The only message fields ever stored; ``content`` must never be added.
_MESSAGE_FIELDS = ("platform", "channel_id", "sender_id", "session_id", "message_id")


def _message_detail(message: dict[str, Any]) -> dict[str, Any]:
    return {k: str(message[k]) for k in _MESSAGE_FIELDS if message.get(k) not in (None, "")}


def _delivery_error(error: Any) -> str:
    text = str(error or "")
    try:
        from praisonaiagents.secrets import redact_outbound
    except ImportError:  # older SDK: keep only the exception type
        text = text.partition(":")[0]
    else:
        text = redact_outbound(text)  # before the cut, so no partial secret is left
    return text[:200]


class GatewayAuditPlugin(Plugin):
    """Durable, metadata-only activity audit trail. Hooks never rewrite or block."""

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = os.path.expanduser(db_path or os.environ.get(
            "PRAISONAI_AUDIT_DB") or os.path.join("~", ".praisonai", "gateway_audit.db"))
        raw = os.environ.get("PRAISONAI_AUDIT_RETENTION_DAYS", "").strip()
        days = float(raw) if raw.replace(".", "", 1).isdigit() and float(raw) > 0 else 30.0
        self._retention_s = days * 86400
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._inserts = 0
        self._warned = False

    @property
    def info(self) -> PluginInfo:
        return PluginInfo(name="gateway_audit", version="1.0.0", author="PraisonAI",
                          description="Durable metadata-only audit trail (SQLite).",
                          hooks=[PluginHook.ON_ERROR])

    def before_tool(self, tool_name: str, args: dict[str, Any]) -> None:
        self.record("tool_call", {"tool": tool_name})

    def after_tool(self, tool_name: str, result: Any) -> None:
        failed = isinstance(result, Exception) or (isinstance(result, dict) and result.get("error"))
        self.record("tool_result", {"tool": tool_name, "outcome": "error" if failed else "ok"})

    def on_error(self, error_type: str, error_message: str, context: dict[str, Any]) -> None:
        self.record("error", {"type": error_type})

    def before_message(self, message: dict[str, Any]) -> None:
        self.record("message_received", _message_detail(message))

    def message_sent(self, message: dict[str, Any]) -> None:
        self.record("message_sent", _message_detail(message))

    def message_undelivered(self, message: dict[str, Any]) -> None:
        self.record("message_undelivered", {
            **_message_detail(message),
            "error": _delivery_error(message.get("error")),
            "notice_delivered": bool(message.get("notice_delivered"))})

    def on_shutdown(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def record(self, kind: str, detail: dict[str, Any] | None = None) -> None:
        """Append one event. Never raises -- auditing must not break a turn."""
        with self._lock:
            try:
                conn = self._connect()
                conn.execute("INSERT INTO audit_events (ts, kind, detail) VALUES (?, ?, ?)",
                             (time.time(), kind, json.dumps(detail) if detail else None))
                self._inserts += 1
                if self._inserts % 500 == 0:  # prune every N inserts, not per event
                    conn.execute(_PRUNE, (time.time() - self._retention_s,))
                conn.commit()
            except Exception as exc:  # noqa: BLE001 - auditing must never break a turn
                if self._conn is not None:  # release the write lock
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                log = logger.debug if self._warned else logger.warning
                self._warned = True
                log(f"gateway_audit: failed to record {kind}: {exc}")

    def query(self, *, kind: str | None = None, since: float | None = None,
              limit: int = 100) -> list[dict[str, Any]]:
        """Return matching events, newest first. ``since`` is a Unix timestamp."""
        sql = ("SELECT * FROM audit_events WHERE (? IS NULL OR kind = ?) AND (? IS NULL OR ts >= ?)"
               " ORDER BY ts DESC, id DESC LIMIT ?")
        with self._lock:
            rows = self._connect().execute(sql, (kind, kind, since, since, int(limit))).fetchall()
        return [dict(r, detail=json.loads(r["detail"]) if r["detail"] else {}) for r in rows]

    def _connect(self) -> sqlite3.Connection:  # caller holds the lock; opened lazily
        if self._conn is None:
            os.makedirs(os.path.dirname(self._db_path) or ".", exist_ok=True)
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.executescript(_SCHEMA)
            conn.execute(_PRUNE, (time.time() - self._retention_s,))
            conn.commit()
            self._conn = conn
        return self._conn
