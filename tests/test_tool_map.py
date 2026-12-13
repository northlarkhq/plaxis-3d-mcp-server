"""docs/tool-map.md lists every tool once, with a test that exists."""

import re
from pathlib import Path

import anyio

ROOT = Path(__file__).resolve().parents[1]


def rows():
    out = []
    for line in (ROOT / "docs" / "tool-map.md").read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and cells[0] in ("input", "output", "both"):
            out.append(cells)
    return out


def test_every_tool_is_mapped_once_with_a_real_test(mcp_server):
    server, _ = mcp_server()
    tools = sorted(tool.name for tool in anyio.run(server.list_tools))
    assert sorted(r[1] for r in rows()) == tools
    tests = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        tests |= set(re.findall(r"^def (test_\w+)", path.read_text(encoding="utf-8"), re.M))
    for _, tool, _, _, test in rows():
        assert test in tests, (tool, test)


def test_tool_count_stays_in_budget(mcp_server):
    server, _ = mcp_server()
    assert len(anyio.run(server.list_tools)) <= 45
