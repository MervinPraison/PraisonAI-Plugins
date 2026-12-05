# PraisonAI Plugin Bundle

A lightweight, cross-ecosystem plugin bundle exposing **PraisonAI** multi-agent orchestration, YAML workflows, RAG knowledge queries, guardrails, and web search over standard MCP (`praisonai-mcp`).

Works with **OpenClaw / ClawHub**, **Claude Code**, **Cursor**, and **Codex** from one static bundle — no duplicate runtime code.

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/) (for `uvx`, used by `.mcp.json`) or `pip install praisonai-mcp`
- An LLM provider key in your environment (e.g. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`) for model-backed tools

## Install

### OpenClaw (ClawHub)
```bash
openclaw plugins install clawhub:praisonai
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

- ClawHub listing: https://clawhub.ai/MervinPraison/plugins/praisonai
- Docs: https://docs.praison.ai
- Source: https://github.com/MervinPraison/PraisonAI
- License: MIT

---

## Maintainer Runbook (ClawHub Publishing & Updates)

This bundle is published as a static **`bundle-plugin`** (not a Python package, and not a TypeScript `code-plugin`). All runtime execution delegates to `praisonai-mcp` via `uvx`.

### Registry Coordinates

| Field | Value |
|---|---|
| Registry | https://clawhub.ai/plugins |
| Owner handle | `@MervinPraison` |
| Package name | `praisonai` |
| Package ID | `rn7310ra2pwxkz1rzk35qpv51n8kb6v6` |
| Family / format | `--family bundle-plugin --bundle-format claude` |
| Source subpath | `github:MervinPraison/PraisonAI-Plugins@main:bundles/praisonai` |

### How to Update & Publish a New Version

1. **Edit bundle files** under `bundles/praisonai/`:
   - `.claude-plugin/plugin.json` — **bump `"version"`** (semver, e.g. `0.1.1`)
   - `.mcp.json` — keep `--tools` curated (~4–10 high-signal tools; never drop `--tools`, otherwise `praisonai-mcp` exposes 85 tools and bloats host context)
   - `skills/praisonai-orchestrator/SKILL.md` — update tool guidance if tools changed
2. **Validate locally before opening a PR:**
   ```bash
   # Unit tests (manifest, curated tool scope, SKILL.md frontmatter)
   pytest -q tests/test_praisonai_bundle.py

   # Dry-run ClawHub packaging
   npx --yes clawhub@latest package publish ./bundles/praisonai \
     --family bundle-plugin \
     --name praisonai \
     --display-name "PraisonAI" \
     --version <NEW_VERSION> \
     --bundle-format claude \
     --dry-run --json
   ```
   *(Note: `openclaw plugins validate` and `clawhub package validate` expect a JS `code-plugin` with `package.json`; use `clawhub package publish --dry-run` + `pytest` for `bundle-plugin` validation.)*
3. **Merge PR to `main` and pull locally** so ClawHub records the exact `main` commit SHA:
   ```bash
   git checkout main && git pull --ff-only origin main
   ```
4. **Authenticate (if session expired) and publish:**
   ```bash
   npx --yes clawhub@latest whoami || npx --yes clawhub@latest login

   npx --yes clawhub@latest package publish ./bundles/praisonai \
     --family bundle-plugin \
     --name praisonai \
     --display-name "PraisonAI" \
     --version <NEW_VERSION> \
     --bundle-format claude \
     --changelog "<short summary of changes>" \
     --json
   ```
   *(Tip: prefer `--json` over interactive `--wait` in automated/non-TTY shells so the command returns immediately with `releaseId` and `attemptId`.)*
5. **Verify scan & publication status:**
   ```bash
   npx --yes clawhub@latest package moderation-status praisonai --json
   npx --yes clawhub@latest package publication praisonai --version <NEW_VERSION> --json
   npx --yes clawhub@latest package inspect praisonai
   ```
   New releases start in `scanStatus: "pending"` until ClawHub's automatic security scan completes and flips them live.

### Fixing or Recovering a Release

- **Failed security/staging attempt:** Re-run checks with the `attemptId` returned at publish time:
  ```bash
  npx --yes clawhub@latest package recover <attempt-id>
  ```
- **Ship a fix:** Bump patch version in `.claude-plugin/plugin.json` (e.g. `0.1.0` → `0.1.1`), merge to `main`, and publish the new version.
- **Withdraw a broken version:**
  ```bash
  npx --yes clawhub@latest package delete praisonai --version <BAD_VERSION>
  ```
- **If `praisonai-mcp` behavior changed** (tools, flags, OAuth): release `praisonai-mcp` to PyPI first — users running `uvx --from praisonai-mcp ...` pick it up automatically without needing a bundle re-publish unless `.mcp.json` or `SKILL.md` changed.
