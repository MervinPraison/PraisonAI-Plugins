# PraisonAI Plugins

PraisonAI Plugins is a foundational repository demonstrating how to extend the standard capabilities of the PraisonAI framework using the official **Plugin Ecosystem**.

Every design decision here revolves around our **Agent-Centric Philosophy**. You simply write standard python functions and register them. PraisonAI's architecture handles dynamically searching and integrating your plugins at startup without complex configuration files strings.

## Features

This repository includes examples and templates covering all **6 Plugin Types** categorized natively by the PraisonAI SDK:

1. **Hooks**: Inject code into agent interactions like tracking API calls, displaying terminal logs, etc. (`simple_logger`, `custom_tracer`)
2. **Tools**: Bundle functional python functions as tools that an agent can call automatically. (`basic_tools`)
3. **Guardrails**: Validate outputs, ensure safety, intercept Prompt Injections, prevent PII escapes. (`pii_guardrail`)
4. **Policies**: Set runtime execution contexts—for example blocking dangerous tool execution unconditionally. (`strict_policy`)
5. **Skills**: Bundle higher-level instructions and techniques to transform how the agent "thinks". (`researcher_skill`)
6. **Integrations**: Effortless connectors to 3rd party APIs, internal databases, or services like Slack, Jira. (`slack_integration`)

---

## 🚀 Quickstart for Non-Developers

### Install

Getting started is designed to be frictionless for both beginners and experts:

```bash
# 1. Clone this package (the plugin repository)
git clone https://github.com/mervinpraison/praisonai-plugins.git
cd praisonai-plugins

# 2. Install the plugins to your global python environment
pip install -e .
```

That's it. **PraisonAI automatically knows you installed these plugins.** No messy config required.

### Testing Agent Flow

By simply checking if the plugins are available, your standard PraisonAI `Agent` acts normally, but now runs with the enhanced logic in your Plugins. For example, your `test_plugins_discovery.py` handles:

```python
from praisonaiagents import Agent

agent = Agent(name="Tester", instructions="Just repeat what I say.")
# This automatically executes all logic defined in plugins: Guardrails, Logging, etc
agent.start("Hello world!")
```

---

## 🛠️ Developer Guide: Building Custom Plugins

The PraisonAI SDK natively implements a powerful **Protocol-Driven plugin system**. 

A Protocol refers to a strict interface specification defining *WHAT* functionality exists without touching *HOW* PraisonAI works internally. Your plugins implement hooks across an Agent's lifecycle without modifying core SDK files!

### 1. Write the Plugin

Inside the `src/praisonai_plugins` folder, you can create a standard python class mimicking this example Guardrail plugin (`pii_guardrail.py`):

```python
from praisonaiagents.plugins.plugin import Plugin, PluginInfo, PluginHook

class PIIGuardrailPlugin(Plugin):
    """A protocol-driven plugin evaluating guardrails."""
    
    @property
    def info(self) -> PluginInfo:
        return PluginInfo(
            name="pii_guardrail",
            version="1.0.0",
            description="Blocks PII in responses.",
            author="PraisonAI",
            hooks=[PluginHook.AFTER_LLM] # Define when this plugin acts!
        )
        
    def after_llm(self, response: str, usage: dict) -> str:
        # Example Logic protecting SSN
        if "social security" in response.lower():
            return "[REDACTED BY GUARDRAIL]"
        return response
```

### 2. Export it via `pyproject.toml`

PraisonAI scans for `[project.entry-points."praisonai.plugins"]` to load classes automatically! In the `pyproject.toml` root file, export it:

```toml
[project.entry-points."praisonai.plugins"]
pii_guardrail = "praisonai_plugins.guardrails.pii_guardrail:PIIGuardrailPlugin"
```

### 3. Reinstall 

```bash
pip install -e .
```

Now, every time *any* agent inside your Python environment receives a response containing "social security", this plugin intercepts it, evaluates it, and scrubs the PII.

---

## Notifications (`notification` hook plugin)

`hooks/notification.py` pings you when an interactive CLI run finishes, errors, or completes a background job. It also handles `on_permission_ask` (approval needed), but `praisonaiagents` does not emit that event as of 1.12.0, so approval pings only start once the SDK does. It only watches; it never approves or denies anything. It does nothing when stderr is not a TTY or when `CI` is set, so headless, piped and gateway runs stay quiet.

| Key | Default | Meaning |
|-----|---------|---------|
| `backend` | `bell` | `bell` (`\a` on stderr) or `os` (`notify-send` / `osascript`, falls back to bell). Custom commands are not supported, because a cloned repo's `.praisonai/config.yaml` could set one. |
| `events` | all | Any of `session_end`, `on_error`, `job_completed`, `on_permission_ask` |
| `min_seconds` | `10` | Runs shorter than this do not notify on finish or job completion. Errors and approval prompts always notify. |

`session_end` is only emitted by the bot/session runtime. For a plain `Agent` or one-shot CLI run, the finish signal is `after_agent`. The SDK only passes that hook to third-party plugins you have granted, so set `plugins.notification.allow_conversation: true` in your user config (`~/.praisonai/config.yaml`; project files cannot grant it) to get finish notifications there. The plugin passes the prompt and response through unchanged. Hooks that your installed SDK version does not have are skipped.

---

## Follow-Through Check-Ins (`follow_through`)

When a bot reply makes a clear, dated promise ("I'll check back tomorrow"), this opt-in plugin schedules one check-in in the same chat. It matches the reply with a regular expression, makes no model call, and never changes the reply.

Conversation hooks need your grant, so nothing happens until you add this to `~/.praisonai/config.yaml`:

```yaml
plugins:
  follow_through:
    enabled: true
    allow_surfaces: [after_agent]
    max_pending: 5   # optional: waiting check-ins allowed per chat
    max_days: 30     # optional: ignore promises further away than this
```

- **Requires** `praisonaiagents` 1.10 or later.
- **Other plugins:** `enabled: true` in a plugin's block makes the blocks an allow-list, so plugins without one are turned off. If you already use `plugins.enabled: true`, leave this line out. If `plugins.enabled` is a list, add `follow_through` to it.
- **Matches:** "I'll" or "I will", then "check back", "check in", "follow up", "get back to you" or "remind you", then "tomorrow", "next week" or "in N minutes/hours/days/weeks" in the same sentence. Only the first match in a reply counts. "Tomorrow" means 24 hours later.
- **Delivery:** the gateway must be running (`praisonai gateway start`) to send check-ins. Each one is a new turn by the gateway's first agent.
- **See or remove them:** `praisonai schedule list` and `praisonai schedule remove <name>`.
- **Overlap:** if your agent also creates its own reminder with the `schedule_add` tool, the chat can get both.

---

## Sandbox Backends (`praisonai.sandbox`)

Optional sandbox backends (e.g. **Capsule** for WebAssembly isolation) live in this repo and register via the **`praisonai.sandbox`** entry-point group — separate from lifecycle hooks (`praisonai.plugins`).

```bash
pip install praisonai-plugins[capsule]
```

```python
from praisonaiagents.sandbox import SandboxManager, SandboxConfig

manager = SandboxManager(SandboxConfig.capsule())
result = manager.run_code("print('hello')", language="python")
```

| Entry point group | Purpose | Example |
|-------------------|---------|---------|
| `praisonai.plugins` | Lifecycle hooks, guardrails, policies | `simple_logger`, `pii_guardrail` |
| `praisonai.sandbox` | Optional sandbox backends | `capsule`, `boxd`, `kosa8`, `smol`, `agent37` |
| `praisonai.channels` | Optional gateway chat channels | `teams` |

Some backends ship as their own package and register the same group. **kosa8** runs code in a [kosa8 Cloud](https://kosa8.com/) microVM with internet access disabled by default. Install `praisonai-plugins[kosa8]`, set `KOSA8_API_KEY`, and use `SandboxConfig(sandbox_type="kosa8")`. With the full PraisonAI installation, you can also use `tools_run_on="kosa8"`.

**boxd** runs Python and bash in a [boxd](https://boxd.sh?ref=PraisonAI-Plugins) machine, a full Ubuntu VM: `pip install "praisonai-plugins[boxd]"`, set `BOXD_API_KEY` (and `BOXD_ORG` or `BOXD_REGION` if you need them), then use `SandboxConfig(sandbox_type="boxd")` or `tools_run_on="boxd"`. Each sandbox is one isolated machine, deleted by `stop()`. The machine can't reach the internet unless `ResourceLimits.network_enabled` is True.

**smol** runs Python, bash and sh in a [smol machine](https://smolmachines.com), a microVM on your own computer: `pip install "praisonai-plugins[smol]"`, then use `SandboxConfig(sandbox_type="smol")`. No key is needed. Each sandbox is one machine from `SandboxConfig.image`, deleted by `stop()`. Its memory and network are set when the machine is created, from `SandboxConfig.resource_limits` (`memory_mb`, and `network_enabled`, off by default). The `limits` passed to a call set only its timeout, and a call that turns the network off on a machine created with it fails without running. `cpu_percent`, `max_processes`, `max_open_files` and `disk_write_mb` are not applied. It does not implement the file methods (`write_file`, `read_file`, `list_files`) or `execute_file`.

**agent37** runs Python, bash and file operations in an [Agent37](https://www.agent37.com) sandbox. It is a separate package that Agent37 maintains: `pip install praisonai-agent37`, set `AGENT37_API_KEY`, then use `SandboxConfig(sandbox_type="agent37")` or `tools_run_on="agent37"`. Both work with that install alone; you do not need the full PraisonAI installation. `stop()` deletes the sandbox and its files. If the program crashes first, the sandbox sleeps after 15 idle minutes and is deleted 24 hours later. Internet access is off by default; set `ResourceLimits(network_enabled=True)` to turn it on. Some settings are not enforced: the default `blocked_*` lists and `allow_subprocess=False` only log a warning, while `allowed_commands`, `allowed_paths` and your own `blocked_*` entries raise an error ([full list](https://github.com/agentrohit37/praisonai-agent37#limits)).

---

## Chat Channels (`praisonai.channels`)

### Microsoft Teams

Lets a PraisonAI gateway answer Teams messages through an [Azure Bot](https://learn.microsoft.com/azure/bot-service/).

```bash
pip install "praisonai-plugins[teams]"
```

**Azure Bot settings**

| Setting | Value |
|---------|-------|
| Type of App | Single Tenant |
| Configuration → Messaging endpoint | `https://<your-public-host>/api/messages`, forwarded to port 3978 of the gateway |
| Configuration → Microsoft App ID | `app_id` / `TEAMS_APP_ID` |
| Configuration → App Tenant ID | `tenant_id` / `TEAMS_TENANT_ID` |
| App registration → Certificates & secrets → client secret **value** | `token` / `TEAMS_CLIENT_SECRET` |
| Channels | Add Microsoft Teams |

Then install a Teams app whose manifest lists the same App ID as its bot.

**`gateway.yaml`**

```yaml
agents:
  assistant:
    instructions: "You are a helpful assistant."
    model: gpt-4o-mini

channels:
  teams:
    token: ${TEAMS_CLIENT_SECRET}
    app_id: ${TEAMS_APP_ID}
    tenant_id: ${TEAMS_TENANT_ID}
    webhook_port: 3978              # optional
    webhook_path: /api/messages     # optional
    allowed_users:                  # Microsoft Entra object IDs
      - "00000000-0000-0000-0000-000000000000"
    routes:
      default: assistant
```

- Nobody gets an answer until you list them in `allowed_users`. To answer everyone who can message the bot in your tenant, guests included, set `unknown_user_policy: allow` instead.
- With all three environment variables set, the gateway also starts this channel when `gateway.yaml` lists only other channels. Set `auto_enable_from_env: false` at the top level to prevent that.
- If `gateway.yaml` already has a `teams:` channel with your own `adapter:`, give that channel another name before you install this package. The name `teams` now belongs to this adapter, and the gateway does not start when its settings are missing.
- In group chats and channels, the bot answers a message that mentions it or starts with `/` (`group_policy: mention_only`, the default).
- `allowed_channels` takes conversation IDs. For a channel in a team, list its ID (`19:...@thread.tacv2`); every thread in it is then covered.
- The server listens on all interfaces. Set `PRAISONAI_WEBHOOK_HOST=127.0.0.1` if a proxy or tunnel runs on the same machine.
- Text only: files, cards, message edits, chat commands such as `/new`, and messages to a chat that hasn't written first are not supported. After a restart, the bot can send to a chat again once that chat writes.

---

## Gateway Plugins

Both plugins are installed with this package. They listen to chat turns or messages only after you allow it in `~/.praisonai/config.yaml` (needs `praisonaiagents` 1.10 or newer).

A `plugins:` section in that file switches on every installed plugin. `enabled: [name]` keeps only the plugins you list and turns all others off, so list each one you want to keep.

### `gateway_audit`: a record of what the gateway did

Stores tool calls, tool results, errors and messages in a SQLite file. It stores metadata only, never message text, tool arguments or tool outputs. The error of an undelivered message is kept with secrets masked.

```yaml
plugins:
  gateway_audit:
    allow_surfaces: [message_received, message_sent, message_undelivered]
```

Without `allow_surfaces` it records tools and errors, but no messages. The gateway reports undelivered messages only when `gateway.yaml` sets it, which also sends the chat a short notice:

```yaml
gateway:
  notify_on_undelivered: true
```

| Environment variable | Default |
|----------------------|---------|
| `PRAISONAI_AUDIT_DB` | `~/.praisonai/gateway_audit.db` |
| `PRAISONAI_AUDIT_RETENTION_DAYS` | `30` |

```python
from praisonai_plugins.observability.gateway_audit import GatewayAuditPlugin

for event in GatewayAuditPlugin().query(kind="message_undelivered", limit=20):
    print(event["ts"], event["detail"])
```

### `feedback_reflection`: learn from a thumbs-down

When a user reacts to a bot chat with 👎 or ❌, their next turn in that chat gets one short note that asks the agent to reconsider.

```yaml
plugins:
  feedback_reflection:
    allow_surfaces: [before_agent, after_agent]
    cooldown_seconds: 300   # optional, the default
```

Only the Discord adapter sends reactions today, and only when its channel sets `events: [reactions]`. Do not combine it with another plugin that rewrites prompts; the limits are listed at the top of [`feedback_reflection.py`](src/praisonai_plugins/hooks/feedback_reflection.py).

---

## External Plugin Bundles (ClawHub / OpenClaw, Claude Code, Cursor, Codex)

Cross-ecosystem MCP + Skill bundles live under [`bundles/`](bundles/) (static manifests only — no separate Python package).

- **[`bundles/praisonai/`](bundles/praisonai/README.md)** — Official `praisonai` ClawHub bundle exposing a curated 6-tool `praisonai-mcp` surface (`openclaw plugins install clawhub:praisonai`). Includes the full maintainer runbook for updating, validating, publishing, and recovering ClawHub releases.

---

## Community Compute Providers (`praisonai.compute`)

Third-party `ComputeProviderProtocol` backends maintained outside this repository and not audited by PraisonAI:

- **[`praisonai-chronovm`](https://pypi.org/project/praisonai-chronovm/)** ([source](https://github.com/apenugon/chronovm/tree/main/packages/praisonai-chronovm)): third-party, unaudited community `ComputeProviderProtocol` backend (`praisonai.compute` entry point, `chronovm = "praisonai_chronovm:ChronoVMComputeProvider"`) for ChronoVM hosted Linux KVM microVMs. Install with `pip install praisonai-chronovm` and set `CHRONOVM_API_KEY` (optional `CHRONOVM_BASE_URL`). Provisioned microVMs allow unrestricted outbound internet access by default (metadata/SSRF and SMTP/mining ports are blocked at egress, while general public HTTPS egress is open). Honors `image`, `cpu`, `memory_mb`, `env`, `auto_shutdown`, and `idle_timeout_s`; ignores `gpu`, `packages`, `networking`, and extended `ComputeConfig` fields such as `setup`, `working_dir`, and `mount_paths`.

---

## The PraisonAI Protocol Philosophy

Built with developers in mind, PraisonAI's architectural design features:
- **Zero Overhead**: The underlying Core SDK limits itself to hooks and standard Dataclass instances. Lazy-imports mean plugin hooks effectively run with near-zero performance cost.
- **Safe Multi-Agent Design**: Plugins don't hold shared state. If you orchestrate `AgentFlow()` loops, these plugins safely execute globally without thread-locking context bugs.
- **Protocol Extensibility**: You're never boxed in. Whether it's the `MemoryProtocol`, `ToolProtocol`, or native events (`before_agent`, `after_llm`), the Plugin abstraction matches any scenario you face in building robust GenAI apps.
