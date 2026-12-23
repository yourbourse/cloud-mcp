"""The FIX session set tools: the list of sets, discarding staged edits,
the per-parameter result of an apply, past runs, the reset of one parameter, the structured
parameters (v2 group overrides and FIX-tag rules, price bands, pool routing), the source of
a FIX symbol, and the routing of update / delete_fix_session_set_parameter.

Every request body is the contract of its endpoint - the cloud fixture also checks each one
against the spec snapshot - and every guard has a test that fails without it.
"""

import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

import server

V1 = "/api/v1/config/fix-session-set/profile"
V2 = "/api/v2/config/fix-session-set/profile"
SETS = "/api/v1/config/fix-session-set/all"
ALL = V1 + "/all"
CONFIG = V1 + "/configuration"
REVISION = V1 + "/revision"
RESULT = V1 + "/schedule/result"
PAST = V1 + "/past-runs"
PARAMETER = V1 + "/parameter"

SET, PROFILE_ID = 430, 645
OPERATION = "aaaaaaaa-0000-4000-8000-000000000003"
SENDER = "1700000002"


def profile(last=10873, saved=10873, profile_id=PROFILE_ID):
    return {"profileName": "Current state", "created": "2026-04-20T11:47:10+00:00",
            "isDeleted": False, "lastRevision": last, "lastSavedRevision": saved,
            "profileId": profile_id}


def field(value, **flags):
    return {"valueType": "CustomType", "stringValue": "", "value": value, "isDefault": True,
            "isReadOnly": False, "isUnsaved": False, "isChanged": False, "errors": [],
            "hasErrors": False, **flags}


SOURCE = {"fixDecimalPlaces": 5, "sessionSources": [
    {"ecnSymbolName": "EURUSD", "sessionType": "QuoteSession", "matchingEngineSenderId": SENDER,
     "baseStreamId": 1, "streamId": 1000},
    {"ecnSymbolName": "EURUSD", "sessionType": "TradeSession", "matchingEngineSenderId": SENDER,
     "baseStreamId": 1, "streamId": 1000}]}


def srow(symbol, served=True, **fields):
    return {"fixSymbol": symbol, "fixSymbolSource": field(SOURCE if served else None),
            "hedgingMultiplier": field(0), "bidMarkupGroupOverrides": field(None),
            "priceBand": field(None), **fields}


POOLS = [
    {"name": "1000 (ME Main)", "type": "VirtualLiquidityPool", "symbols": ["EURUSD", "XAUUSD"],
     "sessionTypes": ["QuoteSession", "TradeSession"], "matchingEngineSenderId": SENDER,
     "baseStreamId": 1, "streamId": 1000},
    {"name": "MT5 gateway", "type": "Bridge", "symbols": None,
     "sessionTypes": ["TradeSession"], "matchingEngineSenderId": "91515",
     "baseStreamId": None, "streamId": None},
]


def config(rows=(), defaults=None, sources=POOLS, kinds=("QuoteSession", "TradeSession")):
    return {"profile": profile(), "metaData": {"total": len(rows), "hasMore": False},
            "defaults": defaults if defaults is not None else srow(None, served=False),
            "items": list(rows),
            "refs": {"fixSessionTypes": list(kinds), "sources": list(sources)}}


def written(last=10874, saved=10873):
    return profile(last=last, saved=saved)


def read_body(revision, symbol=None):
    body = {"fixSessionSetId": SET, "view": "All",
            "pagination": {"skip": 0, "take": 1000 if symbol else 1},
            "profile": {"profileId": PROFILE_ID, "revision": revision}}
    if symbol:
        body["fixSymbolSearchTerm"] = symbol
    return body


def prepare(cloud, before, after=None, method="POST", path=None, status=200, answer=None,
            profiles=None):
    """Queue the reads of a staged write and the write itself."""
    cloud.on("POST", ALL, json_body=profiles if profiles is not None else {"items": [profile()]})
    cloud.on("POST", CONFIG, json_body=before)
    if after is not None:
        cloud.on("POST", CONFIG, json_body=after)
    if path:
        cloud.on(method, path, status=status,
                 json_body=answer if answer is not None else written())


def call_mcp(name, arguments):
    return asyncio.run(server.mcp.call_tool(name, arguments))


# --- get_fix_session_sets -----------------------------------------------------------------

def set_row(set_id, server_id=448, sender=1700000001):
    return {"id": set_id, "fixServerId": server_id, "fixServerSenderId": sender,
            "sessions": [{"senderCompId": f"S{set_id}_Q", "type": "QuoteSession"},
                         {"senderCompId": f"S{set_id}_T", "type": "TradeSession"}]}


def sets_answer(rows, total=None, servers=((448, 1700000001, "TEST-FIX"),)):
    return {"items": rows, "metaData": {"total": total if total is not None else len(rows),
                                        "hasMore": False},
            "refs": {"fixServers": [{"componentId": str(c), "internalId": str(i), "name": n,
                                     "type": "FixServer", "isDeleted": False}
                                    for i, c, n in servers]}}


def test_sets_are_listed_with_a_page_and_has_more_is_computed(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer([set_row(427), set_row(430)], total=5))
    result = run_tool(server.get_fix_session_sets, take=2)
    assert cloud.calls == [("POST", SETS, {"skip": 0, "take": 2})]
    assert result["metaData"] == {"total": 5, "hasMore": True}   # the Cloud said false
    assert [r["id"] for r in result["items"]] == [427, 430]


def test_sets_page_is_kept_in_bounds(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer([]))
    run_tool(server.get_fix_session_sets, skip=-4, take=5000)
    run_tool(server.get_fix_session_sets, take=0)
    assert [c[2] for c in cloud.calls] == [{"skip": 0, "take": 1000}, {"skip": 0, "take": 1}]


def test_sets_of_one_fix_server_are_filtered_here_by_its_internal_id(cloud, run_tool):
    rows = [set_row(427), set_row(500, server_id=449, sender=1700000003), set_row(430)]
    cloud.on("POST", SETS, json_body=sets_answer(
        rows, servers=((448, 1700000001, "A"), (449, 1700000003, "B"))))
    result = run_tool(server.get_fix_session_sets, fix_server_id=448, take=1)
    # The API's `servers` filter takes sender ids: the tool reads everything and filters.
    assert cloud.calls == [("POST", SETS, {"skip": 0, "take": 1000})]
    assert [r["id"] for r in result["items"]] == [427]
    assert result["metaData"] == {"total": 2, "hasMore": True}
    assert [s["internalId"] for s in result["refs"]["fixServers"]] == ["448"]
    assert "fixServerIdsSeen" not in result


def test_sets_filter_reads_every_page(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer([set_row(i) for i in range(1000)], total=1000))
    cloud.on("POST", SETS, json_body=sets_answer([set_row(2000)], total=1000))
    result = run_tool(server.get_fix_session_sets, fix_server_id=448, take=1000)
    assert [c[2]["skip"] for c in cloud.calls] == [0, 1000]
    assert result["metaData"]["total"] == 1001


def test_sets_filter_without_a_match_lists_the_server_ids_seen(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer([set_row(427)]))
    result = run_tool(server.get_fix_session_sets, fix_server_id=999)
    assert result["items"] == [] and result["fixServerIdsSeen"] == [448]


# A build older than the list answers an empty 405 with Allow: GET and its spec does not list
# the route: the error names the missing route and the way round it, not the PAT. The
# classifier itself: tests/test_error_classifier.py.
@pytest.mark.parametrize("arguments", [{}, {"fix_server_id": 448}])
def test_sets_on_a_build_without_the_route_say_so_and_name_the_way_round(cloud, arguments):
    cloud.on("POST", SETS, status=405, headers={"allow": "GET"})
    cloud.serve_spec("configuration", "POST /api/v1/config/bridge/all")
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_fix_session_sets(**arguments))
    message = str(raised.value)
    assert "this Cloud build has no POST " + SETS in message
    assert "get_fix_session_details" in message
    assert "PAT" not in message


def test_sets_keep_the_pat_hint_when_the_405_redirects_to_the_login(cloud):
    cloud.on("POST", SETS, status=405, headers={"allow": "GET", "location": "/account/login"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_fix_session_sets())
    assert "did not accept the PAT" in str(raised.value)
    assert "this Cloud build has no" not in str(raised.value)


def test_sets_keep_a_404_that_names_its_cause(cloud):
    cloud.on("POST", SETS, status=404, json_body={"detail": "Not found"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_fix_session_sets())
    assert "Not found" in str(raised.value)
    assert "this Cloud build has no" not in str(raised.value)


# --- discard_fix_session_set_profile_changes ----------------------------------------------

DETAILS = V1 + "/details"


def stage(cloud, run_tool, before, after, saved=10873):
    """One update_fix_session_set_parameter taking the profile from `before` to `after`."""
    cloud.now("POST", DETAILS, json_body={"profile": profile(last=before, saved=saved)})
    cloud.now("POST", PARAMETER, json_body=profile(last=after, saved=saved))
    return run_tool(server.update_fix_session_set_parameter, PROFILE_ID, "HedgingMultiplier",
                    "1", "EURUSD")


def test_discard_sends_the_saved_revision_the_tool_read(cloud, run_tool):
    assert "othersStaged" not in stage(cloud, run_tool, 10873, 10900)
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    cloud.on("DELETE", REVISION, json_body={"profile": profile(), "configuration": {"x": 1}})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    # Never lastRevision: a revision above the saved one would become the saved one.
    assert cloud.calls[-2:] == [("POST", ALL, {"fixSessionSetId": SET}),
                                ("DELETE", REVISION, {"profileId": PROFILE_ID, "revision": 10873})]
    assert result == {"discarded": True,
                      "before": {"lastRevision": 10900, "lastSavedRevision": 10873},
                      "profile": profile()}


def test_discard_refuses_when_someone_staged_an_edit_before_this_servers(cloud, run_tool):
    # 10890 is an edit a colleague staged in the portal; this server's write came after it.
    assert "not known to be yours" in stage(cloud, run_tool, 10890, 10900)["othersStaged"]
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    assert "not known to be yours" in result["error"] and "Nothing was sent" in result["error"]
    assert "reset_fix_session_set_parameter(" in result["error"]
    assert result["yours"] == ["HedgingMultiplier - EURUSD"]
    assert "DELETE" not in [c[0] for c in cloud.calls]


def test_discard_refuses_when_someone_staged_an_edit_after_this_servers(cloud, run_tool):
    stage(cloud, run_tool, 10873, 10900)
    cloud.on("POST", ALL, json_body={"items": [profile(last=10905, saved=10873)]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    assert "not known to be yours" in result["error"]
    assert "DELETE" not in [c[0] for c in cloud.calls]


def test_discard_refuses_staged_edits_this_server_does_not_remember(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    assert "before it was last restarted" in result["error"] and result["yours"] == []
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET})]


def test_discard_drops_the_edits_of_others_when_the_user_said_so(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    cloud.on("DELETE", REVISION, json_body={"profile": profile()})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID,
                      others_too=True)
    assert result["discarded"] is True
    assert cloud.calls[-1] == ("DELETE", REVISION, {"profileId": PROFILE_ID, "revision": 10873})


def test_discard_sends_nothing_when_nothing_is_staged(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    assert result["discarded"] is False and "nothing staged" in result["note"]
    assert [c[0] for c in cloud.calls] == ["POST"]


def test_discard_sends_nothing_for_a_profile_of_another_set(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, 642)
    assert "not a profile of session set 430" in result["error"]
    assert "645 (Current state)" in result["error"]
    assert len(cloud.calls) == 1


def test_discard_without_a_saved_revision_sends_nothing(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=5, saved=None)]})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID)
    assert "no saved revision" in result["error"]
    assert len(cloud.calls) == 1


def test_discard_returns_a_refusal_of_the_cloud(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile(last=10900, saved=10873)]})
    cloud.on("DELETE", REVISION, status=400, json_body={"detail": "Cannot discard revision that is saved"})
    result = run_tool(server.discard_fix_session_set_profile_changes, SET, PROFILE_ID,
                      others_too=True)
    assert result["error"] == "the Cloud refused the discard"
    assert result["httpStatus"] == 400 and "Cannot discard" in result["body"]["detail"]


# --- get_fix_session_set_apply_result -----------------------------------------------------

def result_row(symbol, ptype, status, message=None, operation_type="ProfileExecution"):
    return {"fixSymbol": symbol, "fixServerId": 1700000001, "operationId": OPERATION,
            "profileId": PROFILE_ID, "componentId": SET, "triggered": "2026-10-15T10:00:00+00:00",
            "executed": "2026-10-15T10:00:01+00:00", "previousValue": "0", "newValue": "5",
            "status": status, "message": message, "runName": "MCP 6.2",
            "parameterType": ptype, "operationType": operation_type}


def result_answer(rows, total=None):
    return {"items": rows, "metaData": {"total": total if total is not None else len(rows),
                                        "hasMore": False}}


def test_result_asks_for_one_operation(cloud, run_tool):
    cloud.on("POST", RESULT, json_body=result_answer([]))
    run_tool(server.get_fix_session_set_apply_result, OPERATION)
    assert cloud.calls == [("POST", RESULT, {"operations": [OPERATION], "skip": 0, "take": 200,
                                             "sorting": "Asc"})]


def test_result_sends_the_filters_under_the_names_the_api_reads(cloud, run_tool):
    cloud.on("POST", RESULT, json_body=result_answer([]))
    run_tool(server.get_fix_session_set_apply_result, f" {OPERATION} ", statuses=["Skip"],
             fix_symbols=["EURUSD"], parameter_types=["bidmarkup", "VirtualLiquidityPool"],
             skip=-1, take=5000)
    assert cloud.calls == [("POST", RESULT, {
        "operations": [OPERATION], "skip": 0, "take": 1000, "sorting": "Asc",
        "statuses": ["Skip"], "fixSymbols": ["EURUSD"],
        "parameterTypes": ["BidMarkup", "VirtualLiquidityPool"]})]


@pytest.mark.parametrize("operation_id", ["", "645", "aaaaaaaa-0000-4000", "not-a-guid"])
def test_result_refuses_what_is_not_an_operation_id(cloud, run_tool, operation_id):
    result = run_tool(server.get_fix_session_set_apply_result, operation_id)
    assert "operation id" in result["error"]
    assert cloud.requests == []


def test_result_refuses_an_unknown_status_or_type(cloud, run_tool):
    assert "Skipped" in run_tool(server.get_fix_session_set_apply_result, OPERATION,
                                 statuses=["Skipped"])["error"]
    result = run_tool(server.get_fix_session_set_apply_result, OPERATION,
                      parameter_types=["Markup"])
    assert "Markup" in result["error"] and "BidMarkup" in result["types"]
    assert cloud.requests == []


def test_result_sorts_rows_into_applied_unchanged_and_not_applied(cloud, run_tool):
    rows = [
        result_row("EURUSD", "VirtualLiquidityPool", "Success"),
        result_row("EURUSD", "BidMarkup", "Skip", "Bid Markup is already set to 0"),
        result_row(None, "HedgingMultiplier", "Skip",
                   "Parameter Hedging multiplier is already absent in the configuration"),
        result_row("XAUUSD", "VirtualLiquidityPool", "Skip", "Symbol sources are already set to x"),
        result_row("AUDCAD", "BidMarkup", "Skip", "Symbol source parameter is marked as deleted."),
        result_row("NOSUCH", "HedgingMultiplier", "Skip", "Symbol source is not set."),
        result_row("EURUSD", "ExecutionDelay", "Skip", "Invalid ExecutionDelay format '50'."),
        result_row("BTCUSD", "AskMarkup", "Failed", "FIX server did not answer"),
    ]
    cloud.on("POST", RESULT, json_body=result_answer(rows))
    result = run_tool(server.get_fix_session_set_apply_result, OPERATION)
    assert result["counts"] == {"applied": 1, "unchanged": 4, "notApplied": 3}
    assert [(r["fixSymbol"], r["parameterType"]) for r in result["notApplied"]] == [
        ("NOSUCH", "HedgingMultiplier"), ("EURUSD", "ExecutionDelay"), ("BTCUSD", "AskMarkup")]
    assert result["items"][2]["fixSymbol"] == "(default)"
    assert result["run"] == {"runName": "MCP 6.2", "componentId": SET, "profileId": PROFILE_ID,
                             "operationType": "ProfileExecution",
                             "triggered": "2026-10-15T10:00:00+00:00",
                             "executed": "2026-10-15T10:00:01+00:00"}
    assert "note" not in result


def test_result_says_when_the_operation_is_not_an_apply(cloud, run_tool):
    cloud.on("POST", RESULT, json_body=result_answer(
        [result_row("EURUSD", "BidMarkup", "Success", operation_type="ProfileParameterUpdate")]))
    result = run_tool(server.get_fix_session_set_apply_result, OPERATION)
    assert "not an apply" in result["note"]


def test_result_without_rows_says_why(cloud, run_tool):
    cloud.on("POST", RESULT, json_body=result_answer([]))
    assert "No rows" in run_tool(server.get_fix_session_set_apply_result, OPERATION)["note"]


def test_result_computes_has_more(cloud, run_tool):
    cloud.on("POST", RESULT, json_body=result_answer([result_row("A", "BidMarkup", "Success")],
                                                     total=40))
    result = run_tool(server.get_fix_session_set_apply_result, OPERATION, take=1)
    assert result["metaData"] == {"total": 40, "hasMore": True}


# --- get_fix_session_set_past_runs --------------------------------------------------------

STATUSES = ["Unknown", "Pending", "InProgress", "Completed", "Failed", "Scheduled", "Canceled",
            "Disabled"]


def test_past_runs_ask_for_every_status_newest_first(cloud, run_tool):
    cloud.on("POST", PAST, json_body={"items": [{"operationId": OPERATION}],
                                      "metaData": {"total": 15, "hasMore": False}})
    result = run_tool(server.get_fix_session_set_past_runs, take=1)
    assert cloud.calls == [("POST", PAST, {"skip": 0, "take": 1, "statuses": STATUSES,
                                           "sorting": "Desc"})]
    assert result["metaData"] == {"total": 15, "hasMore": True}


def test_past_runs_send_the_filters_under_the_names_the_api_reads(cloud, run_tool):
    cloud.on("POST", PAST, json_body={"items": [], "metaData": {"total": 0, "hasMore": False}})
    run_tool(server.get_fix_session_set_past_runs, SET, PROFILE_ID, ["Completed"],
             "2026-10-01T00:00:00.000Z", "2026-10-15T00:00:00.000Z", skip=-2, take=9999)
    assert cloud.calls == [("POST", PAST, {
        "skip": 0, "take": 1000, "statuses": ["Completed"], "sorting": "Desc",
        "components": [SET], "profiles": [PROFILE_ID],
        "from": {"type": "Absolute", "value": "2026-10-01T00:00:00.000Z"},
        "to": {"type": "Absolute", "value": "2026-10-15T00:00:00.000Z"}})]


def test_past_runs_explain_a_bare_500_without_a_period(cloud, run_tool):
    # One schedule with a time zone the Cloud cannot read can fail the page.
    cloud.on("POST", PAST, status=500, json_body={"status": 500, "traceId": "t"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_tool(server.get_fix_session_set_past_runs)
    assert "hint:" in str(raised.value)
    assert "date_from" in str(raised.value)
    assert "Canceled, Disabled, Pending" in str(raised.value)


def test_past_runs_leave_other_500s_as_they_came(cloud, run_tool):
    cloud.on("POST", PAST, status=500, json_body={"status": 500, "traceId": "t"})
    for kwargs in ({"date_from": "2026-01-01T00:00:00.000Z"},
                   {"statuses": ["Completed", "Failed", "InProgress"]}):
        with pytest.raises(httpx.HTTPStatusError) as raised:
            run_tool(server.get_fix_session_set_past_runs, **kwargs)
        assert "time zone" not in str(raised.value)


def test_past_runs_leave_a_403_as_it_came(cloud, run_tool):
    cloud.on("POST", PAST, status=403, json_body={"title": "No access"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_tool(server.get_fix_session_set_past_runs)
    assert "time zone" not in str(raised.value)


def test_past_runs_refuse_an_unknown_status(cloud, run_tool):
    assert "Done" in run_tool(server.get_fix_session_set_past_runs, statuses=["Done"])["error"]
    assert cloud.requests == []


# --- reset_fix_session_set_parameter ------------------------------------------------------

def test_reset_of_a_simple_parameter_goes_to_the_generic_reset(cloud, run_tool):
    before = config([srow("EURUSD", hedgingMultiplier=field(50, isUnsaved=True, isChanged=True))])
    after = config([srow("EURUSD")])
    prepare(cloud, before, after, path=PARAMETER + "/reset")
    result = run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID,
                      "hedgingmultiplier", "eurusd")
    assert cloud.calls == [
        ("POST", ALL, {"fixSessionSetId": SET}),
        ("POST", CONFIG, read_body(10873, "eurusd")),
        ("POST", PARAMETER + "/reset", {"profileId": PROFILE_ID, "type": "HedgingMultiplier",
                                        "fixSymbol": "EURUSD"}),
        ("POST", CONFIG, read_body(10874, "EURUSD")),
    ]
    assert result["reset"] == ["HedgingMultiplier"] and result["fixSymbol"] == "EURUSD"
    assert result["before"] == {"value": 50, "isChanged": True, "isUnsaved": True}
    assert result["after"] == {"value": 0}
    assert result["profile"] == {"profileId": PROFILE_ID, "lastRevision": 10874,
                                 "lastSavedRevision": 10873}


@pytest.mark.parametrize("ptype, path, together, key", [
    ("BidMarkup", "bid-markup", ["BidMarkup"], "bidMarkupGroupOverrides"),
    ("MinSpread", "min-spread", ["MinSpread"], "minSpreadGroupOverrides"),
    ("ExecutionDelay", "execution-delay", ["ExecutionDelay"], "executionDelayRules"),
    ("PriceBandsMarkupMode", "price-band", ["PriceBands", "PriceBandsMarkupMode"], "priceBand"),
    ("VirtualLiquidityPoolsRoutingMapping", "virtual-liquidity-pools-routing-mapping",
     ["VirtualLiquidityPoolsRoutingMapping"], "virtualLiquidityPoolsRoutingMapping"),
    ("VirtualLiquidityPool", "source", ["VirtualLiquidityPool"], "fixSymbolSource"),
])
def test_reset_of_a_structured_parameter_goes_to_its_own_reset(cloud, run_tool, ptype, path,
                                                               together, key):
    row = srow("EURUSD", **{key: field({"x": 1}, isUnsaved=True)})
    prepare(cloud, config([row]), config([srow("EURUSD")]), path=f"{V1}/parameter/{path}/reset")
    result = run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID, ptype, "EURUSD")
    assert cloud.calls[2] == ("POST", f"{V1}/parameter/{path}/reset",
                              {"profileId": PROFILE_ID, "fixSymbol": "EURUSD"})
    assert result["reset"] == together
    assert result["before"] == {"value": {"x": 1}, "isUnsaved": True}


def test_reset_of_a_default_reads_the_defaults_row(cloud, run_tool):
    defaults = srow(None, served=False, hedgingMultiplier=field(10, isUnsaved=True))
    prepare(cloud, config(defaults=defaults), config(), path=PARAMETER + "/reset")
    result = run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID,
                      "HedgingMultiplier", None)
    assert cloud.calls[1] == ("POST", CONFIG, read_body(10873))
    assert cloud.calls[2] == ("POST", PARAMETER + "/reset",
                              {"profileId": PROFILE_ID, "type": "HedgingMultiplier"})
    assert result["fixSymbol"] == "(default)"
    assert result["before"] == {"value": 10, "isUnsaved": True}


@pytest.mark.parametrize("ptype", ["MinSpread", "MaxSpread", "VirtualLiquidityPool"])
def test_reset_refuses_a_per_symbol_type_as_a_default(cloud, run_tool, ptype):
    result = run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID, ptype, None)
    assert "per symbol only" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("ptype, text", [("Markup", "not a session-set parameter type"),
                                         ("Password", "not a parameter of a session-set profile"),
                                         ("PricingVirtualLiquidityPool", "not a parameter")])
def test_reset_refuses_a_type_the_profile_does_not_have(cloud, run_tool, ptype, text):
    assert text in run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID, ptype,
                            "EURUSD")["error"]
    assert cloud.requests == []


def test_reset_sends_nothing_for_a_profile_of_another_set(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    result = run_tool(server.reset_fix_session_set_parameter, SET, 642, "BidMarkup", "EURUSD")
    assert "not a profile of session set" in result["error"]
    assert len(cloud.calls) == 1


def test_reset_returns_a_refusal_of_the_cloud_without_reading_back(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD")]), path=PARAMETER + "/reset", status=403,
            answer={"detail": "User doesn't have permission to edit default parameters"})
    result = run_tool(server.reset_fix_session_set_parameter, SET, PROFILE_ID,
                      "HedgingMultiplier", "EURUSD")
    assert result["httpStatus"] == 403 and "refused" in result["error"]
    assert len(cloud.calls) == 3


def test_reset_needs_the_symbol_argument_named(cloud):
    # FastMCP drops an argument it does not know. Were core_symbol optional, a misspelt
    # name would reset the DEFAULT of the set; required, the call fails and nothing is sent.
    with pytest.raises(ToolError, match="core_symbol"):
        call_mcp("reset_fix_session_set_parameter", {
            "fix_session_set_id": SET, "profile_id": PROFILE_ID, "parameter_type": "BidMarkup",
            "fix_symbol": "EURUSD"})
    assert cloud.requests == []


# --- set_fix_session_set_structured_parameter ----------------------------------------------

def overrides(*rules):
    return {"overrides": [{"patterns": list(p), "value": v} for p, v in rules]}


def test_structured_markup_as_one_number_goes_to_v2_for_both_sessions(cloud, run_tool):
    after = config([srow("EURUSD", bidMarkupGroupOverrides=field(
        {"quote": overrides(((), 5)), "trade": overrides(((), 5))}, isUnsaved=True))])
    prepare(cloud, config([srow("EURUSD")]), after, path=f"{V2}/parameter/bid-markup")
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "bidmarkup", 5, "eurusd")
    assert cloud.calls[2] == ("POST", f"{V2}/parameter/bid-markup", {
        "profileId": PROFILE_ID, "fixSymbol": "EURUSD",
        "value": {"quote": overrides(((), 5)), "trade": overrides(((), 5))}})
    assert cloud.calls[3] == ("POST", CONFIG, read_body(10874, "EURUSD"))
    assert result["staged"] is True and result["parameterType"] == "BidMarkup"
    assert result["after"]["isUnsaved"] is True
    assert result["before"] == {"value": None}


def test_structured_markup_takes_rules_per_session(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD")]), config([srow("EURUSD")]),
            path=f"{V2}/parameter/ask-markup")
    run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID, "AskMarkup",
             {"quote": [{"patterns": ["VIP*"], "value": 2}, {"value": 5}],
              "trade": {"overrides": [{"patterns": [], "value": 3}]}}, "EURUSD")
    assert cloud.calls[2][2]["value"] == {"quote": overrides((["VIP*"], 2), ((), 5)),
                                          "trade": overrides(((), 3))}


def test_structured_value_as_read_is_accepted(cloud, run_tool):
    read = field({"quote": overrides(((), 1)), "trade": overrides(((), 2))}, isDefault=False)
    prepare(cloud, config([srow("EURUSD")]), config([srow("EURUSD")]),
            path=f"{V2}/parameter/bid-markup")
    run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID, "BidMarkup",
             read, "EURUSD")
    assert cloud.calls[2][2]["value"] == {"quote": overrides(((), 1)), "trade": overrides(((), 2))}


@pytest.mark.parametrize("value, text", [
    ({"quote": 5}, "trade is missing"),
    ({"trade": [{"value": 1}]}, "quote is missing"),
    ({"quote": 1, "trade": 1, "stp": 1}, "unknown field(s) ['stp']"),
    ({"quote": [{"pattern": ["VIP*"], "value": 2}], "trade": 1}, "unknown field(s) ['pattern']"),
    ({"quote": [], "trade": 1}, "at least one rule"),
    ({"quote": [{"patterns": ["A"], "value": "2"}], "trade": 1}, "whole number"),
    ({"quote": [{"patterns": "A", "value": 2}], "trade": 1}, "list of client-group masks"),
    ({"quote": {"rules": []}, "trade": 1}, "unknown field(s) ['rules']"),
    (True, "one number for both sessions"),
    ("5", "one number for both sessions"),
])
def test_structured_markup_refuses_a_value_the_tool_cannot_send_as_meant(cloud, run_tool,
                                                                         value, text):
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "BidMarkup", value, "EURUSD")
    assert text in result["error"]
    assert cloud.requests == []


def test_structured_spread_is_refused_as_a_default(cloud, run_tool):
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "MaxSpread", 10, None)
    assert "per symbol only" in result["error"]
    assert cloud.requests == []


def test_structured_default_markup_goes_without_a_symbol(cloud, run_tool):
    prepare(cloud, config(), config(), path=f"{V2}/parameter/bid-markup")
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "BidMarkup", 1, None)
    assert "fixSymbol" not in cloud.calls[2][2]
    assert cloud.calls[1] == ("POST", CONFIG, read_body(10873))
    assert result["fixSymbol"] == "(default)"


def test_structured_execution_delay_goes_to_v2_in_a_parameter_object(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD")]), config([srow("EURUSD")]),
            path=f"{V2}/parameter/execution-delay")
    run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID, "ExecutionDelay",
             [{"minMs": 50, "maxMs": 100, "tag": 1, "glob": "VIP*"}, {"minMs": 0, "maxMs": 10}],
             "EURUSD")
    assert cloud.calls[2] == ("POST", f"{V2}/parameter/execution-delay", {
        "profileId": PROFILE_ID, "fixSymbol": "EURUSD",
        "parameter": {"valueType": "CustomType", "isDefault": False, "isReadOnly": False,
                      "value": {"rules": [{"minMs": 50, "maxMs": 100, "tag": 1, "glob": "VIP*"},
                                          {"minMs": 0, "maxMs": 10}]}}})


@pytest.mark.parametrize("value, text", [
    ({"rules": []}, "at least one rule"),
    ([{"minMs": 1}], "minMs and maxMs are required"),
    ([{"minMs": 1, "maxMs": 2, "tags": 1}], "unknown field(s) ['tags']"),
    ({"rule": [{"minMs": 1, "maxMs": 2}]}, "unknown field(s) ['rule']"),
    (["50-100"], "give {"),
])
def test_structured_execution_delay_refuses_a_malformed_value(cloud, run_tool, value, text):
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "ExecutionDelay", value, "EURUSD")
    assert text in result["error"]
    assert cloud.requests == []


def test_structured_price_bands_go_to_v1_with_the_mode(cloud, run_tool):
    prepare(cloud, config([srow("XAUUSD")]), config([srow("XAUUSD")]),
            path=f"{V1}/parameter/price-band")
    run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
             "PriceBandsMarkupMode", {"markupMode": "LastBand", "priceBands": [
                 {"volume": 10, "markup": 0}, {"volume": 90.5, "spread": 3}]}, "XAUUSD")
    assert cloud.calls[2] == ("POST", f"{V1}/parameter/price-band", {
        "profileId": PROFILE_ID, "fixSymbol": "XAUUSD",
        "parameter": {"valueType": "CustomType", "isDefault": False, "isReadOnly": False,
                      "value": {"markupMode": 1, "priceBands": [
                          {"volume": 10, "markup": 0}, {"volume": 90.5, "markup": 0, "spread": 3}]}}})


@pytest.mark.parametrize("value, text", [
    ({"markupMode": 2, "priceBands": [{"volume": 1, "markup": 1}]}, "markupMode"),
    ({"markupMode": 0, "priceBands": []}, "at least one band"),
    ({"markupMode": 0, "priceBands": [{"volume": "1", "markup": 1}]}, "volume is a number"),
    ({"markupMode": 0, "priceBands": [{"volume": 1, "markup": 1.5}]}, "whole number"),
    ({"markupMode": 0, "priceBands": [{"volume": 1, "markUp": 1}]}, "unknown field(s) ['markUp']"),
    ({"mode": 0, "priceBands": [{"volume": 1}]}, "unknown field(s) ['mode']"),
    ([{"volume": 1, "markup": 1}], 'value: {"markupMode"'),
])
def test_structured_price_bands_refuse_a_malformed_value(cloud, run_tool, value, text):
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "PriceBands", value, "XAUUSD")
    assert text in result["error"]
    assert cloud.requests == []


def test_structured_pool_routing_goes_to_v1_with_ids_as_numbers(cloud, run_tool):
    prepare(cloud, config(), config(), path=f"{V1}/parameter/virtual-liquidity-pools-routing-mapping")
    run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
             "VirtualLiquidityPoolsRoutingMapping",
             {"mappings": [{"virtualLiquidityPoolId": 1001, "matchingEngineSenderId": SENDER,
                            "groups": ["real*"]}, {"virtualLiquidityPoolId": 1002, "login": "77"}]},
             None)
    assert cloud.calls[2][2]["parameter"]["value"] == {"mappings": [
        {"virtualLiquidityPoolId": 1001, "matchingEngineSenderId": 1700000002, "groups": ["real*"]},
        {"virtualLiquidityPoolId": 1002, "login": "77"}]}


@pytest.mark.parametrize("value, text", [
    ({"mappings": []}, "at least one mapping"),
    ([{"groups": ["a"]}], "virtualLiquidityPoolId"),
    ([{"virtualLiquidityPoolId": 1, "group": ["a"]}], "unknown field(s) ['group']"),
])
def test_structured_pool_routing_refuses_a_malformed_value(cloud, run_tool, value, text):
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "VirtualLiquidityPoolsRoutingMapping", value, None)
    assert text in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("rows, text", [
    ([srow("EURUSD", served=False)], "has no source"),
    ([srow("EURUSD.1")], "has no source"),
    ([], "has no source"),
])
def test_structured_refuses_a_symbol_the_set_does_not_serve(cloud, run_tool, rows, text):
    # The apply would skip it: "Symbol source is not set.", inside a Completed run.
    prepare(cloud, config(rows))
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "BidMarkup", 1, "EURUSD")
    assert text in result["error"]
    assert [c[0] for c in cloud.calls] == ["POST", "POST"]


def test_structured_refuses_a_read_only_parameter(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD", bidMarkupGroupOverrides=field(None, isReadOnly=True))]))
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "BidMarkup", 1, "EURUSD")
    assert "read-only" in result["error"]
    assert len(cloud.calls) == 2


@pytest.mark.parametrize("ptype, tool", [
    ("VirtualLiquidityPool", "set_fix_session_set_symbol_source"),
    ("HedgingMultiplier", "update_fix_session_set_parameter"),
])
def test_structured_names_the_tool_of_another_type(cloud, run_tool, ptype, tool):
    assert tool in run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                            ptype, 1, "EURUSD")["error"]
    assert cloud.requests == []


def test_structured_returns_a_refusal_of_the_cloud(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD")]), path=f"{V2}/parameter/min-spread", status=400,
            answer={"errors": {"Value": ["Minimum Spread can't be negative."]}})
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "MinSpread", -1, "EURUSD")
    assert result["httpStatus"] == 400 and "nothing was staged" in result["error"]
    assert len(cloud.calls) == 3


KEPT = {"title": "Application error.", "status": 500,
        "detail": "Invalid format: 999999:'1001'. Liquidity pool ID 999999 not found"}
ROUTING = f"{V1}/parameter/virtual-liquidity-pools-routing-mapping"
UNKNOWN_POOL = {"mappings": [{"virtualLiquidityPoolId": 999999, "login": "1001"}]}


def test_structured_says_when_a_500_kept_the_write(cloud, run_tool):
    # The answer is a 500 and the profile has a new revision all the same.
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", ALL, json_body={"items": [profile(last=10874)]})
    cloud.on("POST", CONFIG, json_body=config())
    cloud.on("POST", ROUTING, status=500, json_body=KEPT)
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "VirtualLiquidityPoolsRoutingMapping", UNKNOWN_POOL, None)
    assert result["staged"] is True and result["httpStatus"] == 500
    assert "kept the write: revision 10874 is staged" in result["error"]
    assert "discard_fix_session_set_profile_changes" in result["error"]
    assert result["profile"] == {"profileId": PROFILE_ID, "lastRevision": 10874,
                                 "lastSavedRevision": 10873}
    assert [c[1] for c in cloud.calls] == [ALL, CONFIG, ROUTING, ALL]


def test_structured_says_nothing_was_staged_when_a_500_left_the_revision(cloud, run_tool):
    prepare(cloud, config(), path=ROUTING, status=500, answer=KEPT)
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "VirtualLiquidityPoolsRoutingMapping", UNKNOWN_POOL, None)
    assert "nothing was staged" in result["error"] and "staged" not in result


def test_structured_says_when_it_cannot_tell_what_a_500_left(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", ALL, status=503, text="unavailable")
    cloud.on("POST", CONFIG, json_body=config())
    cloud.on("POST", ROUTING, status=500, json_body=KEPT)
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "VirtualLiquidityPoolsRoutingMapping", UNKNOWN_POOL, None)
    assert "is not known" in result["error"] and "10873" in result["error"]


def test_structured_says_when_the_staged_value_cannot_be_read_back(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", CONFIG, json_body=config())
    cloud.on("POST", CONFIG, status=500, json_body=KEPT)
    cloud.on("POST", ROUTING, json_body=written())
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "VirtualLiquidityPoolsRoutingMapping", UNKNOWN_POOL, None)
    assert result["staged"] is True and result["after"] is None
    assert "could not be read back" in result["warning"] and "999999" in result["warning"]
    assert result["next"].startswith("discard_fix_session_set_profile_changes")


def test_a_profile_the_cloud_cannot_read_names_the_discard(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    cloud.on("POST", CONFIG, status=500, json_body=KEPT)
    with pytest.raises(httpx.HTTPStatusError, match="discard_fix_session_set_profile_changes"):
        run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                 "VirtualLiquidityPoolsRoutingMapping", UNKNOWN_POOL, None)
    assert [c[1] for c in cloud.calls] == [ALL, CONFIG]


def test_structured_warns_when_the_profile_reports_errors(cloud, run_tool):
    after = config([srow("EURUSD", executionDelayRules=field(None, errors=["Invalid format"]))])
    prepare(cloud, config([srow("EURUSD")]), after, path=f"{V2}/parameter/execution-delay")
    result = run_tool(server.set_fix_session_set_structured_parameter, SET, PROFILE_ID,
                      "ExecutionDelay", {"rules": [{"minMs": 1, "maxMs": 2}]}, "EURUSD")
    assert "errors" in result["warning"]


def test_structured_needs_the_symbol_argument_named(cloud):
    with pytest.raises(ToolError, match="core_symbol"):
        call_mcp("set_fix_session_set_structured_parameter", {
            "fix_session_set_id": SET, "profile_id": PROFILE_ID, "parameter_type": "BidMarkup",
            "value": 5, "symbol": "EURUSD"})
    assert cloud.requests == []


# --- set_fix_session_set_symbol_source ----------------------------------------------------

def entry(session, sender=SENDER, base=1, stream=1000, name="EURUSD", **extra):
    return {"sessionType": session, "matchingEngineSenderId": sender, "baseStreamId": base,
            "streamId": stream, "ecnSymbolName": name, **extra}


def test_source_adds_a_symbol_the_set_does_not_serve(cloud, run_tool):
    after = config([srow("DEMO_FX_1", fixSymbolSource=field(SOURCE, isUnsaved=True))])
    prepare(cloud, config([]), after, path=f"{V1}/parameter/source")
    result = run_tool(server.set_fix_session_set_symbol_source, SET, PROFILE_ID, "DEMO_FX_1", 5,
                      [entry("quotesession"), entry("TradeSession", sender=int(SENDER))])
    assert cloud.calls[1] == ("POST", CONFIG, read_body(10873, "DEMO_FX_1"))
    assert cloud.calls[2] == ("POST", f"{V1}/parameter/source", {
        "profileId": PROFILE_ID, "fixSymbol": "DEMO_FX_1", "sourceParameter": {
            "value": {"fixDecimalPlaces": 5, "sessionSources": [
                {"sessionType": "QuoteSession", "matchingEngineSenderId": 1700000002,
                 "baseStreamId": 1, "streamId": 1000, "ecnSymbolName": "EURUSD"},
                {"sessionType": "TradeSession", "matchingEngineSenderId": 1700000002,
                 "baseStreamId": 1, "streamId": 1000, "ecnSymbolName": "EURUSD"}]},
            "markedAsDeleted": False}})
    assert result["newSymbol"] is True and result["before"] is None
    assert result["after"]["isUnsaved"] is True


def test_source_of_a_served_symbol_keeps_its_spelling(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD")]), config([srow("EURUSD")]),
            path=f"{V1}/parameter/source")
    result = run_tool(server.set_fix_session_set_symbol_source, SET, PROFILE_ID, "eurusd", 5,
                      [entry("QuoteSession"), entry("TradeSession", sender="91515", base=None,
                                                    stream=None, name="EURUSD")])
    assert cloud.calls[2][2]["fixSymbol"] == "EURUSD"
    assert result["newSymbol"] is False


@pytest.mark.parametrize("sources, text", [
    ([entry("QuoteSession")], "give one source for each"),
    ([entry("QuoteSession"), entry("TradeSession"), entry("StpSession")], "give one source for each"),
    ([entry("QuoteSession"), entry("quotesession")], "listed twice"),
    ([entry("QuoteSession", stream=1005), entry("TradeSession")], "no source of this set"),
    ([entry("QuoteSession", sender="91515", base=None, stream=None), entry("TradeSession")],
     "serves only ['TradeSession']"),
    ([entry("QuoteSession", name="GBPUSD"), entry("TradeSession")], "does not carry 'GBPUSD'"),
])
def test_source_refuses_what_the_set_cannot_use(cloud, run_tool, sources, text):
    prepare(cloud, config([]))
    result = run_tool(server.set_fix_session_set_symbol_source, SET, PROFILE_ID, "EURUSD", 5,
                      sources)
    assert text in result["error"]
    assert [c[0] for c in cloud.calls] == ["POST", "POST"] or cloud.requests == []


@pytest.mark.parametrize("symbol, places, sources, text", [
    ("", 5, [entry("QuoteSession")], "without spaces"),
    (" EURUSD", 5, [entry("QuoteSession")], "without spaces"),
    ("EURUSD", 13, [entry("QuoteSession")], "0 to 12"),
    ("EURUSD", True, [entry("QuoteSession")], "0 to 12"),
    ("EURUSD", 5, [], "one entry per session"),
    ("EURUSD", 5, [entry("QuoteSession", stream_id=1000)], "unknown field(s) ['stream_id']"),
    ("EURUSD", 5, [entry("Quote")], "sessionType is"),
    ("EURUSD", 5, [entry("QuoteSession", sender=None)], "matchingEngineSenderId is required"),
    ("EURUSD", 5, [entry("QuoteSession", stream="x")], "are ids"),
    ("EURUSD", 5, [entry("QuoteSession", name=" EURUSD")], "ecnSymbolName"),
])
def test_source_refuses_a_malformed_call_before_reading(cloud, run_tool, symbol, places, sources,
                                                         text):
    result = run_tool(server.set_fix_session_set_symbol_source, SET, PROFILE_ID, symbol, places,
                      sources)
    assert text in result["error"]
    assert cloud.requests == []


def test_source_sends_nothing_for_a_profile_of_another_set(cloud, run_tool):
    cloud.on("POST", ALL, json_body={"items": [profile()]})
    result = run_tool(server.set_fix_session_set_symbol_source, SET, 642, "EURUSD", 5,
                      [entry("QuoteSession"), entry("TradeSession")])
    assert "not a profile of session set" in result["error"]
    assert len(cloud.calls) == 1


def test_source_refuses_a_read_only_source(cloud, run_tool):
    prepare(cloud, config([srow("EURUSD", fixSymbolSource=field(SOURCE, isReadOnly=True))]))
    result = run_tool(server.set_fix_session_set_symbol_source, SET, PROFILE_ID, "EURUSD", 5,
                      [entry("QuoteSession"), entry("TradeSession")])
    assert "read-only" in result["error"]
    assert len(cloud.calls) == 2


# --- update_ / delete_fix_session_set_parameter: the routing ------------------------------

@pytest.mark.parametrize("ptype, tool", [
    ("BidMarkup", "set_fix_session_set_structured_parameter"),
    ("askmarkup", "set_fix_session_set_structured_parameter"),
    ("MinSpread", "set_fix_session_set_structured_parameter"),
    ("MaxSpread", "set_fix_session_set_structured_parameter"),
    ("ExecutionDelay", "set_fix_session_set_structured_parameter"),
    ("PriceBands", "set_fix_session_set_structured_parameter"),
    ("PriceBandsMarkupMode", "set_fix_session_set_structured_parameter"),
    ("VirtualLiquidityPoolsRoutingMapping", "set_fix_session_set_structured_parameter"),
    ("VirtualLiquidityPool", "set_fix_session_set_symbol_source"),
])
def test_update_refuses_a_structured_type_and_names_its_tool(cloud, run_tool, ptype, tool):
    result = run_tool(server.update_fix_session_set_parameter, PROFILE_ID, ptype, "5", "EURUSD")
    assert tool in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


@pytest.mark.parametrize("ptype, text", [("Markup", "not a session-set parameter type"),
                                         ("TargetCompId", "not a parameter of a session-set")])
def test_update_and_delete_refuse_a_type_the_profile_does_not_have(cloud, run_tool, ptype, text):
    assert text in run_tool(server.update_fix_session_set_parameter, PROFILE_ID, ptype, "1")["error"]
    assert text in run_tool(server.delete_fix_session_set_parameter, PROFILE_ID, ptype)["error"]
    assert cloud.requests == []


def test_update_sends_a_simple_type_in_the_api_spelling(cloud, run_tool):
    cloud.on("POST", PARAMETER, json_body=written())
    run_tool(server.update_fix_session_set_parameter, PROFILE_ID, "abookvolumeincrement", "1",
             "EURUSD")
    assert cloud.calls == [("POST", PARAMETER, {"profileId": PROFILE_ID,
                                                "type": "ABookVolumeIncrement",
                                                "fixSymbol": "EURUSD", "stringValue": "1"})]


@pytest.mark.parametrize("ptype, path, together", [
    ("BidMarkup", "bid-markup", ["BidMarkup"]),
    ("MaxSpread", "max-spread", ["MaxSpread"]),
    ("ExecutionDelay", "execution-delay", ["ExecutionDelay"]),
    ("PriceBandsMarkupMode", "price-band", ["PriceBands", "PriceBandsMarkupMode"]),
    ("VirtualLiquidityPoolsRoutingMapping", "virtual-liquidity-pools-routing-mapping",
     ["VirtualLiquidityPoolsRoutingMapping"]),
    ("VirtualLiquidityPool", "source", ["VirtualLiquidityPool"]),
])
def test_delete_sends_a_structured_type_to_its_own_endpoint(cloud, run_tool, ptype, path, together):
    cloud.on("DELETE", f"{V1}/parameter/{path}", json_body=written())
    result = run_tool(server.delete_fix_session_set_parameter, PROFILE_ID, ptype, "EURUSD")
    assert cloud.calls == [("DELETE", f"{V1}/parameter/{path}",
                            {"profileId": PROFILE_ID, "fixSymbol": "EURUSD"})]
    assert result["deletedTogether"] == together and result["scope"] == "symbol EURUSD"


def test_delete_of_a_structured_default_goes_without_a_symbol(cloud, run_tool):
    cloud.on("DELETE", f"{V1}/parameter/execution-delay", json_body=written())
    result = run_tool(server.delete_fix_session_set_parameter, PROFILE_ID, "ExecutionDelay")
    assert cloud.calls == [("DELETE", f"{V1}/parameter/execution-delay", {"profileId": PROFILE_ID})]
    assert result["scope"].startswith("default")


@pytest.mark.parametrize("ptype", ["MinSpread", "MaxSpread", "VirtualLiquidityPool"])
def test_delete_refuses_a_per_symbol_type_as_a_default(cloud, run_tool, ptype):
    assert "per symbol only" in run_tool(server.delete_fix_session_set_parameter, PROFILE_ID,
                                         ptype)["error"]
    assert cloud.requests == []


def test_delete_of_a_structured_type_explains_the_bare_500(cloud):
    cloud.on("DELETE", f"{V1}/parameter/bid-markup", status=500,
             json_body={"status": 500, "traceId": "00-a-b-00"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.delete_fix_session_set_parameter(99999999, "BidMarkup", "EURUSD"))
    assert "profile_id does not exist" in str(raised.value)


def test_every_structured_route_is_a_path_of_the_spec():
    # The contract snapshot lists every route of both versions; a route named here that the
    # Cloud does not have would answer 404 only live.
    import contract
    spec = contract.spec_for(V1)
    paths = spec["paths"]
    for entry_ in [*server._SET_STRUCTURED.values(), server._SET_SOURCE_ROUTE]:
        for base in (V1, V2):
            assert {"post", "delete"} <= set(paths[f"{base}/parameter/{entry_['path']}"])
            assert "post" in paths[f"{base}/parameter/{entry_['path']}/reset"]
    assert json.dumps(sorted(server._SET_API_TYPES)) == json.dumps(sorted(
        spec["components"]["schemas"]
        ["FixServer.Commands.ResetFixSessionSetParameterValueCommand"]["allOf"][1]
        ["properties"]["type"]["enum"]))
