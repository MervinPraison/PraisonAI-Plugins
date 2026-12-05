"""Validation tests for the cross-ecosystem PraisonAI plugin bundle."""

from __future__ import annotations

import json
from pathlib import Path

BUNDLE_DIR = Path(__file__).resolve().parents[1] / "bundles" / "praisonai"


def test_plugin_manifest_is_valid():
    manifest_path = BUNDLE_DIR / ".claude-plugin" / "plugin.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "praisonai"
    assert manifest["version"]
    assert manifest["description"]
    assert manifest["license"] == "MIT"


def test_mcp_config_uses_curated_tool_scope():
    mcp_path = BUNDLE_DIR / ".mcp.json"
    assert mcp_path.is_file()
    data = json.loads(mcp_path.read_text(encoding="utf-8"))
    server = data["mcpServers"]["praisonai"]
    assert server["command"] == "uvx"
    args = server["args"]
    assert "praisonai-mcp" in args
    assert "serve" in args
    assert "--tools" in args
    tools_value = args[args.index("--tools") + 1]
    tools = [t.strip() for t in tools_value.split(",") if t.strip()]
    assert 4 <= len(tools) <= 10
    assert "praisonai.workflow.run" in tools
    assert "praisonai.agent.run" in tools


def test_orchestrator_skill_has_frontmatter():
    skill_path = BUNDLE_DIR / "skills" / "praisonai-orchestrator" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: praisonai-orchestrator" in text
    assert "description:" in text
