"""Read-only mode (YB_CLOUD_READ_ONLY): no tool that can change the Cloud is offered.

The server reads the variable at import, so each value is tried in a fresh interpreter. The
expected set of write tools comes from the source - the tools registered with
annotations=_CLOUD_WRITE - not from the list under test.
"""

import json
import os
import subprocess
import sys

import pytest

import server
from test_tool_annotations import NAMES, _constant

SERVER_DIR = os.path.dirname(os.path.abspath(server.__file__))
CLOUD_WRITES = {name for name in NAMES if _constant(name) == "_CLOUD_WRITE"}

_PROBE = (
    "import asyncio, json, server\n"
    "tools = [t.name for t in asyncio.run(server.mcp.list_tools())]\n"
    "recipe = json.loads(asyncio.run(server.get_recipe('bridge_profile_change')))\n"
    "print(json.dumps({'tools': tools, 'notes': server._startup_notes(),\n"
    "                  'instructions': server.mcp.instructions,\n"
    "                  'recipe': recipe}))\n"
)


def _run(value: str | None, **extra: str) -> dict:
    env = {**os.environ, **extra}
    env.pop("YB_CLOUD_READ_ONLY", None)
    if value is not None:
        env["YB_CLOUD_READ_ONLY"] = value
    out = subprocess.run([sys.executable, "-c", _PROBE], env=env, capture_output=True,
                         text=True, check=True, cwd=SERVER_DIR)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_write_tools_are_known():
    # A guard on the oracle itself: an empty set would make every test below pass.
    assert len(CLOUD_WRITES) > 50
    assert {"stop_liquidity_provider", "delete_symbols",
            "set_floating_leverage_rules"} <= CLOUD_WRITES


@pytest.mark.parametrize("value", [None, "", "0", "false", "Off", " no "])
def test_off_offers_every_tool(value):
    result = _run(value)
    assert set(result["tools"]) == set(NAMES)
    assert result["notes"] == []
    assert "READ-ONLY" not in result["instructions"]
    assert "readOnlyMode" not in result["recipe"]


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on"])
def test_on_offers_no_write_tool_and_every_other_tool(value):
    result = _run(value)
    assert set(result["tools"]) == set(NAMES) - CLOUD_WRITES
    assert result["notes"] == [
        "MCP-YBCloud: read-only mode - no tool that changes the Cloud is offered."]


@pytest.mark.parametrize("value", ["2", "maybe", "ture"])
def test_a_value_neither_on_nor_off_is_read_only_and_says_so(value):
    result = _run(value)
    assert set(result["tools"]) == set(NAMES) - CLOUD_WRITES
    warning, note = result["notes"]
    assert "WARNING" in warning and repr(value) in warning and "read-only" in warning
    assert note.startswith("MCP-YBCloud: read-only mode")


def test_the_permission_test_tool_stays_away_in_read_only_mode():
    assert "create_personal_access_token" in _run("0", YB_CLOUD_PERMISSION_TESTS="1")["tools"]
    assert "create_personal_access_token" not in _run("1", YB_CLOUD_PERMISSION_TESTS="1")["tools"]


def test_read_only_mode_is_said_first_to_the_client_and_in_a_recipe():
    result = _run("1")
    assert result["instructions"].startswith("READ-ONLY MODE")
    note = result["recipe"]["readOnlyMode"]
    assert "save_bridge_profile" in note and "apply_bridge_profile" in note
    assert "get_bridge_configuration" not in note  # a read stays offered
