"""The repo's safety gate as tests: the server loads, the tool set is the documented
one, and docs/TOOLS.md is what the generator produces from server.py."""

import asyncio
import inspect
import pathlib
import re
import subprocess
import sys
import tomllib

import pytest

import server

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Bump together with the tool count in README.md and docs/CONTRIBUTING.md.
EXPECTED_TOOLS = 131
# An MCP client cuts a tool description longer than this, so its end is never read.
DESCRIPTION_LIMIT = 2048


def _tools():
    return asyncio.run(server.mcp.list_tools())


def test_tool_count():
    assert len(_tools()) == EXPECTED_TOOLS


def test_tool_names_are_unique():
    names = [t.name for t in _tools()]
    assert len(names) == len(set(names))


def test_every_tool_has_a_description():
    assert [t.name for t in _tools() if not (t.description or "").strip()] == []


def test_no_description_over_the_client_limit():
    over = {t.name: len(t.description or "") for t in _tools()
            if len(t.description or "") > DESCRIPTION_LIMIT}
    assert over == {}


def test_descriptions_are_dedented():
    # Before Python 3.13 a docstring keeps its source indentation; the server strips it
    # at registration so the description is the same text on every version.
    assert [t.name for t in _tools() if t.description != inspect.cleandoc(t.description)] == []


def _registered(register):
    """What a fresh server holds after `register(mcp)` has added tools to it."""
    mcp = server._DedentingMCP("test")
    register(mcp)
    return {t.name: t.description for t in asyncio.run(mcp.list_tools())}


def test_an_explicit_description_is_kept_as_given():
    def register(mcp):
        @mcp.tool(description="  given  ")
        async def described() -> str:
            """Ignored.

            Indented.
            """
            return ""

    assert _registered(register) == {"described": "  given  "}


def test_a_tool_without_a_docstring_still_registers():
    def register(mcp):
        @mcp.tool()
        async def bare() -> str:
            return ""

    assert _registered(register) == {"bare": ""}


def test_decorator_without_parentheses_is_still_refused():
    with pytest.raises(TypeError):
        @server.mcp.tool
        async def wrong() -> str:
            return ""


def test_tools_md_matches_the_generator(tmp_path):
    extracted = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "extract_tools.py"), str(ROOT / "server.py")],
        capture_output=True, text=True, check=True)
    tools_json = tmp_path / "tools.json"
    tools_json.write_text(extracted.stdout, encoding="utf-8")
    generated = tmp_path / "TOOLS.md"
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_tools_md.py"), str(tools_json), str(generated)],
        capture_output=True, text=True, check=True)

    def lines(path: pathlib.Path) -> list[str]:
        return path.read_text(encoding="utf-8").splitlines()

    assert lines(generated) == lines(ROOT / "docs" / "TOOLS.md"), \
        "docs/TOOLS.md is stale: regenerate it (docs/CONTRIBUTING.md, Development & test workflow)"


def test_the_server_names_its_own_version():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert server.mcp._mcp_server.create_initialization_options().server_version == \
        project["version"]


def test_no_tool_text_names_a_ticket_a_gap_or_a_pull_request():
    internal = re.compile(r"\b(BDV|TEST|GAP)-\d+|\bPR #\d+|\bcommit [0-9a-f]{7}|HANDOFF")
    found = {t.name: internal.findall(t.description or "") for t in _tools()
             if internal.search(t.description or "")}
    assert found == {}
    assert internal.search((ROOT / "docs" / "TOOLS.md").read_text(encoding="utf-8")) is None
