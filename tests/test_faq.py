"""The FAQ the server hands to a client's agent.

What get_faq returns; that an entry names only tools that exist; that nothing internal is
in a text that goes to customers; that a client is pointed to the FAQ from the server's
instructions and from the tools whose result an entry explains; and that docs/FAQ.md is
what the generator produces from server.py.
"""

import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

import server
from test_recipes import CLIENT_CUT, INTERNAL, _descriptions, _named_tools, _strings

ROOT = pathlib.Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "scripts" / "gen_faq_md.py"

ENTRIES = list(server._FAQ)

# The tools that list a kind of component a role has to have chosen.
EMPTY_LIST_TOOLS = ["get_bridges", "get_fix_sessions_by_maker", "get_fix_sessions_by_taker",
                    "get_fix_session_sets"]


# --- what get_faq returns ------------------------------------------------------------

def test_without_a_name_the_entries_are_listed(cloud, run_tool):
    result = run_tool(server.get_faq)
    assert result["questions"] == [
        {"name": name, "question": server._FAQ[name]["question"]} for name in ENTRIES]
    assert "answer" not in result and "error" not in result
    assert cloud.requests == []


@pytest.mark.parametrize("name", ENTRIES)
def test_an_entry_comes_whole(cloud, run_tool, name):
    result = run_tool(server.get_faq, name)
    assert list(result) == ["name", "question", "answer", "whatToDo"]
    assert result == {"name": name, **server._FAQ[name]}
    assert cloud.requests == []


def test_a_name_is_found_whatever_its_case_and_separators(run_tool):
    assert run_tool(server.get_faq, "  Empty-List ")["name"] == "empty_list"


def test_an_unknown_name_is_an_error_that_lists_the_names(cloud, run_tool):
    result = run_tool(server.get_faq, "no_such_entry")
    assert "no_such_entry" in result["error"]
    assert [row["name"] for row in result["questions"]] == ENTRIES
    assert "answer" not in result
    assert cloud.requests == []


def test_asking_for_an_entry_does_not_change_the_registry(run_tool):
    before = json.dumps(server._FAQ)
    run_tool(server.get_faq, ENTRIES[0])["whatToDo"][0] = "changed by a caller"
    assert json.dumps(server._FAQ) == before


# --- what an entry must be -----------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_an_entry_has_every_field(name):
    entry = server._FAQ[name]
    assert re.fullmatch(r"[a-z0-9]+(_[a-z0-9]+)*", name), "a name is lower_snake_case"
    assert set(entry) == {"question", "answer", "whatToDo"}
    assert entry["question"].strip() and entry["answer"].strip()
    assert entry["whatToDo"]
    assert all(isinstance(line, str) and line.strip() for line in entry["whatToDo"])


@pytest.mark.parametrize("name", ENTRIES)
def test_every_tool_named_in_an_entry_exists(name):
    tools = _descriptions()
    text = " ".join(_strings(server._FAQ[name]))
    assert sorted(_named_tools(text, tools) - set(tools)) == []


@pytest.mark.parametrize("name", ENTRIES)
def test_an_entry_is_plain_ascii(name):
    assert [s for s in _strings(server._FAQ[name]) if not s.isascii()] == []


@pytest.mark.parametrize("name", ENTRIES)
@pytest.mark.parametrize("what", list(INTERNAL))
def test_nothing_internal_is_in_an_entry(run_tool, name, what):
    text = " ".join(_strings(run_tool(server.get_faq, name)))
    assert re.findall(INTERNAL[what], text) == [], f"an entry goes to customers, not {what}"


# --- what points a client's agent to the FAQ -----------------------------------------

def test_the_server_instructions_send_the_agent_to_the_faq_on_an_empty_list():
    assert 'get_faq("empty_list")' in server._SERVER_INSTRUCTIONS
    assert len(server._SERVER_INSTRUCTIONS) <= CLIENT_CUT


def test_get_faq_says_when_to_call_it_early():
    description = _descriptions()["get_faq"]
    assert "FIRST when a list comes back empty" in description
    assert description.index("FIRST") < CLIENT_CUT // 4, "say it early"


@pytest.mark.parametrize("name", ENTRIES)
def test_every_entry_is_listed_in_the_description_of_get_faq(name):
    assert re.search(rf"^\s*{name} - ", _descriptions()["get_faq"], re.MULTILINE)


def test_a_pointer_in_a_tool_description_names_an_entry_that_exists():
    pointed = {(tool, entry) for tool, text in _descriptions().items()
               for entry in re.findall(r'get_faq\("([^"]*)"\)', text)}
    assert sorted(p for p in pointed if p[1] not in ENTRIES) == []


def test_a_pointer_in_an_entry_names_another_entry_that_exists():
    pointed = {(name, other) for name in ENTRIES
               for other in re.findall(r'get_faq\("([^"]*)"\)',
                                       " ".join(_strings(server._FAQ[name])))}
    assert sorted(p for p in pointed if p[1] not in ENTRIES or p[1] == p[0]) == []


@pytest.mark.parametrize("name", ENTRIES)
def test_some_tool_points_to_every_entry(name):
    # A client that keeps the server's instructions from the model still shows it the
    # tools: the tool whose result shows the symptom has to send it to the answer.
    assert [tool for tool, text in _descriptions().items()
            if tool != "get_faq" and f'get_faq("{name}")' in text]


@pytest.mark.parametrize("tool", EMPTY_LIST_TOOLS)
def test_the_tools_that_list_components_point_to_the_empty_list_entry(tool):
    assert 'get_faq("empty_list")' in _descriptions()[tool]


def test_the_profile_read_points_to_the_profile_entry():
    description = _descriptions()["get_bridge_configuration"]
    assert 'get_faq("bridge_profile_no_rows")' in description
    # Not the empty_list entry: its "the PAT's role decides" is wrong for these rows.
    assert 'get_faq("empty_list")' not in description


# --- the pointer in the answer itself: _FAQ_HINTS ------------------------------------
# Claude Desktop's chat passes the model a tool's result, but not the server's
# instructions, and of a description only its first line until the tool is loaded.

BRIDGES = "/api/v1/config/bridge/all"
TAKERS = "/api/v1/config/fix-session/taker"
SETS = "/api/v1/config/fix-session-set/all"
MAKERS = "/api/v1/config/fix-session/maker"
PROFILE_ROWS = "/api/v1/config/bridge/profile/configuration"
EMPTY = {"items": [], "metaData": {"total": 0, "hasMore": False}}
HINTS = list(server._FAQ_HINTS)


@pytest.mark.parametrize("entry", HINTS)
def test_a_hint_sends_the_agent_to_an_entry_that_exists(entry):
    assert entry in ENTRIES
    assert f'get_faq("{entry}")' in server._FAQ_HINTS[entry]


@pytest.mark.parametrize("entry", HINTS)
@pytest.mark.parametrize("what", list(INTERNAL))
def test_nothing_internal_is_in_a_hint(entry, what):
    text = server._FAQ_HINTS[entry]
    assert text.isascii()
    assert re.findall(INTERNAL[what], text) == [], f"a hint goes to customers, not {what}"


@pytest.mark.parametrize("tool, path, kwargs", [
    (server.get_bridges, BRIDGES, {}),
    (server.get_fix_sessions_by_taker, TAKERS, {}),
    (server.get_fix_sessions_by_taker, TAKERS, {"fix_server_id": 7}),
    (server.get_fix_session_sets, SETS, {}),
    (server.get_fix_session_sets, SETS, {"fix_server_id": 7}),
    (server.get_fix_sessions_by_maker, MAKERS, {}),
    (server.get_fix_sessions_by_maker, MAKERS, {"maker_ids": [1001]}),
])
def test_an_empty_component_list_carries_the_empty_list_hint(cloud, run_tool, tool, path,
                                                              kwargs):
    cloud.on("POST", path, json_body=EMPTY)
    assert run_tool(tool, **kwargs)["hint"] == server._FAQ_HINTS["empty_list"]


@pytest.mark.parametrize("tool, path, row", [
    (server.get_bridges, BRIDGES, {"id": "1", "type": "MT4"}),
    (server.get_fix_sessions_by_taker, TAKERS, {"takerId": 7}),
    (server.get_fix_session_sets, SETS, {"id": 1, "fixServerId": 7}),
    (server.get_fix_sessions_by_maker, MAKERS, {"makerId": 1001}),
])
def test_a_list_with_rows_carries_no_hint(cloud, run_tool, tool, path, row):
    cloud.on("POST", path, json_body={"items": [row], "metaData": {"total": 1,
                                                                    "hasMore": False}})
    assert "hint" not in run_tool(tool)


def test_a_page_past_the_end_carries_no_hint(cloud, run_tool):
    cloud.on("POST", TAKERS, json_body={"items": [], "metaData": {"total": 3,
                                                                   "hasMore": False}})
    assert "hint" not in run_tool(server.get_fix_sessions_by_taker, skip=100)


def test_no_maker_ids_asks_for_nothing_and_gets_no_hint(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=EMPTY)
    assert "hint" not in run_tool(server.get_fix_sessions_by_maker, maker_ids=[])


@pytest.mark.parametrize("shape", ["compact", "full"])
def test_a_profile_with_no_symbol_rows_carries_the_profile_hint(cloud, run_tool, shape):
    cloud.on("POST", PROFILE_ROWS, json_body={"profile": {"profileId": 1}, **EMPTY})
    result = run_tool(server.get_bridge_configuration, 1, shape=shape)
    assert result["hint"] == server._FAQ_HINTS["bridge_profile_no_rows"]


@pytest.mark.parametrize("kwargs", [{"core_symbol_search": "EURUSD"}, {"view": "Overrides"}])
def test_no_rows_under_a_filter_of_the_users_own_carries_no_hint(cloud, run_tool, kwargs):
    cloud.on("POST", PROFILE_ROWS, json_body={"profile": {"profileId": 1}, **EMPTY})
    assert "hint" not in run_tool(server.get_bridge_configuration, 1, **kwargs)


# --- the first entry: what its text must not lose ------------------------------------

def test_the_empty_list_entry_names_every_kind_of_component_a_role_chooses():
    answer = server._FAQ["empty_list"]["answer"]
    for kind in ("LP connectors", "MT4 bridges", "MT5 gateways", "matching engines",
                 "liquidity pools", "FIX servers"):
        assert kind in answer, kind
    assert "Rights alone reach nothing" in answer
    assert "does not prove there is none" in answer


def test_the_empty_list_entry_says_where_the_user_fixes_it_and_what_follows():
    what = " ".join(server._FAQ["empty_list"]["whatToDo"])
    assert "Role management" in what and "/account/role/edit/<role id>" in what
    assert "no new PAT is needed" in what and "up to 10 minutes" in what
    assert "403" in what


def test_the_empty_list_entry_says_a_role_given_to_the_user_later_needs_a_new_pat():
    # A PAT keeps the set of roles chosen at issue; only a change inside one of them
    # reaches it. Without this, "no new PAT is needed" misleads the user who was given
    # a new role instead.
    what = " ".join(server._FAQ["empty_list"]["whatToDo"])
    assert "A role given to the user after the PAT was issued does not reach the PAT" in what
    assert "issues a new PAT with that role" in what
    assert "only the roles the user holds" in what


def test_the_empty_list_entry_covers_a_component_the_pat_made_itself_and_a_403():
    entry = server._FAQ["empty_list"]
    assert "A component created with this very PAT" in entry["answer"]
    what = " ".join(entry["whatToDo"])
    assert '"No access" is this entry again' in what and "Neither means that the PAT" in what


def test_the_new_pat_entry_says_how_to_issue_one_and_where_it_goes():
    entry = server._FAQ["new_pat"]
    what = " ".join(entry["whatToDo"])
    assert "Personal access tokens > Generate new token" in what
    assert "Settings > Desktop app > Extensions > Your Bourse Cloud > Configure" in what
    assert "turn the extension off and on" in what and "YB_CLOUD_PAT_TOKEN" in what
    assert "never into the chat" in entry["answer"]


def test_the_empty_list_entry_sends_the_profile_rows_to_their_own_entry():
    assert 'get_faq("bridge_profile_no_rows")' in server._FAQ["empty_list"]["answer"]


# --- the profile entry: what its text must not lose ----------------------------------
# The Cloud decides whether to filter a profile's symbol rows by the PAT's role, then
# filters them by the roles of the PAT's owner; the bridge list follows the PAT's role.

def test_the_profile_entry_says_whose_roles_count():
    answer = server._FAQ["bridge_profile_no_rows"]["answer"]
    assert "roles of the user who issued the PAT, not the PAT's own role" in answer
    assert "unlike the bridge list, which follows the PAT's role" in answer
    assert "A built-in role the user holds does not count here" in answer
    assert "liquidity pool the user reaches" in answer


def test_the_profile_entry_gives_both_ways_out():
    what = server._FAQ["bridge_profile_no_rows"]["whatToDo"]
    text = " ".join(what)
    assert "core_symbol_search" in what[0], "the call's own filters come first"
    assert "Role management" in text and "up to 10 minutes" in text
    assert "needs no reissue" in text
    assert "built-in administrator role" in text and "by a user who holds that role" in text
    assert "reaches every component of the client" in text, "say what the second way costs"


# --- the floating-leverage entries ---------------------------------------------------

FL_PLUGINS = "/api/v1/config/floating-leverage/plugin/all"
FL_PLUGIN_STATUS = "/api/v1/config/floating-leverage/plugin/status"
FL_STATUS = "/api/v1/config/floating-leverage/status"


def _fl_plugins(cloud, run_tool, status):
    cloud.on("POST", FL_PLUGINS, json_body={"items": [{"id": 42, "name": "MT5 Live",
                                                       "senderId": "1001"}]})
    cloud.on("POST", FL_PLUGIN_STATUS, json_body={"items": [{"senderId": "1001",
                                                             "status": status}]})
    return run_tool(server.get_floating_leverage_plugins)


def test_an_offline_plugin_in_the_list_carries_the_offline_hint(cloud, run_tool):
    out = _fl_plugins(cloud, run_tool, "Offline")
    assert out["items"][0]["status"] == "Offline"
    assert out["hint"] == server._FAQ_HINTS["fl_plugin_offline"]


def test_a_list_of_online_plugins_carries_no_hint(cloud, run_tool):
    assert "hint" not in _fl_plugins(cloud, run_tool, "Online")


@pytest.mark.parametrize("online", [True, False])
def test_the_status_read_carries_the_offline_hint_only_when_offline(cloud, run_tool, online):
    cloud.on("POST", FL_STATUS, json_body={"online": online})
    out = run_tool(server.get_floating_leverage_status, 42)
    assert out["online"] is online
    assert ("hint" in out) is (not online)


@pytest.mark.parametrize("tool", ["get_floating_leverage_plugins",
                                  "get_floating_leverage_status"])
def test_the_tools_that_show_a_plugin_offline_point_to_its_entry(tool):
    assert 'get_faq("fl_plugin_offline")' in _descriptions()[tool]


def test_the_offline_entry_keeps_the_agent_from_registering_again():
    entry = server._FAQ["fl_plugin_offline"]
    assert "only issues its identity" in entry["answer"]
    assert "cause is on the MT5 server" in entry["answer"]
    todo = " ".join(entry["whatToDo"])
    assert entry["whatToDo"][0].startswith("Do not register the plugin again")
    assert "View configuration instructions" in todo
    assert "Hostname is not the address of the MT5 server" in todo
    assert "MT5FloatingLeverage.cfg" in todo


def test_the_no_effect_entry_names_every_cause():
    answer = server._FAQ["fl_rule_no_effect"]["answer"]
    for cause in ("open before the rule", "applyToNewPositions", "the lower of the account's",
                  "lower priority number", "masks do not match", "no conversion rate",
                  "time window", "Initial margin", "Floating leverage profile None",
                  "symbol group was changed", "a deposit or a withdrawal"):
        assert cause in answer, cause
    assert [f"({n})" for n in range(1, 11) if f"({n})" not in answer] == []


def test_the_no_effect_entry_asks_before_a_force_update_and_sends_masks_on():
    todo = server._FAQ["fl_rule_no_effect"]["whatToDo"]
    force = next(line for line in todo if "force_update_floating_leverage_rule" in line)
    assert "explicit yes" in force
    assert any('get_faq("fl_rule_masks")' in line for line in todo)


def test_the_masks_entry_gives_the_order_and_both_slashes():
    entry = server._FAQ["fl_rule_masks"]
    assert "exclusions come first and a lone * comes last" in entry["answer"]
    assert "*\\EURUSD*" in entry["answer"] and "*/EURUSD*" in entry["answer"]
    assert "never matches" in entry["answer"]
    assert any('"!real-vip*,real*"' in line for line in entry["whatToDo"])


def test_the_fl_recipe_points_to_the_fl_entries():
    recipe = json.dumps(server._RECIPES["mt5_floating_leverage"])
    for name in ("fl_plugin_offline", "fl_rule_no_effect", "fl_rule_masks",
                 "fl_import_replaces_rules"):
        assert f'get_faq(\\"{name}\\")' in recipe, name


# Measured on a v26.11.10 Cloud: an import without a rule deleted it; a file with a
# rejected rule row, a rejected group row, or bad tiers on a stored rule's name changed
# nothing; a file without a SymbolGroups sheet kept the groups.
def test_the_import_entry_says_the_file_replaces_the_rule_set():
    entry = server._FAQ["fl_import_replaces_rules"]
    answer = entry["answer"]
    assert "whole rule set" in answer and "is deleted" in answer
    assert "not added to what is there" in answer
    assert "header only deletes every group" in answer
    assert "without that sheet keeps the groups" in answer
    assert "From Cloud v26.11.6, a file with any row the Cloud rejects changes nothing" in answer
    assert "older Cloud a rejected row counts as absent" in answer


def test_the_import_entry_keeps_a_way_back_and_offers_the_change_by_name():
    todo = " ".join(server._FAQ["fl_import_replaces_rules"]["whatToDo"])
    assert todo.startswith("Before an import, keep the way back: export_floating_leverage(")
    assert "upsert_rules=" in todo and "remove_rules=" in todo
    assert "rowsFailed" in todo and "explicit yes" in todo


@pytest.mark.parametrize("tool", ["import_floating_leverage"])
def test_the_import_tool_points_to_its_entry_in_its_first_gotcha(tool):
    text = _descriptions()[tool]
    assert 'get_faq("fl_import_replaces_rules")' in text
    assert text.index("REPLACES") < text.index('get_faq("fl_import_replaces_rules")')


def test_the_rules_writer_no_longer_says_a_rejected_rule_is_gone_on_every_build():
    text = " ".join(_descriptions()["set_floating_leverage_rules"].split())
    assert "A rejected row: from Cloud v26.11.6 nothing changes; before it that rule is gone" in text


# --- docs/FAQ.md ---------------------------------------------------------------------

def _generator():
    spec = importlib.util.spec_from_file_location("gen_faq_md", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_faq_md_matches_the_generator(tmp_path):
    generated = tmp_path / "FAQ.md"
    subprocess.run([sys.executable, str(GENERATOR), str(ROOT / "server.py"), str(generated)],
                   capture_output=True, text=True, check=True)

    def lines(path: pathlib.Path) -> list[str]:
        return path.read_text(encoding="utf-8").splitlines()

    assert lines(generated) == lines(ROOT / "docs" / "FAQ.md"), \
        "docs/FAQ.md is stale: regenerate it (docs/CONTRIBUTING.md, Development & test workflow)"


def test_the_generator_reads_the_entries_the_server_serves():
    assert _generator().load_faq(str(ROOT / "server.py")) == server._FAQ


def test_the_generated_page_lays_an_entry_out():
    page = _generator().render({"demo_case": {
        "question": "A & B is empty?", "answer": "Because <x>.",
        "whatToDo": ["Ask for <y>.", "Call get_bridges again."]}})
    assert "**1 entry.**" in page
    assert "- [`demo_case`](#demo_case) — A &amp; B is empty?" in page
    assert "\n## demo_case\n\n**A &amp; B is empty?**\n\nBecause &lt;x>.\n\n" \
           "**What to do:**\n\n- Ask for &lt;y>.\n- Call get_bridges again.\n" in page
    # Unescaped, a renderer would take the placeholders for HTML tags and drop them.
    assert "<x>" not in page and "<y>" not in page


def test_the_no_effect_entry_has_the_measured_end_of_a_window():
    answer = server._FAQ["fl_rule_no_effect"]["answer"]
    assert "precision of one minute" not in answer
    assert "MT server's own time, not UTC" in answer
    assert "no longer applies at 13:05:00" in answer
    assert "one second later with changeOnIntervalEnd" in answer


def test_the_masks_entry_says_the_separator_anchors_the_symbols_name():
    # *EURUSDr2* takes smEURUSDr24556; *\EURUSD* takes
    # forex\EURUSDr23456 but not forex\smEURUSD.
    entry = server._FAQ["fl_rule_masks"]
    answer = entry["answer"]
    assert "* also spans the path" in answer
    assert "anchors the start of the symbol's own name" in answer
    assert "but not Forex\\mEURUSD" in answer and "contains EURUSD anywhere" in answer
    assert "mEURUSD, mEURUSDr and xEURUSD.pro included" in " ".join(answer.split())
    assert "*EURUSD* where *\\EURUSD* was meant" in " ".join(entry["whatToDo"])
