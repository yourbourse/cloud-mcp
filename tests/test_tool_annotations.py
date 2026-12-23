"""What every tool tells a client beside its description: a title and what it can change.

A client lists a server's tools and sets their approval by the MCP tool annotations. Claude
Desktop's own texts (7.x, read on 2026-11-25) name three groups with one permission each: a
tool the server marks read-only, a tool with annotations but without that mark, and a tool
with none. So every tool carries a title - the label a person reads in that list and in the
approval prompt - and one of the three constants of server.py, and a tool that can write is
never marked read-only.
"""

import ast
import asyncio
import inspect
import pathlib
import re

import pytest

import server
from test_files_dir import FILE_ARG

# A label, not a sentence: it has to fit a row of the client's list of tools.
TITLE_LIMIT = 70

# The first word(s) of a title: the part of the Cloud the tool works on. Tools of one area
# read as one block in a list sorted by title. A new area joins this set.
AREAS = {
    "Help", "Bridges", "Floating leverage", "Coverage plugin", "FIX sessions",
    "FIX session sets", "Liquidity providers", "LP FIX sessions", "Liquidity pools",
    "Liquidity Finder", "Matching engines", "Components", "Operations", "Symbols", "Reports",
    "Access", "Cloud API",
}

CONSTANTS = {"_READ_ONLY", "_CLOUD_WRITE", "_FILE_WRITE"}
READ_NAME = re.compile(r"^(get|search|find)_")

# Named as a read, and not one: why.
NOT_READ_ONLY = {
    "get_coverage_plugins": "save_token_to writes the plugin's token to a file",
    "get_floating_leverage_plugin_details": "save_token_to writes the plugin's token to a file",
}

# The helpers only a write uses. _post and _post_status are left out: the Cloud takes its
# queries by POST too.
CLOUD_WRITE_HELPERS = {"_put", "_put_status", "_delete", "_delete_status", "_post_file"}
FILE_WRITE_HELPERS = {"_save_signed_url"}


def _tools():
    return asyncio.run(server.mcp.list_tools())


def _functions() -> dict[str, ast.AST]:
    tree = ast.parse(pathlib.Path(server.__file__).read_text(encoding="utf-8"))
    return {node.name: node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


FUNCTIONS = _functions()


def _decorator(name: str) -> dict[str, ast.AST]:
    """The keyword arguments of a tool's @mcp.tool(...)."""
    for decorator in FUNCTIONS[name].decorator_list:
        if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "tool"):
            return {keyword.arg: keyword.value for keyword in decorator.keywords}
    return {}


def _constant(name: str) -> str:
    """The annotation constant a tool is registered with, by its name in server.py."""
    value = _decorator(name).get("annotations")
    return value.id if isinstance(value, ast.Name) else ""


def _reaches(name: str, seen: set[str] | None = None) -> set[str]:
    """Every name a function uses, through the module's functions it uses in turn."""
    seen = set() if seen is None else seen
    if name in seen or name not in FUNCTIONS:
        return set()
    seen.add(name)
    used = {node.id for node in ast.walk(FUNCTIONS[name]) if isinstance(node, ast.Name)}
    for other in sorted(used):
        used |= _reaches(other, seen)
    return used


def _file_arguments(name: str) -> list[str]:
    return [arg for arg in inspect.signature(getattr(server, name)).parameters
            if FILE_ARG.search(arg)]


NAMES = sorted(tool.name for tool in _tools())


def test_every_tool_has_a_title():
    assert [tool.name for tool in _tools() if not (tool.title or "").strip()] == []


def test_a_title_is_a_short_label():
    assert {tool.name: tool.title for tool in _tools()
            if len(tool.title) > TITLE_LIMIT or "\n" in tool.title
            or tool.title.endswith(".") or tool.title != tool.title.strip()} == {}


def test_a_title_starts_with_its_area():
    # "<Area>: <what the tool does>"
    assert {tool.name: tool.title for tool in _tools()
            if tool.title.partition(": ")[0] not in AREAS
            or not tool.title.partition(": ")[2]} == {}


def test_no_two_tools_share_a_title():
    titles = [tool.title for tool in _tools()]
    assert sorted({title for title in titles if titles.count(title) > 1}) == []


def test_every_tool_says_what_it_can_change():
    # Read-only, or not read-only with destructiveHint stated: no tool leaves a client to
    # the defaults.
    unclear = []
    for tool in _tools():
        hints = tool.annotations
        if hints is None or not (
                hints.readOnlyHint is True
                or (hints.readOnlyHint is False and hints.destructiveHint is not None)):
            unclear.append(tool.name)
    assert unclear == []


def test_a_client_receives_the_title_and_the_hints():
    sent = {tool.name: tool.model_dump(by_alias=True, exclude_none=True) for tool in _tools()}
    assert sent["get_bridges"]["title"] == "Bridges: list the MT4 bridges and MT5 gateways"
    assert sent["get_bridges"]["annotations"] == {"readOnlyHint": True}
    assert sent["apply_bridge_profile"]["annotations"] == {"readOnlyHint": False,
                                                           "destructiveHint": True}


@pytest.mark.parametrize("name", NAMES)
def test_every_tool_is_registered_with_a_title_and_one_of_the_constants(name):
    keywords = _decorator(name)
    title = keywords.get("title")
    assert isinstance(title, ast.Constant) and isinstance(title.value, str), (
        f"{name}: write the title in the decorator - @mcp.tool(title=\"<Area>: ...\", "
        "annotations=_READ_ONLY | _CLOUD_WRITE | _FILE_WRITE)")
    assert _constant(name) in CONSTANTS, (
        f"{name}: annotations= takes _READ_ONLY, _CLOUD_WRITE or _FILE_WRITE "
        "(docs/CONTRIBUTING.md, \"Adding a tool\")")


def test_a_read_only_tool_is_named_as_a_read():
    assert [name for name in NAMES
            if _constant(name) == "_READ_ONLY" and not READ_NAME.search(name)] == []


def test_a_tool_named_as_a_read_is_read_only_or_one_we_know():
    assert sorted(name for name in NAMES
                  if READ_NAME.search(name) and _constant(name) != "_READ_ONLY"
                  ) == sorted(NOT_READ_ONLY)


def test_a_read_only_tool_takes_no_file_argument():
    # A read that gains save_to writes a file: it becomes _FILE_WRITE.
    assert {name: _file_arguments(name) for name in NAMES
            if _constant(name) == "_READ_ONLY" and _file_arguments(name)} == {}


def test_a_read_only_tool_reaches_no_write_helper():
    helpers = CLOUD_WRITE_HELPERS | FILE_WRITE_HELPERS
    assert {name: sorted(_reaches(name) & helpers) for name in NAMES
            if _constant(name) == "_READ_ONLY" and _reaches(name) & helpers} == {}


def test_a_file_write_tool_writes_a_file_and_nothing_to_the_cloud():
    wrong = {}
    for name in NAMES:
        if _constant(name) != "_FILE_WRITE":
            continue
        cloud = sorted(_reaches(name) & CLOUD_WRITE_HELPERS)
        if cloud or not _file_arguments(name):
            wrong[name] = cloud or "no file argument"
    assert wrong == {}
