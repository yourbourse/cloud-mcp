""""Current state" is never left saved and not applied: the portal offers it only Save &
Apply, one step, and loses its Apply button for a "Current state" saved on its own.

The tools: save_* refuses it (tests/test_bridges.py, tests/test_fix_session_sets.py), apply_*
saves and deploys it in one call. This file checks the paths an agent follows - the recipes,
the FAQ and the hints a write returns - so that none of them ends with a save alone.
"""

import asyncio
import json
import re

import pytest

import server

SAVES = ("save_bridge_profile", "save_fix_session_set_profile")
APPLIES = {"save_bridge_profile": "apply_bridge_profile",
           "save_fix_session_set_profile": "apply_fix_session_set_profile"}
DISCARDS = {"apply_bridge_profile": "discard_bridge_profile_changes",
            "apply_fix_session_set_profile": "discard_fix_session_set_profile_changes"}


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _steps():
    for name, recipe in server._RECIPES.items():
        for number, step in enumerate(recipe["steps"], 1):
            yield f"{name} step {number}", step


@pytest.mark.parametrize("where, step", list(_steps()), ids=lambda v: v if isinstance(v, str) else "")
def test_a_recipe_step_calls_a_save_only_for_a_profile_that_may_wait(where, step):
    for save in SAVES:
        if f"{save}(" in step["do"]:
            assert re.search(r"custom profile|a copy", step["do"]), \
                f"{where}: {save} is called on what may be 'Current state'"


@pytest.mark.parametrize("where, step", list(_steps()), ids=lambda v: v if isinstance(v, str) else "")
def test_a_recipe_step_that_applies_asks_first_and_discards_on_a_no(where, step):
    for apply, discard in DISCARDS.items():
        if f"{apply}(" in step["do"] and "Current state" in step["do"]:
            assert "yes" in step["do"], f"{where}: the apply is not tied to the user's yes"
            assert f"{discard}(" in step["do"], f"{where}: no discard on a no"


def test_no_recipe_says_save_then_ask():
    text = " ".join(_strings(server._RECIPES))
    for save in SAVES:
        assert not re.search(rf"{save}\([^)]*\)[^.]*,? then", text), save
        assert not re.search(rf"{save} and {APPLIES[save]}", text), save
        assert not re.search(rf"{save}, then {APPLIES[save]}", text), save


def test_the_faq_says_current_state_is_saved_only_with_its_apply():
    for name in ("bridge_change_not_live", "fix_change_not_live"):
        text = " ".join(_strings(server._FAQ[name]))
        assert 'get_faq("current_state_saved")' in text
    assert "which runs both steps, so a value saved there is live; through this server they " \
           "are two calls" not in " ".join(_strings(server._FAQ))


def test_the_repair_entry_names_the_reads_and_the_way_out():
    entry = server._FAQ["current_state_saved"]
    what = " ".join(entry["whatToDo"])
    assert 'view="Overrides"' in what
    assert "apply_bridge_profile(" in what and "apply_fix_session_set_profile(" in what
    assert "must not go live" in what
    assert "cannot take a profile below its saved revision" in entry["answer"]
    # A FIX session set has a way out that deploys nothing: the reset of the profile.
    assert "reset_fix_session_set_profile(" in what
    assert "without touching the FIX server" in entry["answer"]


def _tool_texts():
    return {t.name: t.description or "" for t in asyncio.run(server.mcp.list_tools())}


def test_no_tool_description_tells_to_save_then_apply():
    for name, text in _tool_texts().items():
        flat = " ".join(text.split())
        for save in SAVES:
            assert not re.search(rf"{save}(\([^)]*\))? (and|then) {APPLIES[save]}", flat), name
            assert not re.search(rf"{save}(\([^)]*\))?, then {APPLIES[save]}", flat), name


@pytest.mark.parametrize("tool", SAVES)
def test_the_save_tools_take_the_owner_first_and_name_current_state(tool):
    text = _tool_texts()[tool]
    assert '"Current state"' in text and "Refused" in text
    params = list(json.loads(json.dumps(
        next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == tool).inputSchema))
        ["properties"])
    assert params[:3] in (["bridge_id", "profile_id", "revision"],
                          ["fix_session_set_id", "profile_id", "revision"])


def test_the_hint_after_a_write_never_says_to_save_current_state():
    hint = server._next_on_current("apply_bridge_profile(1, 2)",
                                   "discard_bridge_profile_changes(2, 3)")
    assert "save_bridge_profile" not in hint
    assert "explicit yes" in hint and "discard_bridge_profile_changes(2, 3)" in hint


# --- What the user approved is what goes live; what is not this server's is not dropped ---

@pytest.mark.parametrize("where, step", list(_steps()), ids=lambda v: v if isinstance(v, str) else "")
def test_a_recipe_step_that_applies_names_the_revision_the_user_was_shown(where, step):
    for apply in DISCARDS:
        for call in re.findall(rf"{apply}\(([^)]*)\)", step["do"]):
            assert "revision" in call, f"{where}: {apply}({call}) names no revision"


@pytest.mark.parametrize("tool", list(DISCARDS))
def test_an_apply_takes_the_approved_revision_and_says_when_it_refuses(tool):
    listed = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == tool)
    assert "revision" in listed.inputSchema["required"]
    text = " ".join(listed.description.split())
    assert "no longer at `revision`" in text and "a colleague's too" in text


@pytest.mark.parametrize("tool", list(DISCARDS.values()))
def test_a_discard_drops_the_edits_of_others_only_when_told(tool):
    listed = next(t for t in asyncio.run(server.mcp.list_tools()) if t.name == tool)
    assert listed.inputSchema["properties"]["others_too"]["default"] is False
    text = " ".join(listed.description.split())
    assert "not known to be yours" in text and "said to drop them" in text


@pytest.mark.parametrize("recipe", ["bridge_profile_change", "fix_session_set_change"])
def test_the_change_recipes_say_what_an_apply_and_a_discard_do_to_the_edits_of_others(recipe):
    text = " ".join(_strings(server._RECIPES[recipe]))
    assert "deploys every staged edit of the profile, a colleague's from the portal too" in text
    assert "it refuses when the profile holds ones that are not yours" in text
    assert "take back only your own" in text


def test_the_way_from_the_newest_revision_to_the_saved_one_must_be_this_servers():
    profile = {"profileId": 7, "lastRevision": 30, "lastSavedRevision": 10}
    assert server._own_staged("bridge", profile) == (False, [])
    server._note_write("bridge", 7, 10, 20, "first")
    server._note_write("bridge", 7, 20, 30, "second")
    assert server._own_staged("bridge", profile) == (True, ["first", "second"])
    # the same numbers on a FIX session set profile are another profile's
    assert server._own_staged("set", profile) == (False, [])
    # a revision nobody here wrote between the two: 25 was staged by someone else
    server._OWN_WRITES.clear()
    server._note_write("bridge", 7, 10, 20, "first")
    server._note_write("bridge", 7, 25, 30, "second")
    assert server._own_staged("bridge", profile) == (False, ["first", "second"])
    # nothing unsaved: nothing to ask about
    assert server._own_staged("bridge", {**profile, "lastRevision": 10}) == (True, [])
