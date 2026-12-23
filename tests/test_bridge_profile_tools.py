"""The bridge profile tools: the per-parameter result of an apply, the
structured parameters through their own endpoints, the MT4 symbol mapping, the reset of
one parameter, and the routing of update / delete_bridge_parameter.

Every request body here is the contract of the endpoint, and every guard has a test that fails
without it.
"""

import asyncio
import json

import httpx
import pytest

import server

BRIDGE = "/api/v1/config/bridge"
ALL = BRIDGE + "/all"
PROFILES = BRIDGE + "/profile/all"
CONFIG = BRIDGE + "/profile/configuration"
PARAMETER = BRIDGE + "/profile/parameter"
RESULT = BRIDGE + "/profile/schedule/result"

MT4, MT5 = 91513, 91515
OPERATION = "aaaaaaaa-0000-4000-8000-000000000001"


def bridges():
    return {"items": [{"id": "91513", "type": "MT4"}, {"id": "91515", "type": "MT5"}]}


def profiles(bridge_id, profile_id=17713, last=40375):
    # bridge/profile/all also lists the client's named profiles of other bridges
    return {"items": [
        {"bridgeId": bridge_id, "profileId": profile_id, "profileName": "Current state",
         "lastRevision": last, "lastSavedRevision": last},
        {"bridgeId": 60000, "profileId": 17800, "profileName": "Night spreads",
         "lastRevision": 5, "lastSavedRevision": 5}]}


def field(value, **flags):
    return {"valueType": "CustomType", "stringValue": "", "value": value,
            "isDefault": not flags.pop("changed", False), "errors": [], **flags}


def row(symbol="EURUSD.x1", **fields):
    return {"coreSymbol": symbol, "isActive": True, **fields}


def config(rows, defaults=None):
    return {"metaData": {"total": len(rows), "hasMore": False},
            "defaults": defaults if defaults is not None else {}, "items": rows}


def written(last=40376):
    return {"profileId": 17713, "profileName": "Current state", "lastRevision": last,
            "lastSavedRevision": 40375, "isDeleted": False}


def prepare(cloud, bridge_id=MT5, before=None, after=None, method="POST", path=None,
            status=200, answer=None):
    """Queue the reads of a staged write and the write itself."""
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(bridge_id))
    cloud.on("POST", CONFIG, json_body=before)
    if after is not None:
        cloud.on("POST", CONFIG, json_body=after)
    if path:
        cloud.on(method, path, status=status, json_body=answer if answer is not None
                 else written())


def config_body(bridge_id, revision, symbol=None):
    body = {"bridgeId": bridge_id, "view": "All",
            "pagination": {"skip": 0, "take": 1000 if symbol else 1},
            "profile": {"profileId": 17713, "revision": revision}}
    if symbol:
        body["coreSymbolSearchTerm"] = symbol
    return body


RANGES = {"ranges": [{"minValue": 0, "maxValue": 5, "groups": ["real*"], "logins": []}]}


# --- get_bridge_profile_apply_result ---------------------------------------------------

def result_row(symbol, ptype, status, message=None, previous=None, new=None):
    return {"coreSymbol": symbol, "operationId": OPERATION, "profileId": 17713,
            "componentId": MT5, "triggered": "2026-10-14T10:00:00+00:00",
            "executed": "2026-10-14T10:00:01+00:00", "previousValue": previous,
            "newValue": new, "status": status, "message": message, "runName": "MCP 6.4",
            "parameterType": ptype, "operationType": "ProfileExecution"}


def test_result_asks_for_one_operation(cloud, run_tool):
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 0, "hasMore": False}, "items": []})
    run_tool(server.get_bridge_profile_apply_result, OPERATION)
    assert cloud.calls == [("POST", RESULT, {"operations": [OPERATION], "skip": 0, "take": 200,
                                             "sorting": "Asc"})]


def test_result_sends_the_filters_under_the_names_the_api_reads(cloud, run_tool):
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 0, "hasMore": False}, "items": []})
    run_tool(server.get_bridge_profile_apply_result, f" {OPERATION} ", statuses=["Failed", "Skip"],
             core_symbols=["EURUSD"], parameter_types=["virtualliquiditypool"], skip=5, take=5000)
    assert cloud.calls == [("POST", RESULT, {
        "operations": [OPERATION], "skip": 5, "take": 1000, "sorting": "Asc",
        "statuses": ["Failed", "Skip"], "coreSymbols": ["EURUSD"],
        "parameterTypes": ["VirtualLiquidityPool"]})]


def test_result_takes_at_least_one_row(cloud, run_tool):
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 0, "hasMore": False}, "items": []})
    run_tool(server.get_bridge_profile_apply_result, OPERATION, take=0, skip=-3)
    assert cloud.calls[0][2]["take"] == 1 and cloud.calls[0][2]["skip"] == 0


@pytest.mark.parametrize("operation_id", ["", "17713", "aaaaaaaa-0000-4000-8000", "not-a-guid"])
def test_result_refuses_what_is_not_an_operation_id(cloud, run_tool, operation_id):
    assert "operation id" in run_tool(server.get_bridge_profile_apply_result, operation_id)["error"]
    assert cloud.requests == []


def test_result_refuses_an_unknown_status(cloud, run_tool):
    result = run_tool(server.get_bridge_profile_apply_result, OPERATION, statuses=["Skipped"])
    assert "Skipped" in result["error"]
    assert cloud.requests == []


def test_result_refuses_an_unknown_parameter_type(cloud, run_tool):
    result = run_tool(server.get_bridge_profile_apply_result, OPERATION,
                      parameter_types=["Markup"])
    assert "Markup" in result["error"] and "AskMarkup" in result["types"]
    assert cloud.requests == []


def test_result_sorts_rows_into_applied_unchanged_and_not_applied(cloud, run_tool):
    rows = [
        result_row("EURUSD.x1", "VirtualLiquidityPool", "Success", new="1000"),
        result_row("EURUSD.x1", "AskMarkup", "Skip", "Ask Markup is already set to 0"),
        result_row("EURUSD.x1", "BidMarkup", "Skip",
                   "Parameter Bid Markup is already absent in the configuration"),
        result_row("GBPUSD.x1", "VirtualLiquidityPool", "Skip",
                   "Primary liquidity pool is already set to 1000"),
        result_row("GBPUSD.x1", "AskMarkup", "Skip",
                   "Liquidity pool 1000 was deleted, skipping parameter processing"),
        result_row("USDJPY.x1", "VirtualLiquidityPool", "Skip",
                   "Primary liquidity pool is not found"),
        result_row("USDJPY.x1", "RandomMarkup", "Skip", "Invalid format: 50-100"),
        result_row(None, "MtSymbolNames", "Skip", "MT Symbols can't be set for MT5 gateway"),
        result_row("XAUUSD.x1", "AskMarkup", "Failed", "Primary liquidity pool is not set"),
        # a failure is never "nothing to do", whatever its text
        result_row("XAGUSD.x1", "BidMarkup", "Failed", "Bid Markup is already set to 3"),
    ]
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 10, "hasMore": False}, "items": rows})
    result = run_tool(server.get_bridge_profile_apply_result, OPERATION)
    assert result["counts"] == {"applied": 1, "unchanged": 5, "notApplied": 4}
    assert [(r["coreSymbol"], r["parameterType"]) for r in result["notApplied"]] == [
        ("USDJPY.x1", "RandomMarkup"), ("(default)", "MtSymbolNames"), ("XAUUSD.x1", "AskMarkup"),
        ("XAGUSD.x1", "BidMarkup")]
    assert result["notApplied"][0]["message"] == "Invalid format: 50-100"
    assert len(result["items"]) == 10


def test_result_rows_are_compact_and_the_run_is_said_once(cloud, run_tool):
    rows = [result_row(None, "AskMarkup", "Success", previous="0", new="5")]
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 1, "hasMore": False}, "items": rows})
    result = run_tool(server.get_bridge_profile_apply_result, OPERATION)
    assert result["items"] == [{"coreSymbol": "(default)", "parameterType": "AskMarkup",
                                "status": "Success", "previousValue": "0", "newValue": "5"}]
    assert result["run"] == {"runName": "MCP 6.4", "componentId": MT5, "profileId": 17713,
                             "triggered": "2026-10-14T10:00:00+00:00",
                             "executed": "2026-10-14T10:00:01+00:00"}
    assert result["operationId"] == OPERATION and "note" not in result


def test_result_says_when_rows_are_left(cloud, run_tool):
    rows = [result_row("A", "AskMarkup", "Success"), result_row("B", "AskMarkup", "Success")]
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 5, "hasMore": False}, "items": rows})
    assert run_tool(server.get_bridge_profile_apply_result, OPERATION, take=2)["metaData"] == {
        "total": 5, "hasMore": True}


def test_result_without_rows_says_why_there_may_be_none(cloud, run_tool):
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 0, "hasMore": False}, "items": []})
    result = run_tool(server.get_bridge_profile_apply_result, OPERATION)
    assert result["counts"] == {"applied": 0, "unchanged": 0, "notApplied": 0}
    assert "get_operation_status" in result["note"] and "run" not in result


def test_result_past_the_last_page_adds_no_note(cloud, run_tool):
    cloud.on("POST", RESULT, json_body={"metaData": {"total": 3, "hasMore": False}, "items": []})
    assert "note" not in run_tool(server.get_bridge_profile_apply_result, OPERATION, skip=3)


# --- update_bridge_parameter: structured types are refused -----------------------------

@pytest.mark.parametrize("parameter_type, tool", [
    ("RandomMarkup", "set_bridge_structured_parameter"),
    ("executiondelay", "set_bridge_structured_parameter"),
    ("BestExecution", "set_bridge_structured_parameter"),
    ("SpreadBetting", "set_bridge_structured_parameter"),
    ("PriceBands", "set_bridge_structured_parameter"),
    ("PriceBandsMarkupMode", "set_bridge_structured_parameter"),
    ("ExecutionPriceBands", "set_bridge_structured_parameter"),
    ("ExecutionPriceBandsMarkupMode", "set_bridge_structured_parameter"),
    ("ApplyMinSpreadToTrades", "set_bridge_structured_parameter"),
    ("ApplyMaxSpreadToTrades", "set_bridge_structured_parameter"),
    ("VirtualLiquidityPoolsToGroupsMapping", "set_bridge_structured_parameter"),
    ("VirtualLiquidityPoolsToAccountsMapping", "set_bridge_structured_parameter"),
    ("MtSymbolNames", "set_bridge_symbol_mapping"),
    ("MappedSymbolMarkups", "set_bridge_symbol_mapping"),
    ("MappedSymbolTotalVolumeIncrement", "set_bridge_symbol_mapping"),
    ("VirtualLiquidityPool", "set_bridge_symbol_liquidity_pool"),
])
def test_update_parameter_refuses_a_structured_type(cloud, run_tool, parameter_type, tool):
    result = run_tool(server.update_bridge_parameter, 17713, parameter_type, "50-100", "EURUSD")
    assert tool in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type, sent", [
    ("AskMarkup", "AskMarkup"), ("StaleFeedTimeout", "StaleFeedTimeout"),
    ("staleFEEDtimeout", "StaleFeedTimeout"),   # sent in the API's spelling
])
def test_update_parameter_still_sends_a_simple_type(cloud, run_tool, parameter_type, sent):
    cloud.on("POST", PARAMETER, json_body=written())
    run_tool(server.update_bridge_parameter, 17713, parameter_type, "5", "EURUSD")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": 17713, "type": sent,
                                                "stringValue": "5", "coreSymbol": "EURUSD"})]


@pytest.mark.parametrize("tool, args", [
    (server.update_bridge_parameter, ("5", "EURUSD")),
    (server.delete_bridge_parameter, ("EURUSD",)),
])
def test_a_name_that_is_no_parameter_type_is_refused(cloud, run_tool, tool, args):
    # The API takes only the names of its enum (the spec's, pinned below): any other one
    # is a 400 there, so it is refused here with the list, before anything is sent.
    result = run_tool(tool, 17713, "NoSuchType", *args)
    assert "'NoSuchType' is not a bridge parameter type" in result["error"]
    assert "Nothing was sent" in result["error"]
    assert result["types"] == list(server._BRIDGE_PARAMETER_TYPES)
    assert cloud.requests == []


# --- delete_bridge_parameter: structured types go to their own endpoint ----------------

@pytest.mark.parametrize("parameter_type, path, together", [
    ("RandomMarkup", "random-markup", ["RandomMarkup"]),
    ("ExecutionDelay", "execution-delay", ["ExecutionDelay"]),
    ("BestExecution", "best-execution", ["BestExecution"]),
    ("SpreadBetting", "spread-betting", ["SpreadBetting"]),
    ("PriceBands", "price-band", ["PriceBands", "PriceBandsMarkupMode"]),
    ("pricebandsmarkupmode", "price-band", ["PriceBands", "PriceBandsMarkupMode"]),
    ("ExecutionPriceBands", "execution-price-band",
     ["ExecutionPriceBands", "ExecutionPriceBandsMarkupMode"]),
    ("ApplyMinSpreadToTrades", "apply-min-spread-to-trades", ["ApplyMinSpreadToTrades"]),
    ("ApplyMaxSpreadToTrades", "apply-max-spread-to-trades", ["ApplyMaxSpreadToTrades"]),
    ("VirtualLiquidityPool", "liquidity-pool", ["VirtualLiquidityPool"]),
    ("MappedSymbolMinSpreads", "symbol-mapping",
     ["MtSymbolNames", "MappedSymbolMarkups", "MappedSymbolMinSpreads", "MappedSymbolMaxSpreads",
      "MappedSymbolABookVolumeIncrement", "MappedSymbolTotalVolumeIncrement"]),
])
def test_delete_parameter_sends_a_structured_type_to_its_endpoint(cloud, run_tool, parameter_type,
                                                                  path, together):
    cloud.on("DELETE", f"{PARAMETER}/{path}", json_body=written())
    result = run_tool(server.delete_bridge_parameter, 17713, parameter_type, "EURUSD")
    assert cloud.calls == [("DELETE", f"{PARAMETER}/{path}",
                            {"profileId": 17713, "coreSymbol": "EURUSD"})]
    assert result["deletedTogether"] == together and result["lastRevision"] == 40376


def test_delete_parameter_sends_a_gateway_wide_mapping_without_a_symbol(cloud, run_tool):
    cloud.on("DELETE", f"{PARAMETER}/vlp-group", json_body=written())
    run_tool(server.delete_bridge_parameter, 17713, "VirtualLiquidityPoolsToGroupsMapping")
    assert cloud.calls == [("DELETE", f"{PARAMETER}/vlp-group", {"profileId": 17713})]


@pytest.mark.parametrize("parameter_type, core_symbol", [
    ("MtSymbolNames", None), ("VirtualLiquidityPool", None), ("ApplyMinSpreadToTrades", None),
    ("VirtualLiquidityPoolsToAccountsMapping", "EURUSD"),
])
def test_delete_parameter_refuses_a_type_used_the_wrong_way(cloud, run_tool, parameter_type,
                                                            core_symbol):
    assert "Nothing was sent" in run_tool(server.delete_bridge_parameter, 17713, parameter_type,
                                          core_symbol)["error"]
    assert cloud.requests == []


def test_delete_parameter_writes_a_simple_type_under_its_api_spelling(cloud, run_tool):
    cloud.on("DELETE", PARAMETER, json_body=written())
    result = run_tool(server.delete_bridge_parameter, 17713, "askmarkup")
    assert cloud.calls == [("DELETE", PARAMETER, {"profileId": 17713, "type": "AskMarkup"})]
    assert "deletedTogether" not in result


def test_delete_parameter_sends_a_simple_type_in_the_api_spelling(cloud, run_tool):
    cloud.on("DELETE", PARAMETER, json_body=written())
    run_tool(server.delete_bridge_parameter, 17713, "askmarkup", "EURUSD")
    assert cloud.calls[0][2] == {"profileId": 17713, "type": "AskMarkup", "coreSymbol": "EURUSD"}


def test_every_typed_route_is_an_operation_of_the_spec():
    # Each table entry is written, reset and deleted at its own endpoint; a route named
    # here that the Cloud does not have would answer 404 only live. The types are the
    # spec's enum: a type the Cloud adds or drops shows up here on the next snapshot.
    import contract
    spec = contract.spec_for(PARAMETER)
    paths = spec["paths"]
    for entry_ in [*server._STRUCTURED.values(), *server._OWN_TOOL.values()]:
        assert {"post", "delete"} <= set(paths[f"{PARAMETER}/{entry_['path']}"]), entry_
        assert "post" in paths[f"{PARAMETER}/{entry_['path']}/reset"], entry_
    for method in ("post", "delete"):
        schema = paths[PARAMETER][method]["requestBody"]["content"]["application/json"]["schema"]
        kind = contract._flat(spec, contract._flat(spec, schema)["properties"]["type"])
        assert sorted(kind["enum"]) == sorted(server._BRIDGE_PARAMETER_TYPES), method


# --- set_bridge_structured_parameter ---------------------------------------------------

def test_structured_stages_a_symbol_rule_at_its_endpoint_and_reads_it_back(cloud, run_tool):
    before = config([row(randomMarkup=field({"ranges": []}))])
    after = config([row(randomMarkup=field(RANGES, changed=True, isUnsaved=True,
                                           isChanged=True))])
    prepare(cloud, MT5, before, after, path=f"{PARAMETER}/random-markup")
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "randommarkup", RANGES,
                      "eurusd.X1")
    assert cloud.calls == [
        ("POST", ALL, {}),
        ("POST", PROFILES, {"bridgeId": MT5}),
        ("POST", CONFIG, config_body(MT5, 40375, "eurusd.X1")),
        ("POST", f"{PARAMETER}/random-markup", {
            "profileId": 17713, "coreSymbol": "EURUSD.x1",
            "bridgeParameter": {"valueType": "CustomType", "isDefault": False,
                                "isReadOnly": False, "value": RANGES}}),
        ("POST", CONFIG, config_body(MT5, 40376, "EURUSD.x1")),
    ]
    assert result["staged"] is True and result["parameterType"] == "RandomMarkup"
    assert result["coreSymbol"] == "EURUSD.x1"
    assert result["profile"] == {"profileId": 17713, "lastRevision": 40376,
                                 "lastSavedRevision": 40375}
    assert result["before"] == {"value": {"ranges": []}}
    assert result["after"] == {"value": RANGES, "isChanged": True, "isUnsaved": True}
    assert "warning" not in result and "apply_bridge_profile(" in result["next"]
    assert "save_bridge_profile(" not in result["next"]  # "Current state": one step


def test_structured_stages_a_gateway_wide_rule_without_a_symbol(cloud, run_tool):
    value = {"mappings": [{"virtualLiquidityPoolId": 1000, "groups": ["real*"]}]}
    key = "virtualLiquidityPoolsToGroupsMapping"
    prepare(cloud, MT4, config([], {key: field({"mappings": []})}),
            config([], {key: field(value, changed=True)}), path=f"{PARAMETER}/vlp-group")
    result = run_tool(server.set_bridge_structured_parameter, MT4, 17713,
                      "VirtualLiquidityPoolsToGroupsMapping", value)
    assert cloud.calls[2] == ("POST", CONFIG, config_body(MT4, 40375))
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/vlp-group", {
        "profileId": 17713, "bridgeParameter": {"valueType": "CustomType", "isDefault": False,
                                                "isReadOnly": False, "value": value}})
    assert result["coreSymbol"] == "(default)" and result["after"]["value"] == value


def test_structured_price_bands_go_under_the_field_their_endpoint_reads(cloud, run_tool):
    value = {"markupMode": 1, "priceBands": [{"volume": 1000000, "markup": 2}]}
    prepare(cloud, MT5, config([row(priceBand=field(None))]),
            config([row(priceBand=field(value))]), path=f"{PARAMETER}/price-band")
    run_tool(server.set_bridge_structured_parameter, MT5, 17713, "PriceBands", value, "EURUSD.x1")
    sent = cloud.calls[3][2]
    assert "parameter" in sent and "bridgeParameter" not in sent
    assert sent["parameter"]["value"] == value


def test_structured_takes_the_whole_parameter_object_as_read(cloud, run_tool):
    prepare(cloud, MT5, config([row(randomMarkup=field({"ranges": []}))]),
            config([row(randomMarkup=field(RANGES))]), path=f"{PARAMETER}/random-markup")
    run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup",
             field(RANGES, isReadOnly=False), "EURUSD.x1")
    assert cloud.calls[3][2]["bridgeParameter"]["value"] == RANGES


@pytest.mark.parametrize("value", [{"ranges": []}, {}, field({"ranges": []}), ["not", "a", "rule"]])
def test_structured_refuses_an_empty_rule(cloud, run_tool, value):
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup", value,
                      "EURUSD.x1")
    assert "delete_bridge_parameter" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type, tool", [
    ("MtSymbolNames", "set_bridge_symbol_mapping"),
    ("VirtualLiquidityPool", "set_bridge_symbol_liquidity_pool"),
])
def test_structured_sends_the_types_with_a_tool_of_their_own_there(cloud, run_tool,
                                                                   parameter_type, tool):
    assert tool in run_tool(server.set_bridge_structured_parameter, MT4, 17713, parameter_type,
                            RANGES, "EURUSD.x1")["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type", ["AskMarkup", "PriceBandsMarkupMode", "Nope"])
def test_structured_refuses_another_type(cloud, run_tool, parameter_type):
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, parameter_type, RANGES)
    assert "RandomMarkup" in result["structuredTypes"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type, core_symbol", [
    ("ApplyMinSpreadToTrades", None), ("ApplyMaxSpreadToTrades", None),
    ("VirtualLiquidityPoolsToGroupsMapping", "EURUSD.x1"),
    ("VirtualLiquidityPoolsToAccountsMapping", "EURUSD.x1"),
])
def test_structured_refuses_a_scope_used_the_wrong_way(cloud, run_tool, parameter_type,
                                                       core_symbol):
    assert "Nothing was sent" in run_tool(server.set_bridge_structured_parameter, MT5, 17713,
                                          parameter_type, {"x": 1}, core_symbol)["error"]
    assert cloud.requests == []


def test_structured_refuses_a_profile_of_another_bridge(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17800, "RandomMarkup", RANGES,
                      "EURUSD.x1")
    assert "17800" in result["error"] and "17713 (Current state)" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


def test_structured_refuses_a_bridge_of_another_client(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    result = run_tool(server.set_bridge_structured_parameter, 60001, 17713, "RandomMarkup", RANGES)
    assert "60001" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL]


def test_structured_refuses_a_symbol_the_profile_does_not_list(cloud, run_tool):
    # the search is a substring: EURUSD finds EURUSD.x1, which is not the symbol asked for
    prepare(cloud, MT5, config([row("EURUSD.x1", randomMarkup=field({"ranges": []}))]))
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup", RANGES,
                      "EURUSD")
    assert "not a symbol of profile" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG]


def test_structured_refuses_last_look_on_mt4(cloud, run_tool):
    value = {"ranges": [{"minValue": 0, "maxValue": 50, "groups": ["real*"], "logins": [],
                         "lastLook": {"mode": "Asym", "thresholdPips": 2}}]}
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT4))
    result = run_tool(server.set_bridge_structured_parameter, MT4, 17713, "ExecutionDelay", value,
                      "EURUSD.x1")
    assert "MT5" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


def test_structured_sends_last_look_on_mt5(cloud, run_tool):
    value = {"ranges": [{"minValue": 0, "maxValue": 50, "groups": ["real*"], "logins": [],
                         "lastLook": {"mode": "Asym", "thresholdPips": 2}}]}
    prepare(cloud, MT5, config([row(executionDelay=field({"ranges": []}))]),
            config([row(executionDelay=field(value))]), path=f"{PARAMETER}/execution-delay")
    run_tool(server.set_bridge_structured_parameter, MT5, 17713, "ExecutionDelay", value,
             "EURUSD.x1")
    assert cloud.calls[3][1] == f"{PARAMETER}/execution-delay"


@pytest.mark.parametrize("bridge_id, parameter_type, path, key, value", [
    (MT5, "DealersOverridingPrices", "dealers-overriding-prices", "dealersOverridingPrices",
     {"items": [{"groupPattern": "real*", "logins": [1001]}]}),
    (MT4, "VirtualLiquidityPoolsToStatusesMapping", "vlp-status",
     "virtualLiquidityPoolsToStatusesMapping",
     {"mappings": [{"virtualLiquidityPoolId": 1000, "statuses": ["VIP"]}]}),
])
def test_structured_stages_a_type_of_one_mt_version_on_that_version(
        cloud, run_tool, bridge_id, parameter_type, path, key, value):
    # Gateway-wide only, each for one MT version, written at an endpoint of its own.
    prepare(cloud, bridge_id, config([], {key: field({})}),
            config([], {key: field(value, changed=True)}), path=f"{PARAMETER}/{path}")
    result = run_tool(server.set_bridge_structured_parameter, bridge_id, 17713, parameter_type,
                      value)
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/{path}", {
        "profileId": 17713, "bridgeParameter": {"valueType": "CustomType", "isDefault": False,
                                                "isReadOnly": False, "value": value}})
    assert result["after"]["value"] == value


@pytest.mark.parametrize("bridge_id, parameter_type, version", [
    (MT4, "DealersOverridingPrices", "MT5"),
    (MT5, "VirtualLiquidityPoolsToStatusesMapping", "MT4"),
])
def test_structured_refuses_a_type_of_the_other_mt_version(cloud, run_tool, bridge_id,
                                                           parameter_type, version):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(bridge_id))
    result = run_tool(server.set_bridge_structured_parameter, bridge_id, 17713, parameter_type,
                      {"items": [{"logins": [1]}]})
    assert f"{version} only" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


@pytest.mark.parametrize("parameter_type", ["DealersOverridingPrices",
                                            "VirtualLiquidityPoolsToStatusesMapping"])
def test_update_parameter_refuses_the_new_structured_types(cloud, run_tool, parameter_type):
    result = run_tool(server.update_bridge_parameter, 17713, parameter_type, "1001")
    assert "set_bridge_structured_parameter" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type", ["Mt4AutoConfirmDealerRequests",
                                            "mt5autoconfirmdealerrequests"])
def test_auto_confirm_dealer_requests_is_a_simple_type_with_one_row_key(cloud, run_tool,
                                                                       parameter_type):
    cloud.on("POST", PARAMETER, json_body=written())
    run_tool(server.update_bridge_parameter, 17713, parameter_type, "false")
    sent = cloud.calls[0][2]
    assert sent["type"].endswith("AutoConfirmDealerRequests") and sent["stringValue"] == "false"
    assert server._ROW_KEYS[server._bridge_type_name(parameter_type)] == "autoConfirmDealerRequests"


def test_structured_refuses_a_parameter_read_only_for_the_pat(cloud, run_tool):
    prepare(cloud, MT5, config([row(randomMarkup=field({"ranges": []}, isReadOnly=True))]))
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup", RANGES,
                      "EURUSD.x1")
    assert "read-only" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG]


def test_structured_returns_the_clouds_refusal_and_reads_nothing_back(cloud, run_tool):
    refusal = {"status": 400, "errors": {"BridgeParameter.Value.Ranges[0]":
                                         ["Min value must be less or equal Max value"]}}
    prepare(cloud, MT5, config([row(randomMarkup=field({"ranges": []}))]),
            path=f"{PARAMETER}/random-markup", status=400, answer=refusal)
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup", RANGES,
                      "EURUSD.x1")
    assert result["httpStatus"] == 400 and result["body"] == refusal
    assert "nothing was staged" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG, f"{PARAMETER}/random-markup"]


UNREADABLE = {"title": "Application error.", "status": 500,
              "detail": "Invalid format: Realtime:USDT. Currency should be a 3-letter string"}
FOUR_LETTERS = {"type": "Realtime", "currency": "USDT"}


def test_structured_says_when_the_staged_value_cannot_be_read_back(cloud, run_tool):
    # A stored value can be one the Cloud does not read back.
    prepare(cloud, MT5, config([row(spreadBetting=field(None))]),
            path=f"{PARAMETER}/spread-betting")
    cloud.on("POST", CONFIG, status=500, json_body=UNREADABLE)
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "SpreadBetting",
                      FOUR_LETTERS, "EURUSD.x1")
    assert result["staged"] is True and result["after"] is None
    assert "could not be read back" in result["warning"] and "USDT" in result["warning"]
    assert "Offline" not in result["warning"]
    assert result["next"].startswith("discard_bridge_profile_changes")


def test_structured_says_when_a_500_kept_the_write(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    cloud.on("POST", PROFILES, json_body=profiles(MT5, last=40376))
    cloud.on("POST", CONFIG, json_body=config([row(spreadBetting=field(None))]))
    cloud.on("POST", f"{PARAMETER}/spread-betting", status=500, json_body=UNREADABLE)
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "SpreadBetting",
                      FOUR_LETTERS, "EURUSD.x1")
    assert result["staged"] is True and "revision 40376 is staged" in result["error"]
    assert "discard_bridge_profile_changes" in result["error"]


def test_a_profile_read_tells_an_unreadable_value_from_an_offline_bridge(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    cloud.on("POST", CONFIG, status=500, json_body=UNREADABLE)
    with pytest.raises(httpx.HTTPStatusError) as named:
        run_tool(server.set_bridge_structured_parameter, MT5, 17713, "SpreadBetting",
                 {"type": "Realtime", "currency": "USD"}, "EURUSD.x1")
    assert "discard_bridge_profile_changes" in str(named.value)
    assert "Offline" not in str(named.value)


def test_a_bare_500_of_a_profile_read_still_points_at_an_offline_bridge(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    cloud.on("POST", CONFIG, status=500, json_body={"status": 500, "traceId": "00-x-y-00"})
    with pytest.raises(httpx.HTTPStatusError, match="Offline"):
        run_tool(server.set_bridge_structured_parameter, MT5, 17713, "SpreadBetting",
                 {"type": "Realtime", "currency": "USD"}, "EURUSD.x1")


def test_structured_warns_when_the_profile_finds_the_value_wrong(cloud, run_tool):
    prepare(cloud, MT5, config([row(randomMarkup=field({"ranges": []}))]),
            config([row(randomMarkup=field(RANGES, errors=["Invalid format"]))]),
            path=f"{PARAMETER}/random-markup")
    result = run_tool(server.set_bridge_structured_parameter, MT5, 17713, "RandomMarkup", RANGES,
                      "EURUSD.x1")
    assert result["after"]["errors"] == ["Invalid format"] and "skip" in result["warning"]


def test_structured_explains_a_bare_500_of_the_configuration_read(cloud):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    cloud.on("POST", CONFIG, status=500, json_body={"status": 500, "traceId": "00-abc"})
    with pytest.raises(httpx.HTTPStatusError, match="Offline"):
        asyncio.run(server.set_bridge_structured_parameter(MT5, 17713, "RandomMarkup", RANGES,
                                                           "EURUSD.x1"))


# --- set_bridge_symbol_mapping ---------------------------------------------------------

def mapping(*entries):
    return {"symbolMappings": list(entries)}


def test_mapping_stages_the_mt4_names_and_reads_them_back(cloud, run_tool):
    new = [{"takerSymbol": "EURUSD"}, {"takerSymbol": "EURUSDm", "bidMarkup": 1, "askMarkup": 2,
                                       "minSpread": 0, "maxSpread": 30,
                                       "aBookVolumeIncrement": 1, "totalVolumeIncrement": 2}]
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(mapping()))]),
            config([row(takerSymbolMapping=field(mapping(*new), isUnsaved=True))]),
            path=f"{PARAMETER}/symbol-mapping")
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "eurusd.x1",
                      ["EURUSD", new[1]])
    assert cloud.calls[2] == ("POST", CONFIG, config_body(MT4, 40375, "eurusd.x1"))
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/symbol-mapping", {
        "profileId": 17713, "coreSymbol": "EURUSD.x1",
        "parameter": {"valueType": "CustomType", "isDefault": False, "isReadOnly": False,
                      "value": mapping(*new)}})
    assert cloud.calls[4] == ("POST", CONFIG, config_body(MT4, 40376, "EURUSD.x1"))
    assert result["staged"] is True and result["coreSymbol"] == "EURUSD.x1"
    assert result["before"] == {"value": mapping()}
    assert result["after"] == {"value": mapping(*new), "isUnsaved": True}
    assert "warning" not in result


def test_mapping_refuses_an_mt5_gateway(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    result = run_tool(server.set_bridge_symbol_mapping, MT5, 17713, "EURUSD.x1", ["EURUSD"])
    assert "MT4" in result["error"] and "MT5" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


@pytest.mark.parametrize("mt_symbols, reason", [
    ([], "empty"),
    (["EURUSD", "eurusd"], "listed twice"),
    (["eurusd", "EURUSD"], "listed twice"),
    ([" EURUSD"], "spaces"),
    (["X" * 256], "1-255"),
    ([""], "1-255"),
    ([7], "MT4 name"),
    ([{"takerSymbol": "EURUSD", "markup": 1}], "unknown field"),
    ([{"bidMarkup": 1}], "takerSymbol"),
    ([{"takerSymbol": "EURUSD", "aBookVolumeIncrement": 0.01}], "fraction of a lot"),
    ([{"takerSymbol": "EURUSD", "minSpread": 1.5}], "whole number of points"),
    ([{"takerSymbol": "EURUSD", "maxSpread": True}], "whole number"),
    ([{"takerSymbol": "EURUSD", "minSpread": -1}], "between 0"),
    ([{"takerSymbol": "EURUSD", "totalVolumeIncrement": -1}], "between 0"),
    ([{"takerSymbol": "EURUSD", "askMarkup": 2_147_483_648}], "between"),
    ([{"takerSymbol": "EURUSD", "minSpread": 10, "maxSpread": 5}], "above maxSpread"),
])
def test_mapping_refuses_a_list_before_anything_is_read(cloud, run_tool, mt_symbols, reason):
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1", mt_symbols)
    assert reason in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_mapping_takes_a_negative_markup(cloud, run_tool):
    new = {"takerSymbol": "EURUSD", "bidMarkup": -3}
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(mapping()))]),
            config([row(takerSymbolMapping=field(mapping(new)))]),
            path=f"{PARAMETER}/symbol-mapping")
    run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1", [new])
    assert cloud.calls[3][2]["parameter"]["value"] == mapping(new)


def test_mapping_warns_about_a_setting_the_new_list_leaves_to_the_old_names(cloud, run_tool):
    old = mapping({"takerSymbol": "EURUSD", "bidMarkup": 1, "askMarkup": 1, "maxSpread": 30})
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(old))]),
            config([row(takerSymbolMapping=field(mapping({"takerSymbol": "EURUSDm"})))]),
            path=f"{PARAMETER}/symbol-mapping")
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1",
                      [{"takerSymbol": "EURUSDm", "maxSpread": 20}])
    assert "bidMarkup, askMarkup" in result["warning"] and "maxSpread" not in result["warning"]
    assert "delete_bridge_parameter" in result["warning"]


def test_mapping_refuses_a_symbol_the_profile_does_not_list(cloud, run_tool):
    prepare(cloud, MT4, config([]))
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "NOSUCH", ["X"])
    assert "not a symbol of profile" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG]


def test_mapping_refuses_a_profile_of_another_bridge(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT4))
    assert "17800" in run_tool(server.set_bridge_symbol_mapping, MT4, 17800, "EURUSD.x1",
                               ["EURUSD"])["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


def test_mapping_refuses_a_mapping_read_only_for_the_pat(cloud, run_tool):
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(mapping(), isReadOnly=True))]))
    assert "read-only" in run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1",
                                   ["EURUSD"])["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG]


def test_mapping_returns_the_clouds_refusal_without_a_warning(cloud, run_tool):
    refusal = {"status": 400, "errors": {"Parameter.Value": ["Taker symbol must be unique"]}}
    old = mapping({"takerSymbol": "EURUSD", "bidMarkup": 1})     # a setting the new list drops
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(old))]),
            path=f"{PARAMETER}/symbol-mapping", status=400, answer=refusal)
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1", ["EURUSD"])
    assert result["httpStatus"] == 400 and "warning" not in result
    assert len(cloud.calls) == 4


def test_mapping_takes_an_increment_up_to_what_the_cloud_can_scale(cloud, run_tool):
    biggest = {"takerSymbol": "EURUSD", "aBookVolumeIncrement": 92_233_720_368}
    prepare(cloud, MT4, config([row(takerSymbolMapping=field(mapping()))]),
            config([row(takerSymbolMapping=field(mapping(biggest)))]),
            path=f"{PARAMETER}/symbol-mapping")
    run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1", [biggest])
    assert cloud.calls[3][2]["parameter"]["value"] == mapping(biggest)


def test_mapping_refuses_an_increment_the_cloud_would_overflow(cloud, run_tool):
    result = run_tool(server.set_bridge_symbol_mapping, MT4, 17713, "EURUSD.x1",
                      [{"takerSymbol": "EURUSD", "totalVolumeIncrement": 92_233_720_369}])
    assert "between 0 and 92233720368" in result["error"]
    assert cloud.requests == []


# --- reset_bridge_parameter ------------------------------------------------------------

def test_reset_of_a_simple_parameter_goes_to_the_generic_reset(cloud, run_tool):
    prepare(cloud, MT5, config([row(askMarkup={"valueType": "Integer", "value": 5,
                                               "isDefault": False, "isChanged": True,
                                               "isUnsaved": True})]),
            config([row(askMarkup={"valueType": "Integer", "value": 0, "isDefault": True})]),
            path=f"{PARAMETER}/reset")
    result = run_tool(server.reset_bridge_parameter, MT5, 17713, "askmarkup", "eurusd.x1")
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/reset", {
        "profileId": 17713, "type": "AskMarkup", "coreSymbol": "EURUSD.x1"})
    assert result["reset"] == ["AskMarkup"]
    assert result["before"] == {"value": 5, "isChanged": True, "isUnsaved": True}
    assert result["after"] == {"value": 0}


@pytest.mark.parametrize("parameter_type, path, together", [
    ("RandomMarkup", "random-markup/reset", ["RandomMarkup"]),
    ("PriceBandsMarkupMode", "price-band/reset", ["PriceBands", "PriceBandsMarkupMode"]),
    ("MappedSymbolMarkups", "symbol-mapping/reset",
     ["MtSymbolNames", "MappedSymbolMarkups", "MappedSymbolMinSpreads", "MappedSymbolMaxSpreads",
      "MappedSymbolABookVolumeIncrement", "MappedSymbolTotalVolumeIncrement"]),
    ("VirtualLiquidityPool", "liquidity-pool/reset", ["VirtualLiquidityPool"]),
    ("ApplyMaxSpreadToTrades", "apply-max-spread-to-trades/reset", ["ApplyMaxSpreadToTrades"]),
])
def test_reset_of_a_structured_parameter_goes_to_its_endpoint(cloud, run_tool, parameter_type,
                                                              path, together):
    prepare(cloud, MT4, config([row()]), config([row()]), path=f"{PARAMETER}/{path}")
    result = run_tool(server.reset_bridge_parameter, MT4, 17713, parameter_type, "EURUSD.x1")
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/{path}",
                              {"profileId": 17713, "coreSymbol": "EURUSD.x1"})
    assert result["reset"] == together


def test_reset_of_a_gateway_wide_value_reads_the_defaults(cloud, run_tool):
    key = "virtualLiquidityPoolsToAccountsMapping"
    prepare(cloud, MT5, config([], {key: field({"mappings": [{"virtualLiquidityPoolId": 1000,
                                                               "accounts": [7002]}]},
                                               isChanged=True)}),
            config([], {key: field({"mappings": []})}), path=f"{PARAMETER}/vlp-account/reset")
    result = run_tool(server.reset_bridge_parameter, MT5, 17713,
                      "VirtualLiquidityPoolsToAccountsMapping")
    assert cloud.calls[2] == ("POST", CONFIG, config_body(MT5, 40375))
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/vlp-account/reset", {"profileId": 17713})
    assert result["coreSymbol"] == "(default)" and result["after"] == {"value": {"mappings": []}}


def test_reset_of_a_type_no_row_shows_still_goes_and_reports_no_value(cloud, run_tool):
    prepare(cloud, MT5, config([], {}), config([], {}), path=f"{PARAMETER}/reset")
    result = run_tool(server.reset_bridge_parameter, MT5, 17713, "StaleFeedTimeout")
    assert cloud.calls[3] == ("POST", f"{PARAMETER}/reset",
                              {"profileId": 17713, "type": "StaleFeedTimeout"})
    assert result["before"] is None and result["after"] is None


def test_reset_refuses_a_type_the_api_does_not_have(cloud, run_tool):
    result = run_tool(server.reset_bridge_parameter, MT5, 17713, "Markup", "EURUSD.x1")
    assert "Markup" in result["error"] and "AskMarkup" in result["types"]
    assert cloud.requests == []


@pytest.mark.parametrize("parameter_type, core_symbol", [
    ("MtSymbolNames", None), ("VirtualLiquidityPool", None),
    ("VirtualLiquidityPoolsToGroupsMapping", "EURUSD.x1"),
])
def test_reset_refuses_a_scope_used_the_wrong_way(cloud, run_tool, parameter_type, core_symbol):
    assert "Nothing was sent" in run_tool(server.reset_bridge_parameter, MT4, 17713,
                                          parameter_type, core_symbol)["error"]
    assert cloud.requests == []


def test_reset_refuses_a_profile_of_another_bridge(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(MT5))
    assert "17800" in run_tool(server.reset_bridge_parameter, MT5, 17800, "AskMarkup")["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES]


def test_reset_refuses_a_symbol_the_profile_does_not_list(cloud, run_tool):
    prepare(cloud, MT5, config([row("EURUSD.x1")]))
    result = run_tool(server.reset_bridge_parameter, MT5, 17713, "AskMarkup", "EURUSD")
    assert "discard_bridge_profile_changes" in result["error"]
    assert [c[1] for c in cloud.calls] == [ALL, PROFILES, CONFIG]


def test_reset_returns_the_clouds_refusal(cloud, run_tool):
    prepare(cloud, MT5, config([row()]), path=f"{PARAMETER}/reset", status=403,
            answer={"status": 403, "detail": "Symbol EURUSD.x1 is not available for the user"})
    result = run_tool(server.reset_bridge_parameter, MT5, 17713, "AskMarkup", "EURUSD.x1")
    assert result["httpStatus"] == 403 and "nothing was staged" in result["error"]
    assert len(cloud.calls) == 4


# --- the tables the routing rests on ---------------------------------------------------

def test_every_routed_type_is_a_type_of_the_api():
    names = [*server._STRUCTURED, *server._OWN_TOOL, *server._COMPANION_OF,
             *server._COMPANION_OF.values(), *server._ROW_KEYS]
    assert sorted(set(names) - set(server._BRIDGE_PARAMETER_TYPES)) == []


def test_the_api_types_are_the_fifty_four_of_the_spec():
    assert len(server._BRIDGE_PARAMETER_TYPES) == len(set(server._BRIDGE_PARAMETER_TYPES)) == 54


def test_the_row_keys_are_the_camel_case_names_the_configuration_uses():
    assert server._ROW_KEYS["Mt4ABookVolumeIncrement"] == "aBookVolumeIncrement"
    assert server._ROW_KEYS["BBookMinQuantityThreshold"] == "bBookMinQuantityThreshold"
    assert server._ROW_KEYS["EnableNegativeSpreadProtection"] == "enableNegativeSpreadProtection"
    assert all(key[0].islower() and key[1:] == name[1:] for name, key in server._ROW_KEYS.items()
               if not name.startswith(("Mt4", "Mt5")))
