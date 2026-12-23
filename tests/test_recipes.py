"""The recipes the server hands to a client's agent.

What get_recipe returns; that a recipe names only tools that exist and says how success
looks at every step; that nothing internal is in a text that goes to customers; that a
client is pointed to the recipes from the three places it may read; and that
docs/RECIPES.md is what the generator produces from server.py.
"""

import asyncio
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

import server

ROOT = pathlib.Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "scripts" / "gen_recipes_md.py"

# What a client keeps of a server's instructions and of a tool description.
CLIENT_CUT = 2048
# One recipe as get_recipe returns it. A recipe that outgrows this is two recipes.
RECIPE_LIMIT = 16000

RECIPES = list(server._RECIPES)
STEP_KEYS = {"title", "tools", "where", "do", "success", "notes"}

# A recipe goes to customers: none of this may be in it.
INTERNAL = {
    "a stand or environment of ours": r"\bQA\d*\b|\bUAT\b|Regression|\.rg1\b",
    "a ticket, gap or backlog number": r"\b(?:BDV|TEST)-\d+|\bGAP-\d+|\bBL-\d+",
    "a document of this repository": (r"HANDOFF|PLAYBOOK|ROADMAP|BACKLOG|API-GAP|"
                                      r"CAPABILITY-AUDIT|\.md\b|server\.py|docs/"),
    "a host of ours": r"yourbourse\.(?:com|cloud|tech)",
    "a number long enough to be an id of a stand": r"\b\d{5,}\b",
    "a choice of client: a PAT works in exactly one": r"default client",
    # The names of the people who maintain this server are a setting.
    "a person": os.environ.get("YB_TEST_PERSON_NAMES", r"\bAlice\b|\bBob\b"),
}


def _descriptions() -> dict[str, str]:
    return {t.name: t.description or "" for t in asyncio.run(server.mcp.list_tools())}


def _step_text(step: dict) -> str:
    return " ".join([step["title"], step["do"], step["success"], *step.get("notes", [])])


def _strings(value) -> list[str]:
    """Every string in a recipe, keys left out."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list):
        return []  # the step number
    return [s for item in value for s in _strings(item)]


def _named_tools(text: str, tools: dict[str, str]) -> set[str]:
    """Words of `text` that are shaped like a tool name: verb_something, for every verb
    a registered tool starts with. Argument names (lp_id, per_lp, ...) do not match, and
    neither does a word written as a keyword argument (save_to=, remove_rules=)."""
    verbs = "|".join(sorted({name.split("_")[0] for name in tools}))
    return set(re.findall(rf"(?<![A-Za-z0-9_])(?:{verbs})_[a-z0-9_]+(?![a-z0-9_]|\s*=)", text))


# --- what get_recipe returns ---------------------------------------------------------

def test_without_a_name_the_recipes_are_listed(cloud, run_tool):
    result = run_tool(server.get_recipe)
    assert result["recipes"] == [
        {"name": name, "title": server._RECIPES[name]["title"],
         "useWhen": server._RECIPES[name]["useWhen"]} for name in RECIPES]
    assert "steps" not in result and "error" not in result
    assert cloud.requests == []


@pytest.mark.parametrize("name", RECIPES)
def test_a_recipe_comes_whole_with_its_steps_numbered_from_one(cloud, run_tool, name):
    source = server._RECIPES[name]
    result = run_tool(server.get_recipe, name)
    assert list(result) == ["name", "title", "useWhen", "need", "steps", "notHere"]
    assert result["name"] == name
    assert [step["step"] for step in result["steps"]] == list(range(1, len(source["steps"]) + 1))
    assert [{k: v for k, v in step.items() if k != "step"} for step in result["steps"]] \
        == source["steps"]
    assert {k: result[k] for k in ("title", "useWhen", "need", "notHere")} \
        == {k: source[k] for k in ("title", "useWhen", "need", "notHere")}
    assert cloud.requests == []


def test_a_name_is_found_whatever_its_case_and_separators(run_tool):
    assert run_tool(server.get_recipe, "  MT5-Symbol Quotes ")["name"] == "mt5_symbol_quotes"


def test_an_unknown_name_is_an_error_that_lists_the_names(cloud, run_tool):
    result = run_tool(server.get_recipe, "no_such_recipe")
    assert "no_such_recipe" in result["error"]
    assert [row["name"] for row in result["recipes"]] == RECIPES
    assert "steps" not in result
    assert cloud.requests == []


def test_asking_for_a_recipe_does_not_change_the_registry(run_tool):
    before = json.dumps(server._RECIPES)
    run_tool(server.get_recipe, RECIPES[0])["steps"][0]["title"] = "changed by a caller"
    assert json.dumps(server._RECIPES) == before
    assert "step" not in server._RECIPES[RECIPES[0]]["steps"][0]


# --- what a recipe must be -----------------------------------------------------------

@pytest.mark.parametrize("name", RECIPES)
def test_a_recipe_has_every_field(name):
    recipe = server._RECIPES[name]
    assert re.fullmatch(r"[a-z0-9]+(_[a-z0-9]+)*", name), "a name is lower_snake_case"
    assert set(recipe) == {"title", "useWhen", "need", "steps", "notHere"}
    assert recipe["title"].strip() and recipe["useWhen"].strip()
    assert recipe["need"] and recipe["steps"]
    assert all(isinstance(line, str) and line.strip()
               for line in recipe["need"] + recipe["notHere"])


@pytest.mark.parametrize("name", RECIPES)
def test_every_step_says_what_to_do_and_how_success_looks(name):
    for number, step in enumerate(server._RECIPES[name]["steps"], 1):
        where = f"{name} step {number}"
        assert set(step) <= STEP_KEYS, where
        for key in ("title", "do", "success"):
            assert isinstance(step.get(key), str) and step[key].strip(), f"{where}: {key}"
        assert all(isinstance(note, str) and note.strip() for note in step.get("notes", ["-"])), where
        assert step.get("notes", ["-"]), f"{where}: an empty notes list"


@pytest.mark.parametrize("name", RECIPES)
def test_a_step_names_its_tools_or_says_who_does_it_instead(name):
    for number, step in enumerate(server._RECIPES[name]["steps"], 1):
        where = f"{name} step {number}"
        if "where" in step:
            assert "tools" not in step, f"{where}: a step done elsewhere lists no tools"
            assert step["where"].strip(), where
        else:
            assert isinstance(step.get("tools"), list) and step["tools"], f"{where}: no tools"


@pytest.mark.parametrize("name", RECIPES)
def test_every_tool_of_a_step_exists(name):
    tools = _descriptions()
    missing = {f"step {number}": sorted(set(step.get("tools", [])) - set(tools))
               for number, step in enumerate(server._RECIPES[name]["steps"], 1)
               if set(step.get("tools", [])) - set(tools)}
    assert missing == {}


@pytest.mark.parametrize("name", RECIPES)
def test_every_tool_named_in_the_text_exists(name):
    # A renamed or removed tool must not live on in a sentence of a recipe.
    tools = _descriptions()
    text = " ".join(_strings(server._RECIPES[name]))
    assert sorted(_named_tools(text, tools) - set(tools)) == []


@pytest.mark.parametrize("name", RECIPES)
def test_the_tools_of_a_step_are_the_ones_its_text_names(name):
    tools = _descriptions()
    for number, step in enumerate(server._RECIPES[name]["steps"], 1):
        where = f"{name} step {number}"
        listed = set(step.get("tools", []))
        called = _named_tools(step["do"], tools)
        assert called <= listed, f"{where}: `do` calls tools the step does not list"
        assert listed <= _named_tools(_step_text(step), tools), \
            f"{where}: lists tools its text never names"


@pytest.mark.parametrize("name", RECIPES)
def test_a_recipe_is_plain_ascii(name):
    assert [s for s in _strings(server._RECIPES[name]) if not s.isascii()] == []


@pytest.mark.parametrize("name", RECIPES)
@pytest.mark.parametrize("what", list(INTERNAL))
def test_nothing_internal_is_in_a_recipe(run_tool, name, what):
    text = " ".join(_strings(run_tool(server.get_recipe, name)))
    assert re.findall(INTERNAL[what], text) == [], f"a recipe goes to customers, not {what}"


@pytest.mark.parametrize("sample", [
    "seen on QA4", "the UAT feed", "client Regression_1", "EURUSD.rg1", "BDV-1234",
    "TEST-123", "GAP-1", "BL-1", "see HANDOFF", "AGENT-PLAYBOOK", "docs/TOOLS.md",
    "RECIPES.md", "in server.py", "<stand>.cloud.yourbourse.com", "LP 50002",
    "the default client", "ask Alice",
])
def test_the_internal_patterns_catch_what_they_are_for(sample):
    assert any(re.search(pattern, sample) for pattern in INTERNAL.values())


@pytest.mark.parametrize("name", RECIPES)
def test_a_recipe_stays_small_enough_to_be_read(name):
    assert len(asyncio.run(server.get_recipe(name))) <= RECIPE_LIMIT


# --- what points a client's agent to the recipes -------------------------------------

def test_the_server_instructions_send_the_agent_to_get_recipe():
    assert server.mcp.instructions == server._SERVER_INSTRUCTIONS
    assert "get_recipe()" in server._SERVER_INSTRUCTIONS
    assert len(server._SERVER_INSTRUCTIONS) <= CLIENT_CUT
    assert server._SERVER_INSTRUCTIONS.isascii()


def test_the_server_instructions_name_the_regulatory_reports():
    # MiFIR has a tool (get_mifir_report); no tool reads EMIR yet, so the agent sends the
    # user to its portal page.
    assert "MiFIR reports" in server._SERVER_INSTRUCTIONS
    assert "/report/emir" in server._SERVER_INSTRUCTIONS
    assert "/report/mifir" not in server._SERVER_INSTRUCTIONS


def test_get_recipe_says_to_be_called_before_the_first_write():
    description = _descriptions()["get_recipe"]
    assert "BEFORE the first write" in description
    assert description.index("BEFORE the first write") < CLIENT_CUT // 4, "say it early"


@pytest.mark.parametrize("name", RECIPES)
def test_every_recipe_is_listed_in_the_description_of_get_recipe(name):
    assert re.search(rf"^\s*{name} - ", _descriptions()["get_recipe"], re.MULTILINE)


def test_a_pointer_in_a_tool_description_names_a_recipe_that_exists():
    pointed = {(tool, recipe) for tool, text in _descriptions().items()
               for recipe in re.findall(r'get_recipe\("([^"]*)"\)', text)}
    assert pointed, "no tool points to a recipe"
    assert sorted(p for p in pointed if p[1] not in RECIPES) == []


@pytest.mark.parametrize("name", RECIPES)
def test_a_tool_of_its_own_steps_points_to_every_recipe(name):
    # A client that keeps the server's instructions from the model still shows it the
    # tools: the one an agent reaches for first has to send it to the recipe.
    descriptions = _descriptions()
    own = {tool for step in server._RECIPES[name]["steps"] for tool in step.get("tools", [])}
    assert [tool for tool in sorted(own) if f'get_recipe("{name}")' in descriptions[tool]]


@pytest.mark.parametrize("tool", ["create_symbols", "set_bridge_symbol_liquidity_pool"])
def test_the_tools_a_new_symbol_starts_from_point_to_its_recipe(tool):
    assert 'get_recipe("mt5_symbol_quotes")' in _descriptions()[tool]


# --- the first recipe: what its text must not lose -----------------------------------

def _step(tool: str) -> dict:
    """The step of mt5_symbol_quotes that lists `tool`."""
    return next(step for step in server._RECIPES["mt5_symbol_quotes"]["steps"]
                if tool in step.get("tools", []))


def test_the_symbol_recipe_keeps_the_order_of_the_places():
    first_tools = [step.get("tools", [None])[0]
                   for step in server._RECIPES["mt5_symbol_quotes"]["steps"]]
    assert first_tools == [
        "search_symbols", "get_liquidity_provider_symbols",
        "get_liquidity_pool_symbol_configuration", "get_bridge_configuration",
        "apply_bridge_profile", "get_maker_ticks_aggregated",
        "get_bridge_statuses", None]


def test_the_symbol_recipe_warns_before_what_cannot_be_corrected():
    need = " ".join(server._RECIPES["mt5_symbol_quotes"]["need"])
    assert "at most 15 characters" in need and "never changed" in need
    assert "decimal places" in need and "fixed once a pool uses the symbol" in need
    create = _step_text(_step("create_symbols"))
    assert "matching engines are not active" in create
    assert "Do not change a symbol that a pool or a bridge already uses" in create


def test_the_symbol_recipe_says_what_the_server_cannot_do():
    recipe = server._RECIPES["mt5_symbol_quotes"]
    last = recipe["steps"][-1]
    assert "MetaTrader" in last["where"] and "tools" not in last
    assert "does not create or change symbols on the MT5 server" in last["do"]
    assert any("Creating an LP" in line and "no API" in line for line in recipe["notHere"])
    # Taking a symbol out of an LP's own list has no API; changing its LP-side name has.
    assert any("out of an LP's own list" in line and "Cloud portal" in line
               for line in recipe["notHere"])
    assert not any("LP-side name" in line for line in recipe["notHere"])


def test_the_symbol_recipe_changes_the_lp_side_name_with_the_tool_after_the_user():
    step = _step("get_liquidity_provider_symbols")
    assert step["tools"] == ["get_liquidity_provider_symbols", "update_lp_symbols"]
    text = _step_text(step)
    assert "NOT AVAILABLE HERE" not in text and "Cloud portal" not in text
    # the read comes first, and the change only with the user's word on the name
    assert step["do"].index("get_liquidity_provider_symbols") < step["do"].index("update_lp_symbols")
    assert "the user confirms the right one" in step["do"]
    assert any("acts on the running LP at once" in note for note in step["notes"])


def test_the_symbol_recipe_does_not_restart_an_lp_as_a_matter_of_course():
    ticks = _step("restart_liquidity_provider")
    assert ticks["tools"].index("get_maker_ticks_aggregated") \
        < ticks["tools"].index("restart_liquidity_provider")
    assert ticks["do"].index("get_maker_ticks_aggregated") \
        < ticks["do"].index("restart_liquidity_provider")
    assert "with their agreement" in ticks["do"]
    assert any(note.startswith("Do not restart an LP") for note in ticks["notes"])


def test_the_symbol_recipe_reads_the_per_parameter_result_after_the_apply():
    step = _step("apply_bridge_profile")
    assert step["tools"] == ["apply_bridge_profile", "get_operation_status",
                             "get_bridge_profile_apply_result", "get_bridge_configuration",
                             "discard_bridge_profile_changes"]
    assert step["do"].index("get_operation_status") \
        < step["do"].index("get_bridge_profile_apply_result")
    assert "`notApplied` is empty" in step["success"]
    assert "Completed alone is not proof" in step["success"]
    assert any("a malformed value is listed there too" in note for note in step["notes"])


def test_the_symbol_recipe_reads_the_apply_result_as_the_tool_gives_it(cloud, run_tool):
    row = {"coreSymbol": "EURUSD.x", "parameterType": "VirtualLiquidityPool",
           "status": "Success", "newValue": "1000", "runName": "r"}
    cloud.on("POST", "/api/v1/config/bridge/profile/schedule/result",
             json_body={"metaData": {"total": 1, "hasMore": False}, "items": [row]})
    result = run_tool(server.get_bridge_profile_apply_result,
                      "aaaaaaaa-0000-4000-8000-000000000001")
    assert result["notApplied"] == [] and result["counts"]["applied"] == 1
    assert result["items"][0]["parameterType"] == "VirtualLiquidityPool"
    assert result["items"][0]["status"] == "Success"


def test_the_symbol_recipe_sets_the_mt4_names_with_the_tool():
    step = _step("set_bridge_symbol_liquidity_pool")
    assert step["tools"][-1] == "set_bridge_symbol_mapping"
    assert "On an MT4 bridge" in step["do"] and "set_bridge_symbol_mapping(" in step["do"]
    assert any("MT4 bridges only" in note for note in step["notes"])
    recipe = server._RECIPES["mt5_symbol_quotes"]
    assert not any("MT Symbols" in line or "symbol mapping" in line for line in recipe["notHere"])
    assert "MT4 name of step 4" in recipe["steps"][-1]["do"]


def test_the_symbol_recipe_reads_the_answer_of_the_pool_step_as_the_tool_gives_it(cloud, run_tool):
    # `done` is a count.
    profile = {"profileId": 17713, "lastRevision": 2, "lastSavedRevision": 1}
    cloud.on("POST", "/api/v1/config/bridge/profile/parameter/liquidity-pool", json_body=profile)
    result = run_tool(server.set_bridge_symbol_liquidity_pool, 17713, ["EURUSD.x"], 91503, 1000)
    assert result["done"] == 1 and result["failed"] == []
    success = _step("set_bridge_symbol_liquidity_pool")["success"]
    assert "`done` is the number of symbols written - 1 here" in success
    assert "`failed` is empty" in success and "`unsaved`" in success


# --- the floating-leverage recipe: what its text must not lose ------------------------

FL = "mt5_floating_leverage"


def _fl_step(title_start: str) -> dict:
    return next(step for step in server._RECIPES[FL]["steps"]
                if step["title"].startswith(title_start))


@pytest.mark.parametrize("tool", ["register_floating_leverage_plugin",
                                  "get_floating_leverage_plugins"])
def test_the_tools_floating_leverage_starts_from_name_its_recipe_in_the_first_line(tool):
    assert f'get_recipe("{FL}")' in _descriptions()[tool].splitlines()[0]


def test_the_fl_recipe_keeps_the_order_of_the_places():
    # The Cloud, the MT5 server, the Cloud again, the MT5 server, the way back.
    places = [step.get("tools", [None])[0] for step in server._RECIPES[FL]["steps"]]
    assert places == [
        "get_floating_leverage_plugins", "register_floating_leverage_plugin", None,
        "get_floating_leverage_plugins", "get_floating_leverage_config",
        "set_floating_leverage_config", "set_floating_leverage_config",
        "force_update_floating_leverage_rule", None, "set_floating_leverage_config"]


def test_the_fl_recipe_registers_once_and_keeps_the_token_out_of_the_chat():
    text = _step_text(_fl_step("Register the plugin"))
    assert "Call it once" in text and "do not call it again" in text
    assert "save_token_to=" in text and "never shown in the chat" in text


def test_the_fl_recipe_sends_the_person_to_the_portal_for_the_hostname():
    step = _fl_step("The plugin on the MT5 server")
    assert "tools" not in step and "MT5 administrator" in step["where"]
    text = _step_text(step)
    assert "View configuration instructions" in text
    assert "not the address of the MT5 server" in text and "No tool returns it" in text
    assert "Delete MT5FloatingLeverage.cfg" in text
    assert any("Hostname" in line and "portal only" in line
               for line in server._RECIPES[FL]["notHere"])


def test_the_fl_recipe_reads_and_keeps_a_copy_before_the_first_change():
    titles = [step["title"] for step in server._RECIPES[FL]["steps"]]
    read = titles.index("Read what is there, and keep a copy")
    assert all(read < titles.index(title) for title in titles
               if title.startswith(("Symbol groups", "Rules", "Positions already open")))
    assert "export_floating_leverage" in _fl_step("Read what is there")["do"]


def test_every_write_of_the_fl_recipe_waits_for_the_users_yes():
    writes = {"register_floating_leverage_plugin", "set_floating_leverage_config",
              "force_update_floating_leverage_rule", "unregister_floating_leverage_plugin"}
    steps = [step for step in server._RECIPES[FL]["steps"]
             if writes & set(step.get("tools", []))]
    assert len(steps) == 5
    assert [step["title"] for step in steps if " yes" not in step["do"]] == []


def test_the_fl_recipe_warns_about_open_positions_before_a_force_update():
    step = _fl_step("Positions already open")
    assert "Skip this step unless" in step["do"]
    text = _step_text(step)
    assert "Say this before asking for the yes" in text and "stop-out" in text


def test_the_fl_recipe_says_a_tier_is_a_width_and_widths_add_up():
    # Measured: the portal renders tiers of position 1, 1, 10 as 0 - 1, 1 - 2, 2 - 12, and
    # an open position walks the layers in that order. A threshold read as a width puts
    # every tier after the first in the wrong place.
    step = _fl_step("Rules")
    text = _step_text(step)
    assert "<the tier's width>" in step["do"]
    assert "`position` is the WIDTH of its layer" in text and "the widths add up" in text
    assert "0 - 1 and 1 - 3" in text
    assert "subtract each threshold from the next" in text
    assert "Have the user confirm the tiers" not in text


def test_the_fl_recipe_asks_for_apply_to_new_positions_instead_of_a_default():
    # An agent that leaves the field out cannot tell its default.
    step = _fl_step("Rules")
    assert "\"applyToNewPositions\": <the user's choice" in step["do"]
    assert "rather than leaving it to a default" in _step_text(step)


def test_the_rules_file_builder_says_a_tier_is_a_width():
    assert "P = the tier's WIDTH" in _descriptions()["build_floating_leverage_rules_file"]


def test_the_fl_recipe_leaves_the_check_of_the_margin_to_the_user():
    step = _fl_step("The rule takes effect")
    assert "tools" not in step and "test account" in step["where"]
    assert "No tool of this server reads an account" in step["do"]


# --- docs/RECIPES.md -----------------------------------------------------------------

def _generator():
    spec = importlib.util.spec_from_file_location("gen_recipes_md", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_recipes_md_matches_the_generator(tmp_path):
    generated = tmp_path / "RECIPES.md"
    subprocess.run([sys.executable, str(GENERATOR), str(ROOT / "server.py"), str(generated)],
                   capture_output=True, text=True, check=True)

    def lines(path: pathlib.Path) -> list[str]:
        return path.read_text(encoding="utf-8").splitlines()

    assert lines(generated) == lines(ROOT / "docs" / "RECIPES.md"), \
        "docs/RECIPES.md is stale: regenerate it (docs/CONTRIBUTING.md, Development & test workflow)"


def test_the_generator_reads_the_recipes_the_server_serves():
    assert _generator().load_recipes(str(ROOT / "server.py")) == server._RECIPES


def test_the_generated_page_lays_a_recipe_out():
    page = _generator().render({"demo_task": {
        "title": "A & B", "useWhen": "When <x> is asked.", "need": ["An id."],
        "steps": [
            {"title": "First", "tools": ["get_bridges", "get_bridge_statuses"],
             "do": "get_bridges() for <name>.", "success": "A row.", "notes": ["Only once."]},
            {"title": "Second", "where": "MetaTrader", "do": "By hand.", "success": "Seen."},
        ],
        "notHere": ["Creating <things>."],
    }})
    assert "**1 recipe.**" in page
    assert "- [`demo_task`](#demo_task) — A &amp; B" in page
    assert "\n## demo_task\n" in page and "**Use when:** When &lt;x> is asked." in page
    assert "### 1. First\n\n**Tools:** `get_bridges`, `get_bridge_statuses`\n\n" \
           "get_bridges() for &lt;name>.\n\n**Success:** A row.\n\n- Only once.\n" in page
    assert "### 2. Second\n\n**Not through this server:** MetaTrader\n\nBy hand.\n\n" \
           "**Success:** Seen.\n" in page
    assert "### Not done through this server\n\n- Creating &lt;things>." in page
    # Unescaped, a renderer would take the placeholders for HTML tags and drop them.
    assert "<x>" not in page and "for <name>" not in page and "<things>" not in page


# --- the FL readings: what the recipe must say of tiers, windows and masks ----------------

def test_the_fl_recipe_reads_equity_tiers_as_upper_thresholds():
    text = _step_text(_fl_step("Rules"))
    assert "Equity tiers are read the other way" in text
    assert "equal to or above its equity" in text
    assert "volume beyond the last tier takes the last tier's value" in text


def test_the_fl_recipe_gives_the_margin_percent_formula():
    text = _step_text(_fl_step("Rules"))
    assert "a margin percent multiplies it by the value / 100 (200 doubles it" in text


def test_the_fl_recipe_says_a_window_is_in_the_mt_servers_time_and_ends_before_its_end():
    text = _step_text(_fl_step("Rules"))
    assert "in the MT server's own time, not UTC" in text
    assert "no longer applies at 13:05:00" in text
    assert "one second after `end`" in text and "next trade or position change" in text


def test_the_fl_recipe_says_one_plugin_serves_one_mt5_server():
    # The plugin is also the file on the MT5 server.
    text = _step_text(_fl_step("Is there a plugin already"))
    assert "One plugin serves one MT5 server" in text
    assert "needs a registration of its own (step 2) and its own plugin file" in text


def test_the_fl_recipe_says_a_mask_without_the_backslash_takes_more():
    text = _step_text(_fl_step("Rules"))
    assert "every symbol whose name starts with EURUSD, in any path" in text
    assert "*EURUSD* also takes mEURUSD and mEURUSDr - any name with EURUSD anywhere" in " ".join(text.split())
