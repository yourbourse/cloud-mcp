"""The user decides before a live or an irreversible write.

A client can run every tool without a prompt (Claude Desktop's Auto mode does), so the
server's own texts ask for the user's yes: in the description of each tool below, and in
the answers that stand right before such a step - a saved profile, the plan of a delete.
"""

import asyncio

import pytest

import server

# A write that reaches running trading or cannot be taken back. A new one joins this list.
ASK_FIRST = [
    "apply_bridge_profile", "apply_fix_session_set_profile", "set_bridge_hedging",
    "set_floating_leverage_config", "set_floating_leverage_rules", "import_floating_leverage",
    "force_update_floating_leverage_rule", "update_fix_session_parameter",
    "set_fix_session_hedging", "set_fix_session_hedging_v2", "schedule_fix_session_set_profile",
    "delete_fix_session_set_profile", "delete_liquidity_provider", "delete_symbols",
    "stop_liquidity_provider", "restart_liquidity_provider", "set_coverage_configuration",
    "import_coverage_settings", "delete_fix_session_parameter", "set_fix_session_set_account_id",
    "set_fix_session_set_schedule_enabled", "update_lp_symbols", "import_lp_symbols",
    "set_lp_symbols", "set_lp_execution_timeouts", "import_lp_execution_timeouts",
    "apply_liquidity_pool_symbol_configuration", "remove_liquidity_pool_symbol_configuration",
    "unlink_coverage_plugin", "start_liquidity_provider", "create_liquidity_provider",
    "update_liquidity_provider", "unregister_floating_leverage_plugin",
    "unregister_coverage_plugin", "import_symbols",
]


def _descriptions() -> dict[str, str]:
    return {tool.name: tool.description or "" for tool in asyncio.run(server.mcp.list_tools())}


@pytest.mark.parametrize("tool", ASK_FIRST)
def test_the_tool_asks_for_the_users_yes_before_its_arguments(tool):
    head = " ".join(_descriptions()[tool].split("\nArgs:")[0].split())
    assert "explicit yes" in head, f"{tool}: say ASK FIRST above Args"


@pytest.mark.parametrize("tool, recipe", [
    ("apply_bridge_profile", "bridge_profile_change"),
    ("apply_fix_session_set_profile", "fix_session_set_change")])
def test_an_apply_points_to_its_recipe(tool, recipe):
    assert f'get_recipe("{recipe}")' in _descriptions()[tool]


@pytest.mark.parametrize("text", [server._ASK_BEFORE_APPLY, server._ASK_BEFORE_DELETE])
def test_the_answers_before_such_a_step_ask_for_it_too(text):
    assert "show" in text and "explicit yes" in text
