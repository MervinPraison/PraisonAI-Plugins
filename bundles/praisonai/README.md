# PraisonAI Plugin Bundle

A lightweight, cross-ecosystem plugin bundle exposing **PraisonAI** multi-agent orchestration, YAML workflows, RAG knowledge queries, guardrails, and web search over standard MCP (`praisonai-mcp`).

Works with **OpenClaw / ClawHub**, **Claude Code**, **Cursor**, and **Codex** from one static bundle — no duplicate runtime code.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) (for `uvx`, used by `.mcp.json`) or `pip install praisonai-mcp`
- An LLM provider key in your environment (e.g. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`) for model-backed tools

## Install

### OpenClaw (ClawHub)
```bash
openclaw plugins install clawhub:mervinpraison/praisonai
```

> **Sandboxed OpenClaw note:** If `tools.sandbox.mode` is enabled (`"all"` or `"non-main"`), include `"bundle-mcp"` in `tools.sandbox.tools` to expose bundle MCP tools inside sandboxed turns.

### Local / Claude Code / Cursor / Codex
Install directly from this directory:
```bash
openclaw plugins install ./bundles/praisonai
```
Or point your editor at `praisonai-mcp` automatically with:
```bash
pip install praisonai-mcp
praisonai connect
```

## Included Tools (Curated 6-Tool Scope)

To avoid context bloat, `.mcp.json` scopes `praisonai-mcp` via `--tools` to six high-signal tools:
- `praisonai.agent.run` — Run a task with a PraisonAI assistant
- `praisonai.workflow.run` — Execute an inline YAML multi-agent workflow
- `praisonai.workflow.run_file` — Execute a YAML workflow file
- `praisonai.rag.query` — Query a PraisonAI RAG knowledge base
- `praisonai.guardrails.check` — Check text against a guardrail policy
- `praisonai.search` — Web search

## Links

- Docs: https://docs.praison.ai
- Source: https://github.com/MervinPraison/PraisonAI
- License: MIT
