"""Microsoft Teams channel for the PraisonAI gateway (Azure Bot / Bot Framework).

Usage::

    pip install "praisonai-plugins[teams]"

    channels:
      teams:
        token: ${TEAMS_CLIENT_SECRET}
        app_id: ${TEAMS_APP_ID}
        tenant_id: ${TEAMS_TENANT_ID}
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from collections import OrderedDict
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Union
from urllib.parse import quote

from praisonai_bot.bots._failure import failure_reply_text
from praisonai_bot.bots._group_policy import (
    MentionFacts,
    decide_group_admission,
    record_passive_group_message,
)
from praisonai_bot.bots._protocol_mixin import ChatAdapterMixin, MessageHookMixin
from praisonai_bot.bots._resilience import server_retry_after
from praisonai_bot.bots._session import build_session_manager
from praisonai_bot.bots._typing_indicator import with_typing_renewal
from praisonai_bot.bots._unknown_user import is_sender_allowed
from praisonai_bot.bots.webhook_security import webhook_bind_host
from praisonaiagents.bots import (
    BasePlatformAdapter,
    BotChannel,
    BotConfig,
    BotMessage,
    BotUser,
    PlatformCapabilities,
    ProbeResult,
    SendErrorKind,
    SendResult,
)
from praisonaiagents.bots.protocols import ChannelField
from praisonaiagents.gateway import InMemoryIdempotencyStore

logger = logging.getLogger(__name__)

_ISSUER = "https://api.botframework.com"
_KEYS_URL = "https://login.botframework.com/v1/.well-known/keys"
_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
_SCOPE = "https://api.botframework.com/.default"

_CLOCK_SKEW = 300  # seconds
_KEYS_TTL = 24 * 3600
_KEYS_RETRY_DELAY = 10  # made-up key ids or an outage cost one key request in this time
_TOKEN_MARGIN = 300  # renew the access token this long before it expires
_MAX_CONVERSATIONS = 10_000


class _HTTPError(RuntimeError):
    """A failed Microsoft API call; ``status`` drives the retry decision."""

    def __init__(self, what: str, response: Any):
        super().__init__(f"{what} failed: HTTP {response.status}")
        self.status = response.status
        self.headers = response.headers  # read by server_retry_after


class TeamsDescriptor:
    """Config keys and prompt hint the gateway reads from the adapter class."""

    config_fields = [
        # First and required: when the gateway enables a channel from the
        # environment, it takes the first required field as the channel's token.
        ChannelField(
            name="token", required=True, secret=True,
            prompt="Client secret of the Azure Bot's app registration",
            env="TEAMS_CLIENT_SECRET",
        ),
        ChannelField(
            name="app_id", required=True,
            prompt="Microsoft App ID of the Azure Bot", env="TEAMS_APP_ID",
        ),
        ChannelField(
            name="tenant_id", required=True,
            prompt="Microsoft Entra tenant ID", env="TEAMS_TENANT_ID",
        ),
        ChannelField(name="webhook_port", prompt="Port to listen on (default 3978)"),
        ChannelField(name="webhook_path", prompt="Path to listen on (default /api/messages)"),
    ]
    system_prompt_hint = (
        "You are replying on Microsoft Teams: basic markdown is rendered "
        "(bold, italic, lists, links, code); keep replies concise."
    )


class TeamsBot(ChatAdapterMixin, MessageHookMixin, BasePlatformAdapter):
    """Answers Teams messages sent to an Azure Bot's messaging endpoint.

    ``token`` is the client secret of the bot's app registration.
    """

    platform_name = "teams"
    capabilities = PlatformCapabilities(
        max_message_length=20000,
        supports_typing=True,
        accepts_webhooks=True,
        verifies_webhook_signature=True,
    )
    channel_descriptor = TeamsDescriptor()

    def __init__(
        self,
        token: str = "",
        agent: Any = None,
        config: Optional[BotConfig] = None,
        app_id: str = "",
        tenant_id: str = "",
        webhook_port: int = 3978,
        webhook_path: str = "/api/messages",
        **kwargs: Any,
    ):
        self._token = token or os.environ.get("TEAMS_CLIENT_SECRET", "")
        self._app_id = app_id or os.environ.get("TEAMS_APP_ID", "")
        self._tenant_id = tenant_id or os.environ.get("TEAMS_TENANT_ID", "")
        # The gateway passes raw YAML: the port may be a string, or empty.
        self._webhook_port = 3978 if webhook_port in (None, "") else int(webhook_port)
        self._webhook_path = webhook_path or "/api/messages"

        self._agent = agent
        self.config = config or BotConfig()
        self._allow_silence = getattr(self.config, "allow_silence", False)
        self._session = build_session_manager(self.config, platform="teams")
        self._message_handlers: List[Callable] = []
        self._command_handlers: Dict[str, Callable] = {}
        self._is_running = False
        self._bot_user: Optional[BotUser] = None

        self._http: Any = None
        self._runner: Any = None
        self._tasks: set = set()
        self._seen = InMemoryIdempotencyStore(max_entries=1000)
        self._service_urls: "OrderedDict[str, str]" = OrderedDict()

        self._keys: Dict[str, Dict[str, Any]] = {}
        self._keys_at = 0.0
        self._keys_retry_at = 0.0
        self._keys_lock = asyncio.Lock()
        self._access_token = ""
        self._access_token_until = 0.0
        self._access_token_lock = asyncio.Lock()

    @property
    def platform(self) -> str:
        return "teams"

    # ── Lifecycle ───────────────────────────────────────────────────

    def _new_client(self) -> Any:
        """Check the settings and the optional packages, then open an HTTP client."""
        missing = [
            name
            for name, value in (
                ("token", self._token), ("app_id", self._app_id), ("tenant_id", self._tenant_id),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Teams channel needs: {', '.join(missing)}")
        try:
            import aiohttp
            from jwt.algorithms import RSAAlgorithm  # noqa: F401 — needs PyJWT[crypto]
        except ImportError as exc:
            raise ImportError(
                'Teams needs extra packages: pip install "praisonai-plugins[teams]"'
            ) from exc
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        """Open the HTTP client and the webhook server."""
        if self._is_running:
            return True
        host = webhook_bind_host(self._token, server="Teams", hint="Set token")
        self._http = self._new_client()
        try:
            from aiohttp import web

            app = web.Application()
            app.router.add_post(self._webhook_path, self._handle_webhook)
            runner = web.AppRunner(app)
            try:
                await runner.setup()
                await web.TCPSite(runner, host, self._webhook_port).start()
            except BaseException:
                await runner.cleanup()
                raise
        except BaseException:
            await self.disconnect()
            raise
        # Only now: a stop() during the bind would clean up too early and leave
        # the port open. The base start() disconnects again in that case.
        self._runner = runner
        self._is_running = True
        logger.info("Teams listening on %s:%s%s", host, self._webhook_port, self._webhook_path)
        return True

    async def disconnect(self) -> None:
        """Close the server, cancel running replies, then close the client."""
        self._is_running = False
        runner, self._runner = self._runner, None
        if runner is not None:
            await runner.cleanup()
        # A message handler may stop the bot from within its own task.
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        client, self._http = self._http, None
        if client is not None:
            await client.close()

    async def probe(self) -> ProbeResult:
        """Check the credentials by requesting an access token; opens no port."""
        started = time.monotonic()
        error = None
        try:
            client = self._new_client()
            try:
                await self._request_access_token(client)
            finally:
                await client.close()
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        return ProbeResult(
            ok=error is None,
            platform=self.platform,
            elapsed_ms=(time.monotonic() - started) * 1000,
            error=error,
        )

    # ── Request verification ────────────────────────────────────────

    def _cached_key(self, kid: Any) -> Optional[Dict[str, Any]]:
        return self._keys.get(kid) if time.time() - self._keys_at <= _KEYS_TTL else None

    async def _signing_key(self, kid: Any) -> Any:
        """Return Microsoft's public key ``kid``, refreshing the cached set if needed."""
        import jwt

        key = self._cached_key(kid)
        if key is None:
            async with self._keys_lock:
                key = self._cached_key(kid)  # fetched while this request waited?
                if key is None and time.time() >= self._keys_retry_at:
                    try:
                        async with self._http.get(_KEYS_URL) as resp:
                            if resp.status != 200:
                                raise _HTTPError("Bot Framework key request", resp)
                            data = await resp.json(content_type=None)
                        self._keys = {k["kid"]: k for k in data["keys"] if k.get("kid")}
                        self._keys_at = time.time()
                        key = self._cached_key(kid)
                    finally:
                        if key is None:
                            self._keys_retry_at = time.time() + _KEYS_RETRY_DELAY
        if key is None:
            raise KeyError("unknown signing key")
        # The key set lists the channels each key may sign for.
        if "msteams" not in (key.get("endorsements") or ["msteams"]):
            raise PermissionError("signing key is not endorsed for Teams")
        return jwt.PyJWK(key).key

    async def _verify(self, authorization: str) -> Optional[Dict[str, Any]]:
        """Return the claims of a valid Bot Framework token, else None."""
        import jwt

        scheme, _, raw = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return None
        try:
            return jwt.decode(
                raw,
                await self._signing_key(jwt.get_unverified_header(raw).get("kid")),
                algorithms=["RS256"],
                issuer=_ISSUER,
                audience=self._app_id,
                leeway=_CLOCK_SKEW,
                options={"require": ["exp", "iss", "aud"]},
            )
        except Exception as exc:  # fail closed, also when the keys can't be fetched
            logger.warning("Teams request rejected: %s", type(exc).__name__)
            return None

    # ── Receiving ───────────────────────────────────────────────────

    async def _handle_webhook(self, request: Any) -> Any:
        """Verify a request, answer 200 at once and reply from a tracked task."""
        from aiohttp import web

        claims = await self._verify(request.headers.get("Authorization", ""))
        if claims is None:
            return web.Response(status=401)
        try:
            activity = await request.json()
        except (ValueError, LookupError, RecursionError):  # bad JSON or charset
            activity = None
        if not isinstance(activity, dict):
            return web.Response(status=400)
        service_url = activity.get("serviceUrl")
        if (
            not isinstance(service_url, str)
            or not service_url.startswith("https://")
            or claims.get("serviceurl") != service_url
        ):
            logger.warning("Teams request rejected: serviceUrl does not match the token")
            return web.Response(status=401)

        task = asyncio.create_task(self._process(activity))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return web.Response(status=200)

    async def _process(self, activity: Dict[str, Any]) -> None:
        """Handle one verified activity. Logs never carry message text."""
        try:
            message = self._to_message(activity)
            if message is not None:
                await self._answer(message, activity["serviceUrl"])
        except Exception as exc:
            logger.error("Teams message failed: %s", type(exc).__name__)

    def _to_message(self, activity: Dict[str, Any]) -> Optional[BotMessage]:
        """Convert an activity to a message; None when it is not one to answer."""
        # Azure Bots also have Web Chat and Direct Line, where the client picks
        # the sender id. Only Teams vouches for it.
        if activity.get("type") != "message" or activity.get("channelId") != "msteams":
            return None
        conversation = activity.get("conversation") or {}
        tenant = (
            ((activity.get("channelData") or {}).get("tenant") or {}).get("id")
            or conversation.get("tenantId")
            or ""
        )
        if tenant.lower() != self._tenant_id.lower():
            logger.warning("Teams message ignored: it comes from another tenant")
            return None

        chat_id = conversation.get("id")
        message_id = activity.get("id")
        if not chat_id or not message_id:
            return None
        # Ids are timestamps, so they are unique only within a conversation.
        key = f"{chat_id}\n{message_id}"
        if not self._seen.reserve(key):
            return None
        self._seen.record(key)

        text = activity.get("text") or ""
        bot_id = (activity.get("recipient") or {}).get("id")
        mentioned = False
        for entity in activity.get("entities") or []:
            if (
                entity.get("type") == "mention"
                and bot_id
                and (entity.get("mentioned") or {}).get("id") == bot_id
            ):
                mentioned = True
                text = text.replace(entity.get("text") or "", "")
        text = text.strip()
        if not text:
            return None

        sender = activity.get("from") or {}
        is_dm = conversation.get("conversationType") == "personal"
        return BotMessage(
            message_id=message_id,
            content=text,
            sender=BotUser(
                user_id=sender.get("aadObjectId") or sender.get("id") or "",
                display_name=sender.get("name"),
            ),
            channel=BotChannel(channel_id=chat_id, channel_type="dm" if is_dm else "group"),
            metadata={"mentioned": mentioned},
        )

    async def _answer(self, message: BotMessage, service_url: str) -> None:
        """Run the hooks, the access check and the agent, then send the reply."""
        chat_id, user_id = message.channel.channel_id, message.sender.user_id
        received = self.fire_message_received(message)
        if received["drop"]:
            return
        # In a team, each thread has its own id: "<channel id>;messageid=<thread>".
        if not is_sender_allowed(self, user_id, chat_id.partition(";")[0]):
            logger.info("Teams message ignored: the sender is not allowed")
            return
        text = received["content"]
        admission = decide_group_admission(
            self.config,
            chat_type=message.channel.channel_type,
            mention=MentionFacts(explicit=message.metadata["mentioned"]),
            is_command=text.startswith("/"),
        )
        if not admission.admit:
            if admission.observe:
                record_passive_group_message(self, message)
            return

        self._service_urls[chat_id] = service_url
        self._service_urls.move_to_end(chat_id)
        if len(self._service_urls) > _MAX_CONVERSATIONS:
            self._service_urls.popitem(last=False)

        for handler in self._message_handlers:
            try:
                result = handler(message)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.error("Teams message handler failed: %s", type(exc).__name__)
            if self._http is None:  # the handler stopped the bot
                return

        if self._agent is None:  # read after the handlers: routing may set it
            return
        try:
            reply = await with_typing_renewal(
                partial(self.send_typing, chat_id),
                self._session.chat(
                    self._agent, user_id, text,
                    chat_id=chat_id,
                    user_name=message.sender.display_name or "",
                    message_id=message.message_id,
                    account=getattr(self.config, "account", "default"),
                ),
            )
        except Exception as exc:
            logger.error("Teams agent failed: %s", type(exc).__name__)
            await self.deliver(chat_id, failure_reply_text(exc), typing=False)
            return
        if not reply:  # the session already answered this message id
            return

        sending = self.fire_message_sending(chat_id, str(reply))
        if sending["cancel"]:
            return
        result = await self.deliver(chat_id, sending["content"], typing=False)
        if result.ok:
            self.fire_message_sent(chat_id, sending["content"], result.message_id or "")
        else:
            logger.error("Teams reply not delivered: %s", result.error)

    # ── Sending ─────────────────────────────────────────────────────

    async def _request_access_token(self, client: Any) -> Dict[str, Any]:
        async with client.post(
            _TOKEN_URL.format(tenant=quote(self._tenant_id, safe="")),
            data={
                "grant_type": "client_credentials",
                "client_id": self._app_id,
                "client_secret": self._token,
                "scope": _SCOPE,
            },
        ) as resp:
            if resp.status != 200:
                raise _HTTPError("Teams access token request", resp)
            return await resp.json(content_type=None)

    async def _get_access_token(self) -> str:
        async with self._access_token_lock:
            if not self._access_token or time.time() >= self._access_token_until:
                data = await self._request_access_token(self._http)
                self._access_token = data["access_token"]
                self._access_token_until = time.time() + int(data["expires_in"]) - _TOKEN_MARGIN
            return self._access_token

    async def _post_activity(self, chat_id: str, activity: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self._service_urls[chat_id].rstrip('/')}/v3/conversations/{quote(chat_id, safe='')}/activities"
        headers = {"Authorization": f"Bearer {await self._get_access_token()}"}
        async with self._http.post(
            url, json=activity, headers=headers, allow_redirects=False
        ) as resp:
            if resp.status == 401:
                self._access_token = ""  # e.g. revoked: the next send asks for a new one
            if resp.status >= 300:
                raise _HTTPError("Teams send", resp)
            try:
                return await resp.json(content_type=None) or {}
            except Exception:  # Teams took the message: an error would send it again
                return {}

    async def send(
        self,
        chat_id: Any,
        content: Union[str, Dict[str, Any]],
        *,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        """Send one message to a conversation that has written to the bot."""
        if self._http is None or chat_id not in self._service_urls:
            return SendResult(
                ok=False, chat_id=chat_id, retryable=False,
                error="Teams can only answer a conversation that wrote first",
                error_kind=SendErrorKind.TARGET_NOT_FOUND,
            )
        text = content if isinstance(content, str) else str(content.get("text", ""))
        try:
            data = await self._post_activity(
                chat_id, {"type": "message", "text": text, "textFormat": "markdown"}
            )
        except Exception as exc:
            result = self.classify_error(exc)
            result.chat_id = chat_id
            result.retry_after = server_retry_after(exc)
            return result
        message_id = data.get("id")
        return SendResult(
            chat_id=chat_id, message_id=message_id, message_ids=[message_id] if message_id else []
        )

    async def send_typing(self, chat_id: Any) -> None:
        if chat_id in self._service_urls:
            await self._post_activity(chat_id, {"type": "typing"})

    def format_message(self, text: str) -> str:
        """Keep the markdown, which Teams renders; the default strips it."""
        return text

    async def get_chat_info(self, chat_id: Any) -> Dict[str, Any]:
        return {"id": chat_id}
