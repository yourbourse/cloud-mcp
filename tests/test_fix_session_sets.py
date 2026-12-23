"""FIX session set profile tools: what each sends to the Cloud and how it reads the answer.

The request bodies were checked against the Cloud's API, and every guard has a test.
"""

import asyncio
import json

import httpx
import pytest

import server

PROFILE = "/api/v1/config/fix-session-set/profile"
ALL = PROFILE + "/all"
CONFIG = PROFILE + "/configuration"
PARAMETER = PROFILE + "/parameter"
REVISION = PROFILE + "/revision"
SCHEDULE = PROFILE + "/schedule"

SET, PROFILE_ID = 430, 645


def profile(profile_id=PROFILE_ID, last=10873, saved=10873, name="Current state"):
    return {"profileName": name, "created": "2026-04-20T11:47:10+00:00", "isDeleted": False,
            "lastRevision": last, "lastSavedRevision": saved, "profileId": profile_id}


def param(value, string_value="", **over):
    return {"valueType": "Integer", "stringValue": string_value, "value": value,
            "isDefault": True, "isReadOnly": False, "isUnsaved": False, "isChanged": False,
            "errors": [], "hasErrors": False, **over}


SOURCE = {"fixDecimalPlaces": 5, "sessionSources": [
    {"ecnSymbolName": "EURUSD", "sessionType": "QuoteSession", "streamId": 1000}]}


def row(symbol, **params):
    return {"fixSymbolSource": param(None, valueType="CustomType"), "fixSymbol": symbol,
            "fixSymbolDescription": f"{symbol} description" if symbol else None,
            "customParameters": [],
            "isDefault": symbol is None,
            "bidMarkup": param({"quote": 0, "trade": 0}, "0", valueType="CustomType"),
            "hedgingMultiplier": param(0, "0"), "priceBand": param(None, valueType="CustomType"),
            **params}


def configuration(rows, total, sources=None):
    return {"defaults": row(None), "items": rows, "profile": profile(),
            "metaData": {"total": total, "hasMore": False},
            "refs": {"columns": [{"parameterName": "FixSymbol"}],
                     "fixSessionTypes": ["QuoteSession", "TradeSession"],
                     "sources": sources if sources is not None else []}}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


# --- get_fix_session_set_profiles -------------------------------------------------------

def test_profiles_are_listed_by_set_id(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    assert run_tool(server.get_fix_session_set_profiles, SET) == {"items": [profile()]}
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]


# --- get_fix_session_set_configuration --------------------------------------------------

def test_configuration_searches_under_the_field_the_query_has(cloud, run_tool):
    # `coreSymbolSearchTerm` is the bridge query's field; here the Cloud ignored it.
    cloud.on("POST", CONFIG, json_body=configuration([row("EURUSD")], 1))
    run_tool(server.get_fix_session_set_configuration, SET, core_symbol_search="EUR")
    assert cloud.calls == [("POST", CONFIG, {
        "fixSessionSetId": SET, "pagination": {"skip": 0, "take": 100}, "view": "All",
        "fixSymbolSearchTerm": "EUR"})]


def test_configuration_sends_with_source_only_when_it_is_set(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=configuration([], 0))
    run_tool(server.get_fix_session_set_configuration, SET)
    run_tool(server.get_fix_session_set_configuration, SET, with_source=True)
    run_tool(server.get_fix_session_set_configuration, SET, with_source=False)
    assert [c[2].get("withSource", "absent") for c in cloud.calls] == ["absent", True, False]


def test_configuration_computes_has_more(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=configuration([row("A"), row("B")], 5002))
    first = run_tool(server.get_fix_session_set_configuration, SET, take=2)
    last = run_tool(server.get_fix_session_set_configuration, SET, skip=5000, take=2)
    assert first["metaData"] == {"total": 5002, "hasMore": True}   # the Cloud said false
    assert last["metaData"] == {"total": 5002, "hasMore": False}


def test_configuration_refuses_a_view_the_cloud_does_not_have(cloud, run_tool):
    for view in ("Changed", "NonDefault", "all"):
        result = run_tool(server.get_fix_session_set_configuration, SET, view=view)
        assert result == {"error": "view must be 'All' or 'Overrides'"}
    assert cloud.calls == []


def test_configuration_refuses_a_profile_without_its_revision(cloud, run_tool):
    # The Cloud answers 404 "Profile not found" for it.
    result = run_tool(server.get_fix_session_set_configuration, SET, profile_id=PROFILE_ID)
    assert "needs revision" in result["error"]
    assert cloud.calls == []


def test_configuration_names_a_profile_with_its_revision(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=configuration([], 0))
    run_tool(server.get_fix_session_set_configuration, SET, PROFILE_ID, 10873, view="Overrides")
    assert cloud.calls[0][2] == {"fixSessionSetId": SET, "pagination": {"skip": 0, "take": 100},
                                 "view": "Overrides",
                                 "profile": {"profileId": PROFILE_ID, "revision": 10873}}


def test_compact_shape_keeps_what_differs_from_the_default(cloud, run_tool):
    rows = [
        row("AUDCAD"),
        row("EURUSD", fixSymbolSource=param(SOURCE, "FIX Decimal Places: 5", valueType="CustomType")),
        row("XAUUSD", hedgingMultiplier=param(50, "50", isDefault=False),
            priceBand=param(None, "0-10: 1", valueType="CustomType", isDefault=False,
                            isUnsaved=True, hasErrors=True, errors=["Invalid format"]),
            customParameters=[{"name": "P42", "value": "x"}]),
    ]
    cloud.on("POST", CONFIG, json_body=configuration(rows, 3))
    result = run_tool(server.get_fix_session_set_configuration, SET)
    assert result["shape"] == "compact" and "refs" not in result
    assert result["profile"]["profileId"] == PROFILE_ID
    assert result["items"] == [
        {"fixSymbol": "AUDCAD", "fixSymbolDescription": "AUDCAD description"},
        {"fixSymbol": "EURUSD", "source": SOURCE, "fixSymbolDescription": "EURUSD description"},
        {"fixSymbol": "XAUUSD", "fixSymbolDescription": "XAUUSD description",
         "customParameters": {"P42": "x"}, "hedgingMultiplier": 50, "priceBand": "0-10: 1",
         "unsaved": ["priceBand"], "errors": {"priceBand": ["Invalid format"]}},
    ]
    assert [list(r)[0] for r in result["items"]] == ["fixSymbol"] * 3
    # The defaults row keeps every value, set or not.
    assert result["defaults"] == {"bidMarkup": {"quote": 0, "trade": 0}, "hedgingMultiplier": 0,
                                  "priceBand": None}


def test_compact_shape_shows_a_staged_value_equal_to_the_default(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=configuration(
        [row("EURUSD", hedgingMultiplier=param(0, "0", isUnsaved=True))], 1))
    result = run_tool(server.get_fix_session_set_configuration, SET)
    assert result["items"][0]["hedgingMultiplier"] == 0
    assert result["items"][0]["unsaved"] == ["hedgingMultiplier"]


def test_full_shape_counts_the_symbols_of_each_source_unless_verbose(cloud, run_tool):
    sources = [{"name": "1000 (ME Main)", "type": "VirtualLiquidityPool",
                "symbols": ["EURUSD", "XAUUSD", "BTCUSD"], "streamId": 1000}]
    cloud.on("POST", CONFIG, json_body=configuration([row("EURUSD")], 1, sources))
    result = run_tool(server.get_fix_session_set_configuration, SET, shape="full")
    assert result["refs"]["sources"] == [{"name": "1000 (ME Main)", "type": "VirtualLiquidityPool",
                                         "streamId": 1000, "symbolCount": 3}]
    assert result["items"][0]["bidMarkup"]["valueType"] == "CustomType"   # the raw row
    assert result["metaData"]["hasMore"] is False

    cloud.on("POST", CONFIG, json_body=configuration([row("EURUSD")], 1, sources))
    verbose = run_tool(server.get_fix_session_set_configuration, SET, shape="full", verbose=True)
    assert verbose["refs"]["sources"][0]["symbols"] == ["EURUSD", "XAUUSD", "BTCUSD"]


def test_configuration_refuses_an_unknown_shape(cloud, run_tool):
    result = run_tool(server.get_fix_session_set_configuration, SET, shape="summary")
    assert result == {"error": "shape must be 'compact' or 'full'"}
    assert cloud.calls == []


# --- update_ / delete_fix_session_set_parameter -----------------------------------------

def test_update_names_the_symbol_in_the_field_the_command_reads(cloud, run_tool):
    # The command's field is `fixSymbol`. The `coreSymbol` sent before was ignored, and
    # a write without a symbol changes the DEFAULT of the whole set.
    cloud.on("POST", PARAMETER, json_body=profile(last=10900))
    result = run_tool(server.update_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier",
                      "50", "EURUSD")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": PROFILE_ID, "type": "HedgingMultiplier",
                                               "fixSymbol": "EURUSD", "stringValue": "50"})]
    assert result["scope"] == "symbol EURUSD"
    assert result["lastRevision"] == 10900


def test_update_without_a_symbol_says_it_wrote_the_default(cloud, run_tool):
    cloud.on("POST", PARAMETER, json_body=profile(last=10900))
    result = run_tool(server.update_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier", "50")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": PROFILE_ID, "type": "HedgingMultiplier",
                                               "stringValue": "50"})]
    assert result["scope"].startswith("default")


def test_delete_names_the_symbol_in_the_field_the_command_reads(cloud, run_tool):
    cloud.on("DELETE", PARAMETER, json_body=profile(last=10901))
    result = run_tool(server.delete_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier",
                      "EURUSD")
    assert cloud.calls == [("DELETE", PARAMETER, {"profileId": PROFILE_ID,
                                                 "type": "HedgingMultiplier", "fixSymbol": "EURUSD"})]
    assert result["scope"] == "symbol EURUSD"


def test_delete_without_a_symbol_says_it_removed_the_default(cloud, run_tool):
    cloud.on("DELETE", PARAMETER, json_body=profile(last=10901))
    result = run_tool(server.delete_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier")
    assert cloud.calls == [("DELETE", PARAMETER, {"profileId": PROFILE_ID,
                                                 "type": "HedgingMultiplier"})]
    assert result["scope"].startswith("default")


@pytest.mark.parametrize("tool, method, args", [
    (server.update_fix_session_set_parameter, "POST", (99999999, "HedgingMultiplier", "0")),
    (server.delete_fix_session_set_parameter, "DELETE", (99999999, "HedgingMultiplier")),
])
def test_parameter_write_explains_the_bare_500(cloud, tool, method, args):
    # An unknown profile id answers so.
    cloud.on(method, PARAMETER, status=500, json_body={"status": 500, "traceId": "00-a-b-00"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(tool, *args)
    assert "profile_id does not exist" in str(raised.value)


def test_parameter_write_adds_no_hint_to_a_400(cloud):
    cloud.on("POST", PARAMETER, status=400,
             json_body={"detail": "Specified value abc is not a valid integer."})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.update_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier", "abc",
                "EURUSD")
    assert "not a valid integer" in str(raised.value)
    assert "hint" not in str(raised.value)


# --- save_fix_session_set_profile -------------------------------------------------------

NIGHT = "Night spreads"  # a custom profile: saved but not applied is normal there


def test_save_returns_the_revision_info_without_the_configuration_echo(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT, last=10900)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=10900, saved=10900, name=NIGHT),
                                          "configuration": {"symbolParameterOverrides": ["..."]}})
    result = run_tool(server.save_fix_session_set_profile, SET, PROFILE_ID, 10900)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", REVISION, {"profileId": PROFILE_ID, "revision": 10900})]
    assert "apply_fix_session_set_profile" in result["next"]
    assert "explicit yes" in result.pop("next")
    assert result == {"saved": True, "profile": profile(last=10900, saved=10900, name=NIGHT)}


def test_save_warns_when_an_older_revision_became_the_saved_one(cloud, run_tool):
    # The Cloud accepts it; the next apply would deploy the older configuration.
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT, last=10900)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=10900, saved=10873)})
    result = run_tool(server.save_fix_session_set_profile, SET, PROFILE_ID, 10873)
    assert "older than lastRevision 10900" in result["warning"]


def test_save_verbose_returns_the_clouds_answer(cloud, run_tool):
    answer = {"profile": profile(name=NIGHT), "configuration": {"defaultParameters": []}}
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT)]})
    cloud.on("POST", REVISION, json_body=answer)
    assert run_tool(server.save_fix_session_set_profile, SET, PROFILE_ID, 10873,
                    verbose=True) == answer


@pytest.mark.parametrize("name", ["Current state", "__DEFAULT_PROFILE"])
def test_save_refuses_current_state_and_names_the_one_step_way(cloud, run_tool, name):
    cloud.on("POST", ALL, json_body={"items": [profile(name=name, last=10900)]})
    result = run_tool(server.save_fix_session_set_profile, SET, PROFILE_ID, 10900)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]  # nothing saved
    assert "Nothing was sent" in result["error"]
    assert f"apply_fix_session_set_profile({SET}, {PROFILE_ID}, revision=10900)" in result["error"]
    assert f"discard_fix_session_set_profile_changes({SET}, {PROFILE_ID})" in result["error"]


def test_save_refuses_a_profile_of_another_set(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT)]})
    result = run_tool(server.save_fix_session_set_profile, SET, 642, 10900)
    assert "not a profile of session set 430" in result["error"]
    assert len(cloud.calls) == 1


# --- apply_fix_session_set_profile ------------------------------------------------------

def test_apply_checks_the_profile_belongs_to_the_set_then_sends_no_set_id(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", SCHEDULE, json_body={"operationId": "op-1", "status": "Pending"})
    result = run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10873, "run 1")
    # The command takes no session set: the target is the profile's own.
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", SCHEDULE, {"profileId": PROFILE_ID, "runName": "run 1"})]
    assert result == {"operationId": "op-1", "status": "Pending"}


def test_apply_on_current_state_saves_the_approved_revision_then_deploys_it(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=10900, saved=10900)})
    cloud.on("POST", SCHEDULE, json_body={"operationId": "op-1", "status": "Pending"})
    result = run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10900, "one step")
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", REVISION, {"profileId": PROFILE_ID, "revision": 10900}),
                           ("POST", SCHEDULE, {"profileId": PROFILE_ID, "runName": "one step"})]
    assert result == {"operationId": "op-1", "status": "Pending", "saved": {"revision": 10900}}


@pytest.mark.parametrize("name", ["Current state", "__DEFAULT_PROFILE"])
@pytest.mark.parametrize("now", [10901, 10873, 10950])
def test_apply_on_current_state_refuses_when_the_profile_changed_after_the_yes(
        cloud, run_tool, name, now):
    # The user approved revision 10900. Since then someone staged another edit (10901), the
    # edits were dropped (10873), or an apply renumbered the profile (10950).
    cloud.on("POST", ALL, json_body={"items": [profile(name=name, last=now,
                                                       saved=min(now, 10873))]})
    result = run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10900)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]
    assert f"at revision {now}, not at 10900" in result["error"]
    assert "Nothing was sent" in result["error"]
    assert f"get_fix_session_set_configuration({SET}, view=\"Overrides\")" in result["error"]
    assert result["profile"]["lastRevision"] == now


def test_apply_on_current_state_with_nothing_staged_saves_nothing(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", SCHEDULE, json_body={"operationId": "op-1", "status": "Pending"})
    run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10873)
    assert [c[1] for c in cloud.calls] == [ALL, SCHEDULE]


def test_apply_on_current_state_deploys_nothing_when_the_save_is_refused(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    cloud.on("POST", REVISION, status=400, json_body={"detail": "Profile is locked"})
    result = run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10900)
    assert "nothing was deployed" in result["error"]
    assert SCHEDULE not in [c[1] for c in cloud.calls]


def test_apply_on_a_custom_profile_deploys_the_saved_revision_only(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT, last=10900, saved=10873)]})
    cloud.on("POST", SCHEDULE, json_body={"operationId": "op-1", "status": "Pending"})
    run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10873)
    assert [c[1] for c in cloud.calls] == [ALL, SCHEDULE]


@pytest.mark.parametrize("revision, reason", [
    (10900, f"save_fix_session_set_profile({SET}, {PROFILE_ID}, 10900) first"),
    (10850, "the profile was saved again since"),
])
def test_apply_on_a_custom_profile_refuses_a_revision_that_is_not_the_saved_one(
        cloud, run_tool, revision, reason):
    cloud.on("POST", ALL, json_body={"items": [profile(name=NIGHT, last=10900, saved=10873)]})
    result = run_tool(server.apply_fix_session_set_profile, SET, PROFILE_ID, revision)
    assert "saved revision, 10873" in result["error"] and reason in result["error"]
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]


def test_apply_sends_nothing_for_a_profile_of_another_set(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    result = run_tool(server.apply_fix_session_set_profile, SET, 642, 10873)
    assert "not a profile of session set 430" in result["error"]
    assert result["profilesOfSet"] == [{"profileId": PROFILE_ID, "profileName": "Current state"}]
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]


def test_apply_sends_nothing_for_a_set_without_profiles(cloud):
    cloud.on("POST", ALL, json_body={"items": []})
    result = json.loads(run_raw(server.apply_fix_session_set_profile, SET, PROFILE_ID, 10873))
    assert result["profilesOfSet"] == []
    assert len(cloud.calls) == 1
