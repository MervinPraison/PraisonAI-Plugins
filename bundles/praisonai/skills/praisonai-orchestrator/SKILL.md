---
name: praisonai-orchestrator
description: Delegate multi-agent tasks, YAML workflows, RAG knowledge queries, guardrail checks, and web searches to PraisonAI via MCP. Use when a task benefits from structured multi-agent orchestration, reusable YAML pipelines, or PraisonAI knowledge/guardrail tools.
---

# PraisonAI Orchestrator

This bundle connects the `praisonai` MCP server (`praisonai-mcp`) with a focused, low-token set of six tools so you can delegate specialized work without bloating context.

## When to Use Each Tool

| Tool | Use when |
|---|---|
| `praisonai.agent.run` | Delegating a focused subtask to a PraisonAI assistant |
| `praisonai.workflow.run` | Running an inline YAML multi-agent workflow (sequential, parallel, route, or loop) |
| `praisonai.workflow.run_file` | Executing an existing PraisonAI YAML workflow file from disk |
| `praisonai.rag.query` | Querying a configured PraisonAI RAG knowledge base |
| `praisonai.guardrails.check` | Validating text or agent output against a PraisonAI guardrail policy |
| `praisonai.search` | Running a quick web search via PraisonAI's search tool |

## Best Practices

1. Prefer `praisonai.workflow.run_file` when the workspace already contains a PraisonAI YAML workflow (`agents.yaml` / `workflow.yaml`).
2. Keep inline workflows in `praisonai.workflow.run` concise and deterministic.
3. Ensure an LLM provider API key (e.g. `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or `GEMINI_API_KEY`) is present in the environment for model-backed tools.
4. For the full set of PraisonAI MCP tools or a local project's custom `agents.yaml`, run `praisonai connect` or start `praisonai-mcp serve --agents agents.yaml`.
