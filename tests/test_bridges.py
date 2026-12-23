"""MT4 bridge / MT5 gateway tools: what each sends to the Cloud and how it reads the answer.

Every request body here was checked against the Cloud's API, and every guard has a test.
"""

import asyncio
import json

import httpx
import pytest

import server

BRIDGE = "/api/v1/config/bridge"
ALL = BRIDGE + "/all"
STATUSES = BRIDGE + "/statuses"
HEDGING = BRIDGE + "/hedging"
PROFILES = BRIDGE + "/profile/all"
CONFIG = BRIDGE + "/profile/configuration"
PARAMETER = BRIDGE + "/profile/parameter"
POOL = PARAMETER + "/liquidity-pool"
REVISION = BRIDGE + "/profile/revision"
DETAILS = BRIDGE + "/profile/details"
SCHEDULE = BRIDGE + "/profile/schedule"
PAST_RUNS = BRIDGE + "/profile/past-runs"

TOKEN = "s3cr3t+Token/Value="
ALL_STATUSES = ["Unknown", "Pending", "InProgress", "Completed", "Failed",
                "Scheduled", "Canceled", "Disabled"]


def profile(profile_id=17713, bridge_id=91515, last=40375, saved=40375, name="Current state"):
    return {"bridgeId": bridge_id, "profileName": name, "isDeleted": False,
            "lastRevision": last, "lastSavedRevision": saved, "profileId": profile_id}


def page(rows, total, has_more=False):
    return {"metaData": {"total": total, "hasMore": has_more}, "items": rows}


def param(value, **over):
    return {"valueType": "Integer", "value": value, "isDefault": True, **over}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


# --- get_bridges ------------------------------------------------------------------------

def test_bridges_masks_the_coverage_plugin_tokens_in_refs(cloud):
    cloud.on("POST", ALL, json_body={
        "items": [{"id": "91515", "senderId": "1000000000000001", "type": "MT5",
                   "coveragePluginIds": [144, 145]}],
        "metaData": {"total": 1, "hasMore": False},
        "refs": {"coveragePlugins": [{"coveragePluginId": 144, "token": TOKEN},
                                     {"coveragePluginId": 145, "token": TOKEN}]}})
    text = run_raw(server.get_bridges)
    result = json.loads(text)
    assert TOKEN not in text
    assert [p["token"] for p in result["refs"]["coveragePlugins"]] == ["***", "***"]
    assert result["maskedTokens"] == 2
    assert result["items"][0]["coveragePluginIds"] == [144, 145]


@pytest.mark.parametrize("refs", [None, {}, {"coveragePlugins": None}, {"coveragePlugins": []}])
def test_bridges_without_plugins_is_returned_as_it_came(cloud, run_tool, refs):
    answer = {"items": [{"id": "91513", "type": "MT4"}], "refs": refs}
    cloud.on("POST", ALL, json_body=answer)
    assert run_tool(server.get_bridges) == answer


# --- get_bridge_statuses ----------------------------------------------------------------

def test_statuses_names_the_ids_the_cloud_dropped(cloud, run_tool):
    cloud.on("POST", STATUSES, json_body=page([{"senderId": "91513", "status": "Online"}], 1))
    result = run_tool(server.get_bridge_statuses, [91513, 999, 91485])
    assert cloud.calls == [("POST", STATUSES, {"bridgeIds": [91513, 999, 91485]})]
    assert result["notReturned"] == [999, 91485]
    assert [row["senderId"] for row in result["items"]] == ["91513"]


def test_statuses_with_every_id_answered_has_no_not_returned(cloud, run_tool):
    cloud.on("POST", STATUSES, json_body=page([{"senderId": "91513", "status": "Online"},
                                               {"senderId": "91515", "status": "Offline"}], 2))
    assert "notReturned" not in run_tool(server.get_bridge_statuses, [91513, 91515])


# --- get_bridge_profiles ----------------------------------------------------------------

def test_profiles_asks_by_bridge_id(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile()]})
    assert run_tool(server.get_bridge_profiles, 91515) == {"items": [profile()]}
    assert cloud.calls == [("POST", PROFILES, {"bridgeId": 91515})]


# --- get_bridge_configuration -----------------------------------------------------------

def test_configuration_reads_current_state_with_every_symbol_by_default(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=page([], 0))
    run_tool(server.get_bridge_configuration, 91515)
    assert cloud.calls == [("POST", CONFIG, {"bridgeId": 91515, "view": "All",
                                             "pagination": {"skip": 0, "take": 20}})]


def test_configuration_sends_the_filters(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=page([], 0))
    run_tool(server.get_bridge_configuration, 91515, profile_id=17713, revision=40375,
             core_symbol_search="eur", view="Overrides", skip=40, take=10)
    assert cloud.calls == [("POST", CONFIG, {
        "bridgeId": 91515, "view": "Overrides", "pagination": {"skip": 40, "take": 10},
        "profile": {"profileId": 17713, "revision": 40375}, "coreSymbolSearchTerm": "eur"})]


def test_configuration_refuses_a_profile_without_its_revision(cloud, run_tool):
    result = run_tool(server.get_bridge_configuration, 91515, profile_id=17713)
    assert "revision" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("view", ["Changed", "NonDefault", "all", ""])
def test_configuration_refuses_an_unknown_view(cloud, run_tool, view):
    assert "view" in run_tool(server.get_bridge_configuration, 91515, view=view)["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("shape", ["compact", "summary", "full"])
def test_configuration_says_when_rows_are_left(cloud, run_tool, shape):
    rows = [{"coreSymbol": "EURUSD", "askMarkup": param(0)},
            {"coreSymbol": "GBPUSD", "askMarkup": param(0)}]
    cloud.on("POST", CONFIG, json_body=page(rows, 112))       # the Cloud: hasMore false
    result = run_tool(server.get_bridge_configuration, 91515, take=2, shape=shape)
    assert result["metaData"] == {"total": 112, "hasMore": True}
    assert len(result["items"]) == 2


def test_configuration_on_the_last_page_has_no_more(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=page([{"coreSymbol": "ZARJPY"}], 112))
    result = run_tool(server.get_bridge_configuration, 91515, skip=111, take=20)
    assert result["metaData"] == {"total": 112, "hasMore": False}


def test_configuration_compact_keeps_values_and_names_the_changed_ones(cloud, run_tool):
    row = {"coreSymbol": "EURUSD", "isActive": True,
           "askMarkup": param(5, isDefault=False, isUnsaved=True),
           "bidMarkup": param(0),
           "randomMarkup": {"valueType": "CustomType", "value": {"ranges": []}, "isDefault": True}}
    cloud.on("POST", CONFIG, json_body={**page([row], 1), "profile": profile(),
                                        "defaults": {"askMarkup": param(0)}})
    result = run_tool(server.get_bridge_configuration, 91515)
    assert result["items"] == [{"coreSymbol": "EURUSD", "isActive": True, "askMarkup": 5,
                                "bidMarkup": 0, "nonDefault": ["askMarkup"],
                                "unsaved": ["askMarkup"]}]
    assert result["profile"]["lastRevision"] == 40375


def test_configuration_names_the_parameters_no_row_has(cloud, run_tool):
    # A name that matches nothing used to be dropped without a word.
    cloud.on("POST", CONFIG, json_body=page([{"coreSymbol": "EURUSD", "askMarkup": param(0)}], 1))
    result = run_tool(server.get_bridge_configuration, 4242, parameters=["AskMarkup", "Markupp"])
    assert result["items"] == [{"coreSymbol": "EURUSD", "askMarkup": 0}]
    assert result["parametersNotFound"] == ["Markupp"]


def test_configuration_finds_the_symbol_mapping_by_its_api_type(cloud, run_tool):
    mapping = {"valueType": "CustomType", "isDefault": False,
               "value": {"symbolMappings": [{"takerSymbol": "EURUSDm"}]}}
    cloud.on("POST", CONFIG, json_body=page(
        [{"coreSymbol": "EURUSD", "takerSymbolMapping": mapping}], 1))
    result = run_tool(server.get_bridge_configuration, 4242, parameters=["MtSymbolNames"])
    assert "takerSymbolMapping" in result["items"][0] and "parametersNotFound" not in result


def test_configuration_says_nothing_about_names_when_there_is_no_row(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=page([], 0))
    result = run_tool(server.get_bridge_configuration, 4242, parameters=["askMarkup"])
    assert "parametersNotFound" not in result


def test_configuration_of_an_offline_bridge_points_to_the_faq(cloud):
    cloud.on("POST", CONFIG, status=500, json_body={"status": 500, "traceId": "t"})
    with pytest.raises(httpx.HTTPStatusError, match=r'get_faq\("bridge_offline"\)'):
        run_raw(server.get_bridge_configuration, 4242)


def test_configuration_keeps_the_display_name_of_the_pool_alone(cloud, run_tool):
    """The Cloud puts a CustomType's own text in stringValue; only the pool's is a name.

    The pool parameter is a reference, so its stringValue names the pool it points at
    and is kept. Every other CustomType holds its whole content in `value`, and its
    stringValue is that content as text: adding it as `name` made the MT symbol mapping
    read one way through this tool and another through set_bridge_symbol_mapping.
    """
    pool = {"valueType": "CustomType", "isDefault": False,
            "stringValue": "1000 (Alice ME)",
            "value": {"matchingEngineId": 202, "liquidityPoolId": 1000, "baseStreamId": 1}}
    mapping = {"valueType": "CustomType", "isDefault": False,
               "stringValue": "EURUSDm\n\nEURUSDx\n",
               "value": {"symbolMappings": [{"takerSymbol": "EURUSDm"},
                                            {"takerSymbol": "EURUSDx"}]}}
    row = {"coreSymbol": "EURUSD", "isActive": True,
           "virtualLiquidityPool": pool, "takerSymbolMapping": mapping}
    cloud.on("POST", CONFIG, json_body={**page([row], 1), "profile": profile()})
    result = run_tool(server.get_bridge_configuration, 91513)
    item = result["items"][0]
    assert item["virtualLiquidityPool"] == {"name": "1000 (Alice ME)", "matchingEngineId": 202,
                                            "liquidityPoolId": 1000, "baseStreamId": 1}
    assert item["takerSymbolMapping"] == {"symbolMappings": [{"takerSymbol": "EURUSDm"},
                                                             {"takerSymbol": "EURUSDx"}]}


def test_configuration_explains_a_bare_500(cloud):
    cloud.on("POST", CONFIG, status=500, json_body={"status": 500, "traceId": "00-abc"})
    with pytest.raises(httpx.HTTPStatusError, match="Offline") as error:
        asyncio.run(server.get_bridge_configuration(91515))
    assert "500 Internal Server Error" in str(error.value)
    assert error.value.response.status_code == 500


def test_configuration_leaves_other_errors_as_they_are(cloud):
    cloud.on("POST", CONFIG, status=404, json_body={"detail": "Profile with id=1 not found"})
    with pytest.raises(httpx.HTTPStatusError) as error:
        asyncio.run(server.get_bridge_configuration(91515))
    assert "Profile with id=1 not found" in str(error.value)
    assert "Offline" not in str(error.value)


# --- update_bridge_parameter / delete_bridge_parameter ----------------------------------

def test_update_parameter_for_a_symbol(cloud, run_tool):
    cloud.on("POST", PARAMETER, json_body=profile(last=40376))
    result = run_tool(server.update_bridge_parameter, 17713, "AskMarkup", "10", "EURUSD")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": 17713, "type": "AskMarkup",
                                                "stringValue": "10", "coreSymbol": "EURUSD"})]
    assert result["lastRevision"] == 40376


def test_update_parameter_without_a_symbol_sets_the_default(cloud, run_tool):
    cloud.on("POST", PARAMETER, json_body=profile())
    run_tool(server.update_bridge_parameter, 17713, "MinimumSpread", "3")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": 17713, "type": "MinimumSpread",
                                                "stringValue": "3"})]


@pytest.mark.parametrize("parameter_type, sent", [
    ("MaximumSpread", "2147483647"),
    ("MaximumVolume", "21474836.47"),
    ("BBookMinQuantityThreshold", "21474836.47"),
    ("maximumspread", "2147483647"),     # the type in any letter case
    ("AskMarkup", " maximum "),          # a type without a maximum: sent as given
])
def test_update_parameter_translates_the_word_maximum(cloud, run_tool, parameter_type, sent):
    cloud.on("POST", PARAMETER, json_body=profile())
    run_tool(server.update_bridge_parameter, 17713, parameter_type, " maximum ")
    assert cloud.calls[0][2]["stringValue"] == sent


def test_delete_parameter_sends_a_delete_with_a_body(cloud, run_tool):
    cloud.on("DELETE", PARAMETER, json_body=profile(last=40377))
    result = run_tool(server.delete_bridge_parameter, 17713, "AskMarkup", "EURUSD")
    assert cloud.calls == [("DELETE", PARAMETER, {"profileId": 17713, "type": "AskMarkup",
                                                  "coreSymbol": "EURUSD"})]
    assert result["lastRevision"] == 40377


# --- set / remove_bridge_symbol_liquidity_pool ------------------------------------------

def pool_body(symbol):
    return {"profileId": 17713, "coreSymbol": symbol,
            "bridgeParameter": {"valueType": "CustomType", "isDefault": False, "isReadOnly": False,
                                "value": {"matchingEngineId": 91502, "liquidityPoolId": 1000,
                                          "baseStreamId": 1}}}


def test_set_pool_writes_one_symbol_per_request_and_folds_the_answers(cloud, run_tool):
    cloud.on("POST", POOL, json_body=profile(last=40376))
    cloud.on("POST", POOL, status=404,
             json_body={"detail": "Symbol with name=NOPE not found in liquidity pool with id=1000"})
    cloud.on("POST", POOL, json_body=profile(last=40377))
    result = run_tool(server.set_bridge_symbol_liquidity_pool, 17713,
                      ["EURUSD", "NOPE", "GBPUSD"], 91502, 1000)
    assert cloud.calls == [("POST", POOL, pool_body(s)) for s in ("EURUSD", "NOPE", "GBPUSD")]
    assert result["done"] == 2
    assert result["profile"]["lastRevision"] == 40377
    assert [f["coreSymbol"] for f in result["failed"]] == ["NOPE"]
    assert result["failed"][0]["httpStatus"] == 404
    assert "notAttempted" not in result


def test_set_pool_stops_when_the_cloud_stops_answering(cloud, run_tool):
    def handler(request):
        if request.url.path == DETAILS:  # the read before the first write
            return httpx.Response(200, json={"profile": profile()})
        cloud.requests.append(request)
        if json.loads(request.content)["coreSymbol"] == "GBPUSD":
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json=profile(last=40376))

    cloud.handler = handler
    result = run_tool(server.set_bridge_symbol_liquidity_pool, 17713,
                      ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD"], 91502, 1000)
    assert [c[2]["coreSymbol"] for c in cloud.calls] == ["EURUSD", "GBPUSD"]
    assert result["done"] == 1 and result["profile"]["lastRevision"] == 40376
    assert result["failed"] == [{"coreSymbol": "GBPUSD", "httpStatus": None,
                                 "body": "no answer from the Cloud (ReadTimeout): this write "
                                         "may or may not have been staged"}]
    assert result["notAttempted"] == ["USDJPY", "AUDUSD"]


def test_remove_pool_deletes_by_default(cloud, run_tool):
    cloud.on("DELETE", POOL, json_body=profile(last=40376))
    result = run_tool(server.remove_bridge_symbol_liquidity_pool, 17713, ["EURUSD"])
    assert cloud.calls == [("DELETE", POOL, {"profileId": 17713, "coreSymbol": "EURUSD"})]
    assert result["done"] == 1


def test_remove_pool_reset_posts_to_the_reset_path(cloud, run_tool):
    cloud.on("POST", POOL + "/reset", json_body=profile(last=40376))
    run_tool(server.remove_bridge_symbol_liquidity_pool, 17713, ["EURUSD"], mode="reset")
    assert cloud.calls == [("POST", POOL + "/reset", {"profileId": 17713, "coreSymbol": "EURUSD"})]


def test_remove_pool_refuses_an_unknown_mode(cloud, run_tool):
    assert "mode" in run_tool(server.remove_bridge_symbol_liquidity_pool, 17713, ["EURUSD"],
                              mode="clear")["error"]
    assert cloud.requests == []


# --- discard_bridge_profile_changes / save_bridge_profile -------------------------------

def test_discard_returns_the_profile_without_the_configuration_echo(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body={"profile": profile()})
    cloud.on("DELETE", REVISION, json_body={"profile": profile(), "configuration": {"big": "x" * 500}})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert cloud.calls == [("POST", DETAILS, {"profileId": 17713}),
                           ("DELETE", REVISION, {"profileId": 17713, "revision": 40375})]
    assert result == {"httpStatus": 200, "ok": True, "profile": profile()}


def test_discard_returns_a_refusal_instead_of_raising(cloud, run_tool):
    refusal = {"status": 400, "detail": "Profile is locked"}
    cloud.on("POST", DETAILS, json_body={"profile": profile()})
    cloud.on("DELETE", REVISION, status=400, json_body=refusal)
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert result == {"httpStatus": 400, "ok": False, "body": refusal}


@pytest.mark.parametrize("revision", [40380, 40378, 40000])
def test_discard_refuses_a_revision_that_is_not_the_saved_one(cloud, run_tool, revision):
    # Above the saved one the Cloud would keep it AND make it the saved revision - a save of
    # "Current state" on its own; below it the Cloud refuses.
    cloud.on("POST", DETAILS, json_body={"profile": profile(last=40380, saved=40375)})
    result = run_tool(server.discard_bridge_profile_changes, 17713, revision)
    assert "lastSavedRevision, 40375" in result["error"] and "Nothing was sent" in result["error"]
    assert result["profile"]["lastRevision"] == 40380
    assert [c[1] for c in cloud.calls] == [DETAILS]


def test_discard_refuses_a_profile_it_cannot_read(cloud, run_tool):
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert "could not be read" in result["error"] and cloud.calls == []


def stage(cloud, run_tool, before, after, saved=40375, symbol="EURUSD"):
    """One update_bridge_parameter that takes the profile from revision `before` to `after`."""
    cloud.now("POST", DETAILS, json_body={"profile": profile(last=before, saved=saved)})
    cloud.now("POST", PARAMETER, json_body=profile(last=after, saved=saved))
    return run_tool(server.update_bridge_parameter, 17713, "AskMarkup", "10", symbol)


def test_discard_drops_the_edits_when_every_one_is_this_servers(cloud, run_tool):
    assert "othersStaged" not in stage(cloud, run_tool, 40375, 40376)
    assert "othersStaged" not in stage(cloud, run_tool, 40376, 40379, symbol="GBPUSD")
    cloud.now("POST", DETAILS, json_body={"profile": profile(last=40379, saved=40375)})
    cloud.on("DELETE", REVISION, json_body={"profile": profile()})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert result["ok"] is True
    assert cloud.calls[-1] == ("DELETE", REVISION, {"profileId": 17713, "revision": 40375})
    # what was dropped is no longer listed as this server's when the profile is staged again
    assert server._own_staged("bridge", profile(last=40381, saved=40375)) == (False, [])


def test_discard_refuses_when_someone_staged_an_edit_before_this_servers(cloud, run_tool):
    # 40380 is an edit a colleague staged in the portal; this server's write came after it.
    staged = stage(cloud, run_tool, 40380, 40381)
    assert "not known to be yours" in staged["othersStaged"]
    cloud.now("POST", DETAILS, json_body={"profile": profile(last=40381, saved=40375)})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert "not known to be yours" in result["error"] and "Nothing was sent" in result["error"]
    assert "reset_bridge_parameter(" in result["error"] and "others_too=True" in result["error"]
    assert result["yours"] == ["AskMarkup - EURUSD"]
    assert "DELETE" not in [c[0] for c in cloud.calls]
    # the user, shown the colleague's edit as well, says to drop both
    cloud.on("DELETE", REVISION, json_body={"profile": profile()})
    assert run_tool(server.discard_bridge_profile_changes, 17713, 40375, others_too=True)["ok"]


def test_discard_refuses_when_someone_staged_an_edit_after_this_servers(cloud, run_tool):
    stage(cloud, run_tool, 40375, 40376)
    cloud.now("POST", DETAILS, json_body={"profile": profile(last=40378, saved=40375)})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert "not known to be yours" in result["error"]
    assert result["yours"] == ["AskMarkup - EURUSD"]
    assert "DELETE" not in [c[0] for c in cloud.calls]


def test_discard_refuses_staged_edits_this_server_does_not_remember(cloud, run_tool):
    # After a restart nothing is known to be this server's: it asks before dropping it.
    cloud.on("POST", DETAILS, json_body={"profile": profile(last=40376, saved=40375)})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375)
    assert "before it was last restarted" in result["error"] and result["yours"] == []
    assert [c[1] for c in cloud.calls] == [DETAILS]


def test_discard_drops_the_edits_of_others_when_the_user_said_so(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body={"profile": profile(last=40380, saved=40375)})
    cloud.on("DELETE", REVISION, json_body={"profile": profile()})
    result = run_tool(server.discard_bridge_profile_changes, 17713, 40375, others_too=True)
    assert result["ok"] is True
    assert cloud.calls[-1] == ("DELETE", REVISION, {"profileId": 17713, "revision": 40375})


def test_the_pool_writes_are_remembered_one_after_the_other(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body={"profile": profile()})
    cloud.on("POST", POOL, json_body=profile(last=40376))
    cloud.on("POST", POOL, json_body=profile(last=40377))
    result = run_tool(server.set_bridge_symbol_liquidity_pool, 17713, ["EURUSD", "GBPUSD"],
                      91502, 1000)
    assert "othersStaged" not in result
    assert server._own_staged("bridge", profile(last=40377)) == (
        True, ["primary pool - EURUSD", "primary pool - GBPUSD"])


NIGHT = "Night spreads"  # a custom profile: saved but not applied is normal there


def test_save_returns_the_revision_info_only(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(name=NIGHT, last=40380)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=40380, saved=40380, name=NIGHT),
                                          "configuration": {"big": "x" * 500}})
    result = run_tool(server.save_bridge_profile, 91515, 17713, 40380)
    assert cloud.calls == [("POST", PROFILES, {"bridgeId": 91515}),
                           ("POST", REVISION, {"profileId": 17713, "revision": 40380})]
    assert "apply_bridge_profile" in result["next"] and "explicit yes" in result.pop("next")
    assert result == {"saved": True, "profile": profile(last=40380, saved=40380, name=NIGHT)}


def test_save_warns_when_an_older_revision_became_the_saved_one(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(name=NIGHT, last=40380)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=40380, saved=40377)})
    result = run_tool(server.save_bridge_profile, 91515, 17713, 40377)
    assert "40377" in result["warning"] and "40380" in result["warning"]
    assert result["saved"] is True


def test_save_refuses_current_state_and_names_the_one_step_way(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(last=40380, saved=40375)]})
    result = run_tool(server.save_bridge_profile, 91515, 17713, 40380)
    assert [c[1] for c in cloud.calls] == [PROFILES]  # nothing saved
    assert "Nothing was sent" in result["error"]
    assert "apply_bridge_profile(91515, 17713, revision=40380)" in result["error"]
    assert "discard_bridge_profile_changes(17713, 40375)" in result["error"]
    assert "custom profile" in result["error"]


def test_save_refuses_a_profile_of_another_bridge(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [
        profile(17713), profile(17800, bridge_id=91513, name=NIGHT)]})
    result = run_tool(server.save_bridge_profile, 91515, 17800, 40380)
    assert "not a profile of bridge 91515" in result["error"]
    assert [c[1] for c in cloud.calls] == [PROFILES]


# --- apply_bridge_profile ---------------------------------------------------------------

OPERATION = {"operationId": "aaaaaaaa-0000-4000-8000-000000000002", "status": "Pending",
             "created": "2026-10-08T19:00:00+00:00"}


def test_apply_checks_the_profile_then_schedules_it_without_a_bridge_id(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile()]})
    cloud.on("POST", SCHEDULE, json_body=OPERATION)
    result = run_tool(server.apply_bridge_profile, 91515, 17713, 40375, "audit run")
    assert cloud.calls == [("POST", PROFILES, {"bridgeId": 91515}),
                           ("POST", SCHEDULE, {"profileId": 17713, "runName": "audit run"})]
    assert result == OPERATION


def test_apply_on_current_state_saves_the_approved_revision_then_deploys_it(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(last=40380, saved=40375)]})
    cloud.on("POST", REVISION, json_body={"profile": profile(last=40380, saved=40380)})
    cloud.on("POST", SCHEDULE, json_body=OPERATION)
    result = run_tool(server.apply_bridge_profile, 91515, 17713, 40380, "one step")
    assert cloud.calls == [("POST", PROFILES, {"bridgeId": 91515}),
                           ("POST", REVISION, {"profileId": 17713, "revision": 40380}),
                           ("POST", SCHEDULE, {"profileId": 17713, "runName": "one step"})]
    assert result == {**OPERATION, "saved": {"revision": 40380}}


@pytest.mark.parametrize("now", [40381, 40375, 40390])
def test_apply_on_current_state_refuses_when_the_profile_changed_after_the_yes(cloud, run_tool, now):
    # The user approved revision 40380. Since then someone staged another edit (40381), the
    # edits were dropped (40375), or an apply renumbered the profile (40390): none of it is
    # what the user saw, so nothing is saved and nothing is deployed.
    cloud.on("POST", PROFILES, json_body={"items": [profile(last=now, saved=min(now, 40375))]})
    result = run_tool(server.apply_bridge_profile, 91515, 17713, 40380)
    assert cloud.calls == [("POST", PROFILES, {"bridgeId": 91515})]
    assert f"at revision {now}, not at 40380" in result["error"]
    assert "Nothing was sent" in result["error"] and "ask" not in result  # one message
    assert "get_bridge_configuration(91515, view=\"Overrides\")" in result["error"]
    assert result["profile"]["lastRevision"] == now


def test_apply_on_current_state_with_nothing_staged_saves_nothing(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile()]})
    cloud.on("POST", SCHEDULE, json_body=OPERATION)
    assert run_tool(server.apply_bridge_profile, 91515, 17713, 40375) == OPERATION
    assert [c[1] for c in cloud.calls] == [PROFILES, SCHEDULE]


def test_apply_on_current_state_deploys_nothing_when_the_save_is_refused(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(last=40380, saved=40375)]})
    cloud.on("POST", REVISION, status=400, json_body={"detail": "Profile is locked"})
    result = run_tool(server.apply_bridge_profile, 91515, 17713, 40380)
    assert "nothing was deployed" in result["error"] and result["httpStatus"] == 400
    assert SCHEDULE not in [c[1] for c in cloud.calls]


def test_apply_on_a_custom_profile_deploys_the_saved_revision_only(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile(name=NIGHT, last=40380, saved=40375)]})
    cloud.on("POST", SCHEDULE, json_body=OPERATION)
    assert run_tool(server.apply_bridge_profile, 91515, 17713, 40375) == OPERATION
    assert [c[1] for c in cloud.calls] == [PROFILES, SCHEDULE]


@pytest.mark.parametrize("revision, reason", [
    (40380, "save_bridge_profile(91515, 17713, 40380) first"),  # staged, not saved
    (40370, "the profile was saved again since"),
])
def test_apply_on_a_custom_profile_refuses_a_revision_that_is_not_the_saved_one(
        cloud, run_tool, revision, reason):
    cloud.on("POST", PROFILES, json_body={"items": [profile(name=NIGHT, last=40380, saved=40375)]})
    result = run_tool(server.apply_bridge_profile, 91515, 17713, revision)
    assert "saved revision, 40375" in result["error"] and reason in result["error"]
    assert [c[1] for c in cloud.calls] == [PROFILES]


def test_apply_refuses_a_profile_of_another_bridge(cloud, run_tool):
    # bridge/profile/all also lists the custom-named profiles of the client's other bridges
    cloud.on("POST", PROFILES, json_body={"items": [
        profile(17713, bridge_id=91515),
        profile(17800, bridge_id=91513, name="Night spreads")]})
    result = run_tool(server.apply_bridge_profile, 91515, 17800, 40375)
    assert "17800" in result["error"] and "91515" in result["error"]
    assert result["profilesOfBridge"] == [{"profileId": 17713, "profileName": "Current state"}]
    assert [c[1] for c in cloud.calls] == [PROFILES]


def test_apply_refuses_an_unknown_profile(cloud, run_tool):
    cloud.on("POST", PROFILES, json_body={"items": [profile()]})
    assert "error" in run_tool(server.apply_bridge_profile, 91515, 999, 40375)
    assert [c[1] for c in cloud.calls] == [PROFILES]


def test_apply_does_not_schedule_when_the_bridge_is_not_readable(cloud):
    cloud.on("POST", PROFILES, status=403, json_body={"detail": "No access"})
    with pytest.raises(httpx.HTTPStatusError, match="No access"):
        asyncio.run(server.apply_bridge_profile(91485, 17713, 40375))
    assert [c[1] for c in cloud.calls] == [PROFILES]


# --- get_bridge_profile_past_runs -------------------------------------------------------

def test_past_runs_default_query(cloud, run_tool):
    cloud.on("POST", PAST_RUNS, json_body=page([], 0))
    run_tool(server.get_bridge_profile_past_runs)
    assert cloud.calls == [("POST", PAST_RUNS, {"skip": 0, "take": 20, "statuses": ALL_STATUSES,
                                                "sorting": "Desc"})]


def test_past_runs_sends_the_filters_under_the_names_the_api_reads(cloud, run_tool):
    cloud.on("POST", PAST_RUNS, json_body=page([], 0))
    run_tool(server.get_bridge_profile_past_runs, bridge_id=91515, profile_id=17713,
             statuses=["Failed"], date_from="2026-09-22T00:00:00.000Z",
             date_to="2026-09-23T00:00:00.000Z", skip=20, take=5000)
    assert cloud.calls == [("POST", PAST_RUNS, {
        "skip": 20, "take": 1000, "statuses": ["Failed"], "sorting": "Desc",
        "components": [91515], "profiles": [17713],
        "from": {"type": "Absolute", "value": "2026-09-22T00:00:00.000Z"},
        "to": {"type": "Absolute", "value": "2026-09-23T00:00:00.000Z"}})]


def test_past_runs_takes_at_least_one_row(cloud, run_tool):
    cloud.on("POST", PAST_RUNS, json_body=page([], 0))
    run_tool(server.get_bridge_profile_past_runs, take=0)
    assert cloud.calls[0][2]["take"] == 1


def test_past_runs_says_when_runs_are_left(cloud, run_tool):
    cloud.on("POST", PAST_RUNS, json_body=page([{"operationId": "a"}, {"operationId": "b"}], 5))
    assert run_tool(server.get_bridge_profile_past_runs, take=2)["metaData"] == {
        "total": 5, "hasMore": True}


def test_past_runs_keeps_the_clouds_has_more_past_its_cap(cloud, run_tool):
    # total stops at 1000; past the cap the Cloud itself says hasMore
    cloud.on("POST", PAST_RUNS, json_body=page([{"operationId": "z"}], 1000, has_more=True))
    assert run_tool(server.get_bridge_profile_past_runs, skip=999, take=1)["metaData"] == {
        "total": 1000, "hasMore": True}


def test_past_runs_on_the_last_page_has_no_more(cloud, run_tool):
    cloud.on("POST", PAST_RUNS, json_body=page([{"operationId": "e"}], 5))
    assert run_tool(server.get_bridge_profile_past_runs, skip=4, take=20)["metaData"] == {
        "total": 5, "hasMore": False}


# --- get_bridge_hedging -----------------------------------------------------------------

def test_hedging_reads_by_bridge_id(cloud, run_tool):
    rules = {"login": [], "colour": [], "country": [], "comment": [],
             "group": [{"includedGroups": ["real*"], "hedgingMultiplier": 100}]}
    cloud.on("POST", HEDGING, json_body=rules)
    assert run_tool(server.get_bridge_hedging, 91515) == rules
    assert cloud.calls == [("POST", HEDGING, {"bridgeId": 91515})]
