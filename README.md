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
| `praisonai.sandbox` | Optional sandbox backends | `capsule`, `boxd`, `kosa8` |

Some backends ship as their own package and register the same group. **kosa8** runs code in a [kosa8 Cloud](https://kosa8.com/) microVM with internet access disabled by default. Install `praisonai-plugins[kosa8]`, set `KOSA8_API_KEY`, and use `SandboxConfig(sandbox_type="kosa8")`. With the full PraisonAI installation, you can also use `tools_run_on="kosa8"`.

**boxd** runs Python and bash in a [boxd](https://boxd.sh?ref=PraisonAI-Plugins) machine, a full Ubuntu VM: `pip install "praisonai-plugins[boxd]"`, set `BOXD_API_KEY` (and `BOXD_ORG` or `BOXD_REGION` if you need them), then use `SandboxConfig(sandbox_type="boxd")` or `tools_run_on="boxd"`. Each sandbox is one isolated machine, deleted by `stop()`. The machine can't reach the internet unless `ResourceLimits.network_enabled` is True.

---

## External Plugin Bundles (ClawHub / OpenClaw, Claude Code, Cursor, Codex)

Cross-ecosystem MCP + Skill bundles live under [`bundles/`](bundles/) (static manifests only — no separate Python package).

- **[`bundles/praisonai/`](bundles/praisonai/README.md)** — Official `praisonai` ClawHub bundle exposing a curated 6-tool `praisonai-mcp` surface (`openclaw plugins install clawhub:praisonai`). Includes the full maintainer runbook for updating, validating, publishing, and recovering ClawHub releases.

---

## The PraisonAI Protocol Philosophy

Built with developers in mind, PraisonAI's architectural design features:
- **Zero Overhead**: The underlying Core SDK limits itself to hooks and standard Dataclass instances. Lazy-imports mean plugin hooks effectively run with near-zero performance cost.
- **Safe Multi-Agent Design**: Plugins don't hold shared state. If you orchestrate `AgentFlow()` loops, these plugins safely execute globally without thread-locking context bugs.
- **Protocol Extensibility**: You're never boxed in. Whether it's the `MemoryProtocol`, `ToolProtocol`, or native events (`before_agent`, `after_llm`), the Plugin abstraction matches any scenario you face in building robust GenAI apps.
