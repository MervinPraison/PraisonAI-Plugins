"""Tests for the Microsoft Teams channel. No network: tokens are signed with a
generated key, and the Microsoft endpoints are replaced by ``FakeMicrosoft``."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from importlib.metadata import entry_points

import jwt
import pytest
from aiohttp.test_utils import TestClient, TestServer
from aiohttp import web
from cryptography.hazmat.primitives.asymmetric import rsa
from praisonai_bot.bots import _unknown_user
from praisonai_bot.gateway.pairing import PairingStore
from praisonaiagents.bots import BotConfig, SendErrorKind

from praisonai_plugins.channels import teams
from praisonai_plugins.channels.teams import TeamsBot

APP_ID = "app-id"
TENANT = "tenant-id"
SECRET = "client-secret-value"
ACCESS_TOKEN = "access-token-value"
SERVICE_URL = "https://smba.example/emea/"
CHAT = "a:1/x"
BOT_ID = f"28:{APP_ID}"


def _new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid):
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid}


@pytest.fixture(scope="module")
def key():
    return _new_key()


@pytest.fixture(scope="module")
def other_key():
    return _new_key()


class FakeResponse:
    def __init__(self, status=200, data=None, headers=None):
        self.status, self._data, self.headers = status, data, headers or {}

    async def json(self, **_):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakeMicrosoft:
    """Stands in for the aiohttp client and records every call."""

    def __init__(self, keys):
        self.keys = keys
        self.key_requests = 0
        self.token_requests = []
        self.posts = []  # (url, activity, headers), without typing
        self.typing = 0
        self.failures = []  # responses for the next messages
        self.token_status = self.key_status = 200
        self.expires_in = 3600
        self.closed = False

    def get(self, url):
        assert url == "https://login.botframework.com/v1/.well-known/keys"
        self.key_requests += 1
        return FakeResponse(self.key_status, {"keys": self.keys})

    def post(self, url, *, data=None, json=None, headers=None, allow_redirects=True):
        if data is not None:
            self.token_requests.append((url, data))
            return FakeResponse(
                self.token_status, {"access_token": ACCESS_TOKEN, "expires_in": self.expires_in}
            )
        assert not allow_redirects
        if json["type"] == "typing":
            self.typing += 1
            return FakeResponse(data={})
        self.posts.append((url, json, headers))
        if self.failures:
            return self.failures.pop(0)
        return FakeResponse(data={"id": f"sent-{len(self.posts)}"})

    async def close(self):
        self.closed = True

    @property
    def texts(self):
        return [activity["text"] for _, activity, _ in self.posts]


class FakeAgent:
    name = "fake"

    def __init__(self, reply="**hi** there"):
        self.reply = reply
        self.prompts = []
        self.chat_history = []

    def chat(self, prompt, **_):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PRAISONAI_HOME", str(tmp_path / "praisonai"))
    for name in ("TEAMS_CLIENT_SECRET", "TEAMS_APP_ID", "TEAMS_TENANT_ID", "PRAISONAI_WEBHOOK_HOST"):
        monkeypatch.delenv(name, raising=False)
    # The store's default directory is fixed at import, so HOME doesn't move it.
    monkeypatch.setattr(
        _unknown_user, "PairingStore", lambda *a, **k: PairingStore(store_dir=str(tmp_path / "pairing")),
    )


@pytest.fixture
def microsoft(key):
    return FakeMicrosoft([_jwk(key, "k1")])


@pytest.fixture
def agent():
    return FakeAgent()


@pytest.fixture
def make_bot(microsoft, agent):
    def make(**config):
        config.setdefault("unknown_user_policy", "allow")
        bot = TeamsBot(
            token=SECRET, agent=agent, config=BotConfig(**config), app_id=APP_ID, tenant_id=TENANT
        )
        bot._http = microsoft
        bot.retry_base_delay = 0
        return bot

    return make


@pytest.fixture
def bot(make_bot):
    return make_bot()


def _claims(**changes):
    now = int(time.time())
    claims = {
        "iss": "https://api.botframework.com", "aud": APP_ID, "nbf": now - 10, "exp": now + 3600,
        "serviceurl": SERVICE_URL, **changes,
    }
    return {name: value for name, value in claims.items() if value is not None}


def _sign(key, *, kid="k1", **changes):
    return jwt.encode(_claims(**changes), key, "RS256", headers={"kid": kid})


def _activity(**changes):
    return {
        "type": "message", "id": "m1", "channelId": "msteams", "serviceUrl": SERVICE_URL,
        "text": "hello bot",
        "from": {"id": "29:sender", "aadObjectId": "aad-1", "name": "Ada"},
        "recipient": {"id": BOT_ID},
        "conversation": {"id": CHAT, "conversationType": "personal", "tenantId": TENANT},
        "channelData": {"tenant": {"id": TENANT}},
        **changes,
    }


async def _post(bot, token, activity=None, *, wait=True, **request):
    """POST to the bot over loopback; with *wait*, let its reply finish."""
    app = web.Application()
    app.router.add_post("/api/messages", bot._handle_webhook)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with TestClient(TestServer(app)) as client:
        response = await client.post(
            "/api/messages", headers=headers,
            **(request or {"json": activity or _activity()}),
        )
        if wait:
            await asyncio.gather(*bot._tasks)
        return response.status


class TestSetup:
    def test_entry_point(self):
        (found,) = [ep for ep in entry_points(group="praisonai.channels") if ep.name == "teams"]
        assert found.value == "praisonai_plugins.channels.teams:TeamsBot"
        from praisonai_bot.bots._registry import resolve_adapter

        assert resolve_adapter("teams") is TeamsBot

    def test_gateway_reads_settings_from_yaml_and_environment(self, monkeypatch):
        from praisonai_bot.bots._config_schema import ChannelConfigSchema

        block = ChannelConfigSchema(token="t", app_id="a")
        with pytest.raises(ValueError, match="tenant_id"):
            block.apply_channel_descriptor(TeamsBot.channel_descriptor)
        monkeypatch.setenv("TEAMS_TENANT_ID", "from-env")
        assert block.apply_channel_descriptor(TeamsBot.channel_descriptor).tenant_id == "from-env"

    def test_auto_enabled_channel_uses_the_secret_as_token(self):
        from praisonai_bot.bots._registry import get_platform_credential_env

        assert get_platform_credential_env("teams") == (
            "TEAMS_CLIENT_SECRET", "TEAMS_APP_ID", "TEAMS_TENANT_ID",
        )

    def test_constructor_accepts_raw_gateway_values(self, monkeypatch):
        monkeypatch.setenv("TEAMS_APP_ID", "env-app")
        bot = TeamsBot(token="t", webhook_port="4000", webhook_path=None, routes={"default": "a"})
        assert (bot._webhook_port, bot._webhook_path, bot._app_id) == (4000, "/api/messages", "env-app")
        assert TeamsBot(webhook_port=None)._webhook_port == 3978

    def test_capabilities_match_the_implementation(self, bot):
        from praisonaiagents.bots import verify_capability_contract

        assert bot.platform == bot.platform_name == "teams"
        assert bot.capabilities.max_message_length == 20000
        assert not verify_capability_contract(bot)

    def test_other_plugins_load_without_the_extra(self):
        code = (
            "import sys\n"
            "for name in ('praisonai_bot', 'jwt', 'aiohttp'): sys.modules[name] = None\n"
            "import praisonai_plugins.channels\n"
            "import praisonai_plugins.hooks.simple_logger\n"
            "import praisonai_plugins.sandbox.boxd\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True, timeout=50)


class TestLifecycle:
    @pytest.mark.parametrize("missing", ["token", "app_id", "tenant_id"])
    async def test_missing_setting(self, monkeypatch, missing):
        monkeypatch.setenv("PRAISONAI_WEBHOOK_HOST", "127.0.0.1")
        settings = {"token": SECRET, "app_id": APP_ID, "tenant_id": TENANT, missing: ""}
        bot = TeamsBot(webhook_port=0, **settings)
        with pytest.raises(ValueError, match=missing):
            await bot.connect()
        assert not bot.is_running

    async def test_unresolved_secret_never_listens_publicly(self):
        bot = TeamsBot(token="${TEAMS_CLIENT_SECRET}", app_id=APP_ID, tenant_id=TENANT, webhook_port=0)
        with pytest.raises(ValueError):
            await bot.connect()
        assert bot._runner is None and bot._http is None

    async def test_missing_extra_names_the_install_command(self, monkeypatch, bot):
        monkeypatch.setitem(sys.modules, "jwt.algorithms", None)
        with pytest.raises(ImportError, match=r"praisonai-plugins\[teams\]"):
            await bot.connect()

    async def test_connect_disconnect_and_reconnect(self, monkeypatch, bot):
        monkeypatch.setenv("PRAISONAI_WEBHOOK_HOST", "127.0.0.1")
        bot._webhook_port, bot._http = 0, None
        for reconnect in (False, True):
            assert await bot.connect(is_reconnect=reconnect)
            client, (host, port) = bot._http, bot._runner.addresses[0][:2]
            assert bot.is_running and host == "127.0.0.1"
            async with client.post(f"http://127.0.0.1:{port}/api/messages", json={}) as resp:
                assert resp.status == 401
            await bot.disconnect()
            await bot.disconnect()
            assert not bot.is_running and client.closed
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", port)

    async def test_stop_while_connecting_releases_the_port(self, monkeypatch, bot, microsoft):
        monkeypatch.setenv("PRAISONAI_WEBHOOK_HOST", "127.0.0.1")
        monkeypatch.setattr(bot, "_new_client", lambda: microsoft)
        bot._webhook_port, bot._http = 0, None
        ports, bind = [], web.TCPSite.start

        async def stopped_during_bind(site):
            await bot.stop()
            await bind(site)
            ports.append(site._server.sockets[0].getsockname()[1])

        monkeypatch.setattr(web.TCPSite, "start", stopped_during_bind)
        await asyncio.wait_for(bot.start(), 10)
        assert not bot.is_running
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", ports[0])

    async def test_a_handler_can_stop_the_bot(self, bot, microsoft, agent, key):
        later = []

        async def handler(_):
            await bot.stop()

        bot.on_message(handler)
        bot.on_message(later.append)
        assert await _post(bot, _sign(key)) == 200
        assert microsoft.closed and not microsoft.posts
        assert not later and not agent.prompts

    async def test_failed_bind_releases_everything(self, monkeypatch, bot, microsoft):
        monkeypatch.setenv("PRAISONAI_WEBHOOK_HOST", "127.0.0.1")
        monkeypatch.setattr(bot, "_new_client", lambda: microsoft)

        async def refuse(_):
            raise OSError("address in use")

        monkeypatch.setattr(web.TCPSite, "start", refuse)
        with pytest.raises(OSError):
            await bot.connect()
        assert microsoft.closed and bot._runner is None and not bot.is_running

    async def test_disconnect_cancels_running_replies(self, bot, microsoft, key):
        async def forever(*_, **__):
            await asyncio.Event().wait()

        bot._session.chat = forever
        # 200 comes back although the agent never finishes.
        assert await _post(bot, _sign(key), wait=False) == 200
        (task,) = bot._tasks
        await bot.disconnect()
        assert task.cancelled() and microsoft.closed and not microsoft.posts

    async def test_probe_requests_a_token_without_a_port(self, monkeypatch, bot, microsoft):
        monkeypatch.setattr(bot, "_new_client", lambda: microsoft)
        result = await bot.probe()
        assert result.ok and len(microsoft.token_requests) == 1
        assert microsoft.closed and bot._runner is None

        microsoft.token_status = 401
        result = await bot.probe()
        assert not result.ok and "401" in result.error and SECRET not in result.error


class TestVerification:
    @pytest.mark.parametrize("changes", [
        {"iss": "https://evil.example"},
        {"iss": None},
        {"aud": "another-app"},
        {"aud": None},
        {"exp": int(time.time()) - 400},
        {"exp": None},
        {"serviceurl": "https://evil.example/"},
        {"serviceurl": None},
        {"kid": "unknown"},
    ], ids=str)
    async def test_bad_claims(self, bot, microsoft, agent, key, changes):
        assert await _post(bot, _sign(key, **changes)) == 401
        assert not agent.prompts and not microsoft.posts

    async def test_wrong_key(self, bot, agent, other_key):
        assert await _post(bot, _sign(other_key)) == 401
        assert not agent.prompts

    @pytest.mark.parametrize("endorsements, status", [
        (["msteams", "skype"], 200), (["webchat", "directline"], 401),
    ])
    async def test_key_must_be_endorsed_for_teams(
        self, bot, microsoft, agent, key, endorsements, status
    ):
        microsoft.keys = [{**_jwk(key, "k1"), "endorsements": endorsements}]
        assert await _post(bot, _sign(key)) == status
        assert bool(agent.prompts) is (status == 200)

    @pytest.mark.parametrize("algorithm", ["none", "HS256", "RS512"])
    async def test_only_rs256(self, bot, agent, key, algorithm):
        signer = {"none": None, "HS256": "x" * 32, "RS512": key}[algorithm]
        token = jwt.encode(_claims(), signer, algorithm, headers={"kid": "k1"})
        assert await _post(bot, token) == 401
        assert not agent.prompts

    @pytest.mark.parametrize("token", [None, "garbage"])
    async def test_rejected_before_the_body_is_parsed(self, bot, token):
        assert await _post(bot, token, data=b"not json") == 401

    async def test_service_url_must_be_https(self, bot, agent, key):
        url = "http://smba.example/"
        assert await _post(bot, _sign(key, serviceurl=url), _activity(serviceUrl=url)) == 401
        assert not agent.prompts

    @pytest.mark.parametrize("body", [b"not json", b"[]", b"[" * 200_000])
    async def test_malformed_body(self, bot, key, body):
        assert await _post(bot, _sign(key), data=body) == 400

    async def test_expiry_leeway(self, bot, microsoft, key):
        assert await _post(bot, _sign(key, exp=int(time.time()) - 200)) == 200
        assert microsoft.posts

    async def test_keys_are_cached_and_refreshed(self, monkeypatch, bot, microsoft, key, other_key):
        for _ in range(2):
            assert await bot._verify(f"Bearer {_sign(key)}")
        assert microsoft.key_requests == 1

        microsoft.keys = [_jwk(other_key, "k2")]  # Microsoft rotates its key
        assert await bot._verify(f"Bearer {_sign(other_key, kid='k2')}")
        assert microsoft.key_requests == 2

        for kid in ("x1", "x2", "x3"):  # made-up ids can't flood Microsoft
            assert await bot._verify(f"Bearer {_sign(key, kid=kid)}") is None
        assert microsoft.key_requests == 3

        monkeypatch.setattr(teams, "_KEYS_TTL", -1)  # the cached set expired
        bot._keys_retry_at = 0
        await bot._verify(f"Bearer {_sign(other_key, kid='k2')}")
        assert microsoft.key_requests == 4

    async def test_key_outage(self, bot, microsoft, key):
        assert await bot._verify(f"Bearer {_sign(key)}")
        microsoft.key_status = 503
        for kid in ("x1", "x2", "x3"):
            assert await bot._verify(f"Bearer {_sign(key, kid=kid)}") is None
        assert microsoft.key_requests == 2
        async with bot._keys_lock:  # a refresh in progress doesn't hold up a known key
            assert await asyncio.wait_for(bot._verify(f"Bearer {_sign(key)}"), 5)

        bot._keys_retry_at = 0  # expired keys are not used, even during an outage
        bot._keys_at -= teams._KEYS_TTL + 1
        assert await bot._verify(f"Bearer {_sign(key)}") is None


class TestReceiving:
    async def test_valid_request_gets_the_agents_reply(self, bot, microsoft, agent, key):
        assert await _post(bot, _sign(key)) == 200
        assert agent.prompts == ["hello bot"]
        ((url, activity, headers),) = microsoft.posts
        assert url == "https://smba.example/emea/v3/conversations/a%3A1%2Fx/activities"
        assert activity == {"type": "message", "text": "**hi** there", "textFormat": "markdown"}
        assert headers == {"Authorization": f"Bearer {ACCESS_TOKEN}"}
        assert microsoft.typing

    async def test_unknown_sender_is_refused(self, make_bot, microsoft, agent, key):
        bot = make_bot(unknown_user_policy="deny")
        assert await _post(bot, _sign(key)) == 200
        assert not agent.prompts and not microsoft.posts

        bot = make_bot(unknown_user_policy="deny", allowed_users=["aad-1"])
        await _post(bot, _sign(key))
        assert microsoft.texts == ["**hi** there"]

    @pytest.mark.parametrize("listed, answered", [("19:team", True), ("19:other", False)])
    async def test_allowed_channels_covers_every_thread(
        self, make_bot, microsoft, key, listed, answered
    ):
        bot = make_bot(allowed_channels=[listed], group_policy="respond_all")
        thread = {"id": "19:team;messageid=17", "conversationType": "channel", "tenantId": TENANT}
        assert await _post(bot, _sign(key), _activity(conversation=thread)) == 200
        assert bool(microsoft.posts) is answered

    async def test_duplicate_activity(self, bot, microsoft, key):
        handled = []
        bot.on_message(lambda message: handled.append(message.message_id))
        for _ in range(2):
            assert await _post(bot, _sign(key)) == 200
        assert handled == ["m1"] and len(microsoft.posts) == 1

    async def test_duplicate_after_a_restart(self, make_bot, microsoft, key):
        for _ in range(2):  # only the session's journal remembers the first one
            assert await _post(make_bot(), _sign(key)) == 200
        assert len(microsoft.posts) == 1

    def test_ids_are_remembered_per_conversation(self, bot):
        assert bot._to_message(_activity())
        assert bot._to_message(_activity(conversation={"id": "other", "tenantId": TENANT}))
        for number in range(1000):
            bot._to_message(_activity(id=f"n{number}"))
        assert len(bot._seen._seen) == 1000

    @pytest.mark.parametrize("changes", [
        {"type": "conversationUpdate"},
        {"channelId": "directline"},
        {"channelData": {"tenant": {"id": "other"}}},
        {"channelData": {}, "conversation": {"id": CHAT}},
        {"text": None},
        {"id": None},
    ], ids=str)
    async def test_ignored_activity(self, bot, microsoft, agent, key, changes):
        assert await _post(bot, _sign(key), _activity(**changes)) == 200
        assert not agent.prompts and not microsoft.posts

    def test_message_fields(self, bot):
        message = bot._to_message(_activity())
        assert (message.sender.user_id, message.channel.channel_id) == ("aad-1", CHAT)
        assert message.channel.channel_type == "dm"

        message = bot._to_message(_activity(
            id="m2", **{"from": {"id": "29:sender"}},
            conversation={"id": CHAT, "conversationType": "channel", "tenantId": TENANT.upper()},
            channelData={},
        ))
        assert (message.sender.user_id, message.channel.channel_type) == ("29:sender", "group")

    async def test_group_message(self, bot, microsoft, agent, key):
        group = {"id": "19:g", "conversationType": "groupChat", "tenantId": TENANT}
        assert await _post(bot, _sign(key), _activity(conversation=group)) == 200
        assert not agent.prompts  # group_policy defaults to mention_only

        mentions = [
            {"type": "mention", "mentioned": {"id": BOT_ID}, "text": "<at>Bot</at>"},
            {"type": "mention", "mentioned": {"id": "29:bob"}, "text": "<at>Bob</at>"},
        ]
        await _post(bot, _sign(key), _activity(
            id="m2", conversation=group, entities=mentions, text="<at>Bot</at> greet <at>Bob</at>",
        ))
        assert agent.prompts == ["greet <at>Bob</at>"]
        assert len(microsoft.posts) == 1

    async def test_steps_run_in_order(self, monkeypatch, bot, microsoft, key):
        steps = []

        def received(message):
            steps.append("received")
            return {"content": "rewritten", "drop": False}

        def sending(chat_id, content, reply_to=None):
            steps.append("sending")
            return {"content": content.upper(), "cancel": False}

        async def chat(agent, user_id, text, **kwargs):
            steps.append(("chat", user_id, text, kwargs["chat_id"], kwargs["message_id"]))
            return "reply"

        def broken(_):
            raise RuntimeError("handler")

        async def handler(message):
            steps.append("handler")

        monkeypatch.setattr(bot, "fire_message_received", received)
        monkeypatch.setattr(
            teams, "is_sender_allowed", lambda *args: steps.append(("allowed", *args[1:])) or True
        )
        monkeypatch.setattr(bot._session, "chat", chat)
        monkeypatch.setattr(bot, "fire_message_sending", sending)
        monkeypatch.setattr(bot, "fire_message_sent", lambda *args: steps.append(("sent", *args)))
        bot.on_message(broken)
        bot.on_message(handler)

        await _post(bot, _sign(key))
        assert steps == [
            "received", ("allowed", "aad-1", CHAT), "handler",
            ("chat", "aad-1", "rewritten", CHAT, "m1"), "sending", ("sent", CHAT, "REPLY", "sent-1"),
        ]
        assert microsoft.texts == ["REPLY"]

    async def test_hooks_can_stop_a_message(self, monkeypatch, bot, microsoft, agent, key):
        sent = []
        monkeypatch.setattr(bot, "fire_message_sent", lambda *args: sent.append(args))
        monkeypatch.setattr(bot, "fire_message_sending", lambda *_: {"content": "", "cancel": True})
        await _post(bot, _sign(key))
        assert agent.prompts and not microsoft.posts and not sent

        monkeypatch.setattr(bot, "fire_message_received", lambda _: {"content": "", "drop": True})
        await _post(bot, _sign(key), _activity(id="m2"))
        assert len(agent.prompts) == 1

    async def test_agent_failure_is_reported_and_contained(self, bot, microsoft, agent, key):
        agent.reply = RuntimeError("private detail")
        await _post(bot, _sign(key))
        assert len(microsoft.posts) == 1 and "private detail" not in microsoft.texts[0]

        agent.reply = "fine again"
        await _post(bot, _sign(key), _activity(id="m2"))
        assert microsoft.texts[-1] == "fine again"


class TestSending:
    async def test_long_reply_is_split(self, bot, microsoft, agent, key):
        agent.reply = "x" * 45000
        await _post(bot, _sign(key))
        assert [len(text) for text in microsoft.texts] == [20000, 20000, 5000]

    async def test_access_token_is_cached_until_shortly_before_expiry(self, bot, microsoft):
        bot._service_urls[CHAT] = SERVICE_URL
        assert (await bot.send(CHAT, "one")).message_id == "sent-1"
        await bot.send(CHAT, {"text": "two"})
        ((url, form),) = microsoft.token_requests
        assert url == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
        assert form == {
            "grant_type": "client_credentials", "client_id": APP_ID, "client_secret": SECRET,
            "scope": "https://api.botframework.com/.default",
        }
        assert microsoft.texts == ["one", "two"]

        microsoft.expires_in, bot._access_token = 290, ""
        await bot.send(CHAT, "three")
        await bot.send(CHAT, "four")  # too close to expiry to be used again
        assert len(microsoft.token_requests) == 3

    async def test_unknown_conversation(self, bot, microsoft):
        result = await bot.send_message("never-wrote", "hi")
        assert not result.ok and result.error_kind is SendErrorKind.TARGET_NOT_FOUND
        assert not microsoft.token_requests and not microsoft.posts

    async def test_failures_are_classified(self, monkeypatch, bot, microsoft):
        bot._service_urls[CHAT] = SERVICE_URL
        microsoft.failures = [FakeResponse(503)]
        assert (await bot.deliver(CHAT, "retried")).ok
        assert len(microsoft.posts) == 2

        microsoft.failures = [FakeResponse(403)]
        result = await bot.deliver(CHAT, "refused")
        assert result.error_kind is SendErrorKind.FORBIDDEN and len(microsoft.posts) == 3

        microsoft.failures = [FakeResponse(429, headers={"Retry-After": "7"})]
        assert (await bot.send(CHAT, "slow down")).retry_after == 7

        microsoft.failures = [FakeResponse(302)]
        assert not (await bot.send(CHAT, "redirected")).ok

        count = len(microsoft.posts)  # accepted, but the answer is unreadable: no second copy
        microsoft.failures = [FakeResponse(201, ValueError("bad json"))]
        assert (await bot.deliver(CHAT, "accepted")).ok and len(microsoft.posts) == count + 1

        microsoft.failures = [FakeResponse(401)]
        assert not (await bot.send(CHAT, "revoked")).ok
        assert (await bot.send(CHAT, "new token")).ok and len(microsoft.token_requests) == 2

    async def test_failed_delivery_fires_no_sent_hook(self, monkeypatch, bot, microsoft, key):
        sent = []
        monkeypatch.setattr(bot, "fire_message_sent", lambda *args: sent.append(args))
        microsoft.failures = [FakeResponse(403)]
        await _post(bot, _sign(key))
        assert len(microsoft.posts) == 1 and not sent

    async def test_chat_info(self, bot):
        assert await bot.get_chat_info(CHAT) == {"id": CHAT}


async def test_logs_have_no_secrets_or_message_text(bot, microsoft, agent, key, caplog):
    # Only this module's logger: the agent runtime logs under its own.
    caplog.set_level(logging.DEBUG, logger=teams.logger.name)
    bot.on_message(lambda message: 1 / 0)
    token = _sign(key)
    await _post(bot, token)
    await _post(bot, _sign(key, aud="another-app"))
    microsoft.failures = [FakeResponse(403)]
    await _post(bot, token, _activity(id="m2"))
    agent.reply = RuntimeError("hello bot")
    await _post(bot, token, _activity(id="m3"))

    logged = "\n".join(r.getMessage() for r in caplog.records if r.name == teams.logger.name)
    assert "rejected" in logged and "not delivered" in logged and "agent failed" in logged
    for private in (token, SECRET, ACCESS_TOKEN, "hello bot", "hi** there"):
        assert private not in logged
