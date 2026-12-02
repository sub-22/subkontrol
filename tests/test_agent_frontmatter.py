"""Agent frontmatter must reference MCP tools by both names they can have.

Loaded from the project .mcp.json (plugin dev): mcp__morai-<server>__<tool>
Installed as the morai plugin:                 mcp__plugin_morai_morai-<server>__<tool>
"""

import re
from pathlib import Path

import pytest

AGENTS = sorted((Path(__file__).resolve().parent.parent / "agents").glob("*.md"))


def _tools(path: Path) -> list[str]:
    m = re.search(r"\A---\n(.*?)\n---", path.read_text(encoding="utf-8"), re.S)
    line = re.search(r"^tools:\s*(.*)$", m.group(1), re.M) if m else None
    return [t.strip() for t in line.group(1).split(",")] if line else []


@pytest.mark.parametrize("agent", AGENTS, ids=lambda p: p.stem)
def test_mcp_tools_declared_in_both_namespaces(agent):
    tools = set(_tools(agent))
    for tool in tools:
        if tool.startswith("mcp__morai-"):
            assert "mcp__plugin_morai_" + tool[len("mcp__") :] in tools, tool
        elif tool.startswith("mcp__plugin_morai_"):
            assert "mcp__" + tool[len("mcp__plugin_morai_") :] in tools, tool
