"""create_liquidity_provider, update_liquidity_provider and set_lp_symbols.

The three routes are in the spec snapshots, though no Cloud release up to v26.12.3 has them, so
the contract check reads every body sent here but those a test gets wrong on purpose. These
tests also pin the bodies by hand: the field names, that a rename carries the LEI the LP holds,
that a symbol list carries every symbol the call does not remove, and that
__skipValidation never goes out.
"""

import asyncio
import json

import httpx
import pytest

import contract
import server

CFG = "/api/v1/config/"
LP_ROOT = CFG + "liquidity-provider"
LP_ALL = LP_ROOT + "/all"
LP_SYMBOLS = LP_ROOT + "/symbols"

LP, OTHER = 42, 43
EMPTY_405 = {"status": 405, "headers": {"allow": "GET"}}
NOT_FOUND = {"status": 404, "title": "Not Found", "detail": "Liquidity provider is not found"}
NO_PERMISSION = {"status": 403, "title": "Forbidden",
                 "detail": "User doesn't have required permission 'LiquidityProviderEdit'"}


def lp_item(lp_id=LP, name="LP-A", lei="EXAMPLELEI0000000001"):
    return {"id": str(lp_id), "name": name, "location": "Equinix London (LD4)",
            "quoteSessionConnectorType": "LMAX FIX Connector",
            "tradeSessionConnectorType": "LMAX FIX Connector", "lei": lei}


def listed(*items):
    return {"items": list(items), "metaData": {"total": len(items), "hasMore": False}}


def spike(percentage=None, points=None, ticks=3):
    """A price filter as the read writes it: the spike that is not set is null."""
    return {"priceChangePercentage": percentage, "priceChangePoints": points, "tickCount": ticks}


def row(name, connector, markup=0, price_filter=None, engines=()):
    """A symbol of an LP as liquidity-provider/symbols answers it on a Cloud with the
    symbol-list route: the price filter, the engines that use it and inUse are there."""
    return {"name": name, "connectorSymbolName": connector, "digits": 5, "type": "Forex",
            "marginCurrency": "EUR", "profitCurrency": "USD", "contractSize": 100000,
            "initialMargin": 0, "tickSize": 0, "tickValue": 0, "markup": markup,
            "priceFilter": price_filter,
            "matchingEngines": [{"id": str(7 + i), "name": n} for i, n in enumerate(engines)],
            "inUse": bool(engines), "isCoreSymbol": True, "description": None}


EUR = row("EURUSD", "EUR/USD", engines=("ME London",))
GBP = row("GBPUSD", "GBP/USD", 2.0, spike(percentage=0.5))
OIL = row("OIL", "XTIUSD", 0, spike(points=20, ticks=2))


def entry(source, **changed):
    """The entry of the symbol list for a row of the read, with `changed` fields."""
    markup = source["markup"]
    return {"name": source["name"], "connectorSymbolName": source["connectorSymbolName"],
            "markup": int(markup) if float(markup).is_integer() else markup,
            "priceFilter": source["priceFilter"], **changed}


def symbols(*rows):
    return {"items": list(rows)}


def paths(cloud):
    return [(r.method, r.url.path) for r in cloud.requests]


def put_body(cloud):
    return json.loads(next(r for r in cloud.requests if r.method == "PUT").content)


@pytest.fixture
def lp_pat(monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "lp", "lp-pat")


@pytest.fixture
def lost(monkeypatch):
    """Make one server helper fail the way a timed-out request does."""
    def install(name):
        async def no_answer(*args, **kwargs):
            raise httpx.ReadTimeout("timed out")
        monkeypatch.setattr(server, name, no_answer)
    return install


# --- the three routes are newer than the newest Cloud release ------------------------------

@pytest.mark.parametrize("route", [("POST", LP_ROOT), ("PUT", LP_ROOT), ("PUT", LP_SYMBOLS)])
def test_the_three_writes_are_checked_against_the_spec(route):
    method, path = route
    assert route not in contract.NOT_IN_SPEC
    assert method.lower() in contract.spec_for(path)["paths"][path]


@pytest.mark.parametrize("name", ["create_liquidity_provider", "update_liquidity_provider",
                                  "set_lp_symbols"])
def test_each_tool_says_it_needs_a_cloud_that_has_the_route(name):
    tools = {tool.name: tool.description for tool in asyncio.run(server.mcp.list_tools())}
    text = " ".join(tools[name].split())
    assert "ONLY ON A CLOUD THAT HAS THIS ROUTE" in text
    assert "an empty 404 / 405" in text


def test_set_lp_symbols_says_how_it_relates_to_update_lp_symbols():
    tools = {tool.name: tool.description for tool in asyncio.run(server.mcp.list_tools())}
    text = " ".join(tools["set_lp_symbols"].split())
    assert "update_lp_symbols" in text and "Excel import" in text
    assert "__skipValidation" not in text


# --- create_liquidity_provider -------------------------------------------------------------

def test_create_sends_the_name_and_one_type_for_both_sessions(cloud, run_tool):
    cloud.on("POST", LP_ROOT, json_body={"liquidityProviderId": "4711"})
    result = run_tool(server.create_liquidity_provider, "LP-A", "LMAXFixConnector")
    assert cloud.calls == [("POST", LP_ROOT, {
        "name": "LP-A", "quoteSessionConnectorType": "LMAXFixConnector",
        "tradeSessionConnectorType": "LMAXFixConnector"})]   # no location: the Cloud picks
    assert (result["httpStatus"], result["ok"], result["asRole"]) == (200, True, "full")
    assert result["liquidityProviderId"] == 4711           # the Cloud writes a string
    assert "get_liquidity_provider_statuses(4711)" in result["next"]
    assert "NotConfigured or Stopped (ready)" in result["next"]
    assert "Deleted (the create failed)" in result["next"]


@pytest.mark.parametrize("location", [
    "LD4", pytest.param(42, marks=pytest.mark.contract_exempt)])   # a number is read too
def test_create_sends_its_own_trade_type_and_the_location_as_given(cloud, run_tool, location):
    cloud.on("POST", LP_ROOT, json_body={"liquidityProviderId": "4711"})
    run_tool(server.create_liquidity_provider, "LP-A", "LMAXFixConnector",
             trade_session_connector_type="FXCMFixConnector", location=location)
    assert cloud.calls[0][2] == {
        "name": "LP-A", "quoteSessionConnectorType": "LMAXFixConnector",
        "tradeSessionConnectorType": "FXCMFixConnector", "location": location}


@pytest.mark.contract_exempt   # a wrong value on purpose
def test_create_checks_no_value_and_returns_the_refusal_of_the_cloud(cloud, run_tool):
    refusal = {"status": 400, "title": "One or more validation errors occurred.",
               "errors": {"QuoteSessionConnectorType": [
                   "Connector type NoSuchType is not allowed. Allowed types: LMAXFixConnector"]}}
    cloud.on("POST", LP_ROOT, status=400, json_body=refusal)
    result = run_tool(server.create_liquidity_provider, "", "NoSuchType", location="LD99")
    assert cloud.calls[0][2] == {"name": "", "quoteSessionConnectorType": "NoSuchType",
                                 "tradeSessionConnectorType": "NoSuchType", "location": "LD99"}
    assert (result["httpStatus"], result["ok"]) == (400, False)
    assert result["body"] == refusal
    assert "liquidityProviderId" not in result and "next" not in result


def test_create_as_role_sends_that_pat_and_returns_the_refusal(cloud, run_tool, lp_pat):
    cloud.on("POST", LP_ROOT, status=403, json_body=NO_PERMISSION)
    result = run_tool(server.create_liquidity_provider, "LP-A", "LMAXFixConnector",
                      as_role="lp")
    assert cloud.requests[0].headers["authorization"] == "Bearer lp-pat"
    assert (result["httpStatus"], result["asRole"]) == (403, "lp")
    assert "LiquidityProviderEdit" in result["body"]["detail"]


@pytest.mark.parametrize("call", [
    lambda: server.create_liquidity_provider("LP-A", "LMAXFixConnector", as_role="admin"),
    lambda: server.update_liquidity_provider(LP, name="LP-B", as_role="admin"),
    lambda: server.set_lp_symbols(LP, remove=["OIL"], confirm=True, as_role="admin"),
])
def test_an_unknown_role_is_refused_before_anything_is_sent(cloud, call):
    with pytest.raises(RuntimeError, match="Unknown as_role 'admin'"):
        asyncio.run(call())
    assert cloud.requests == []


@pytest.mark.parametrize("call", [
    lambda: server.create_liquidity_provider("LP-A", "LMAXFixConnector", as_role="lp"),
    lambda: server.update_liquidity_provider(LP, name="LP-B", as_role="lp"),
    lambda: server.set_lp_symbols(LP, remove=["OIL"], confirm=True, as_role="lp"),
])
def test_a_role_without_a_pat_names_its_variable_and_sends_nothing(cloud, call):
    with pytest.raises(RuntimeError, match="YB_CLOUD_PAT_TOKEN_LP"):
        asyncio.run(call())
    assert cloud.requests == []


def test_create_without_an_answer_says_the_lp_may_exist(cloud, run_tool, lost):
    lost("_post_status")
    result = run_tool(server.create_liquidity_provider, "LP-A", "LMAXFixConnector")
    assert (result["httpStatus"], result["ok"]) == (None, False)
    assert "may or may not have been created" in result["error"]
    assert "get_liquidity_providers" in result["error"]


def test_create_on_an_older_cloud_returns_its_answer_and_names_the_portal(cloud, run_tool):
    cloud.on("POST", LP_ROOT, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {LP_ALL}")
    result = run_tool(server.create_liquidity_provider, "LP-A", "LMAXFixConnector")
    assert (result["httpStatus"], result["ok"]) == (405, False)
    assert f"this Cloud build has no POST {LP_ROOT}" in result["hint"]
    assert "created on the Cloud portal" in result["hint"]


# --- update_liquidity_provider -------------------------------------------------------------

def test_a_rename_carries_the_lei_the_lp_holds(cloud, run_tool):
    # The request is the whole editable state: an LEI it leaves out is cleared.
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(), lp_item(OTHER, "LP-B", None)))
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(name="LP-New"),
                                              lp_item(OTHER, "LP-B", None)))
    cloud.on("PUT", LP_ROOT, status=200)
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert cloud.calls == [
        ("POST", LP_ALL, {}),
        ("PUT", LP_ROOT, {"liquidityProviderId": LP, "name": "LP-New",
                          "lei": "EXAMPLELEI0000000001"}),
        ("POST", LP_ALL, {})]
    assert result == {
        "httpStatus": 200, "ok": True, "liquidityProviderId": LP, "asRole": "full",
        "sent": {"name": "LP-New", "lei": "EXAMPLELEI0000000001"},
        "before": {"name": "LP-A", "lei": "EXAMPLELEI0000000001"},
        "after": {"name": "LP-New", "lei": "EXAMPLELEI0000000001"},
        "changed": {"name": ["LP-A", "LP-New"]}}


def test_a_new_lei_carries_the_name_the_lp_holds(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(lei=None)))
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(lei="EXAMPLELEI0000000002")))
    cloud.on("PUT", LP_ROOT, status=200)
    result = run_tool(server.update_liquidity_provider, LP, lei="EXAMPLELEI0000000002")
    assert put_body(cloud) == {"liquidityProviderId": LP, "name": "LP-A",
                               "lei": "EXAMPLELEI0000000002"}
    assert result["changed"] == {"lei": [None, "EXAMPLELEI0000000002"]}


def test_clearing_the_lei_is_asked_for_by_name_and_sends_null(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(lei=None)))
    cloud.on("PUT", LP_ROOT, status=200)
    result = run_tool(server.update_liquidity_provider, LP, clear_lei=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "name": "LP-A", "lei": None}
    assert result["changed"] == {"lei": ["EXAMPLELEI0000000001", None]}


@pytest.mark.parametrize("arguments, words", [
    ({}, "Nothing to change"),
    ({"lei": ""}, "would clear the LP's stored LEI"),
    ({"lei": "   "}, "would clear the LP's stored LEI"),
    ({"name": "LP-New", "lei": " "}, "would clear the LP's stored LEI"),
    ({"lei": "EXAMPLELEI0000000002", "clear_lei": True}, "contradict each other"),
])
def test_update_refuses_a_call_that_could_clear_the_lei_unasked(cloud, run_tool, arguments,
                                                                words):
    result = run_tool(server.update_liquidity_provider, LP, **arguments)
    assert words in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


@pytest.mark.contract_exempt   # a wrong value on purpose
def test_update_sends_a_wrong_name_as_given(cloud, run_tool):
    refusal = {"status": 400, "errors": {"Name": ["The Name field is required."]}}
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))
    cloud.on("PUT", LP_ROOT, status=400, json_body=refusal)
    result = run_tool(server.update_liquidity_provider, LP, name="")
    assert put_body(cloud)["name"] == ""
    assert (result["httpStatus"], result["body"], result["changed"]) == (400, refusal, {})


def test_update_says_when_the_list_does_not_show_what_was_accepted(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))   # the same row before and after
    cloud.on("PUT", LP_ROOT, status=200)
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert (result["ok"], result["changed"]) == (True, {})
    assert "does not show the sent name" in result["note"]


def test_update_sends_nothing_for_an_lp_whose_other_value_it_cannot_read(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(OTHER)))
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert "is not in the client's LP list" in result["error"]
    assert "Its LEI could not be read" in result["error"]
    assert "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", LP_ALL)]


def test_update_sends_nothing_when_the_list_gives_no_lei(cloud, run_tool):
    item = lp_item()
    del item["lei"]
    cloud.on("POST", LP_ALL, json_body=listed(item))
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert "gives no LEI" in result["error"] and paths(cloud) == [("POST", LP_ALL)]


def test_update_with_both_values_reaches_the_cloud_for_an_lp_the_list_lacks(cloud, run_tool):
    # A negative test: the Cloud's own answer for an unknown id, a backup, a deleted LP.
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(OTHER)))
    cloud.on("PUT", LP_ROOT, status=404, json_body=NOT_FOUND)
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New", clear_lei=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "name": "LP-New", "lei": None}
    assert (result["httpStatus"], result["body"]) == (404, NOT_FOUND)
    assert (result["before"], result["after"], result["changed"]) == (None, None, None)
    assert "was not in the client's LP list" in result["note"]


def test_update_as_role_reads_with_the_main_pat_and_writes_with_the_role(cloud, run_tool,
                                                                         lp_pat):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))
    cloud.on("PUT", LP_ROOT, status=403, json_body=NO_PERMISSION)
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New", as_role="lp")
    assert [r.headers["authorization"] for r in cloud.requests] == [
        "Bearer test-pat", "Bearer lp-pat", "Bearer test-pat"]
    assert (result["httpStatus"], result["ok"], result["asRole"]) == (403, False, "lp")
    assert result["body"] == NO_PERMISSION and result["changed"] == {}


def test_update_without_an_answer_reads_what_the_lp_holds(cloud, run_tool, lost):
    lost("_put_status")
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(name="LP-New")))
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert result["httpStatus"] is None
    assert "may or may not have been saved" in result["error"]
    assert result["changed"] == {"name": ["LP-A", "LP-New"]}   # it was saved after all


def test_update_on_an_older_cloud_returns_its_answer_and_names_the_portal(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item()))
    cloud.on("PUT", LP_ROOT, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {LP_ALL}")
    result = run_tool(server.update_liquidity_provider, LP, name="LP-New")
    assert (result["httpStatus"], result["ok"], result["changed"]) == (405, False, {})
    assert f"this Cloud build has no PUT {LP_ROOT}" in result["hint"]
    assert "changed on the Cloud portal" in result["hint"]


# --- set_lp_symbols: changes -----------------------------------------------------------------

def test_a_change_sends_the_whole_list_with_every_other_symbol_as_held(cloud, run_tool):
    after = row("EURUSD", "EURUSD", engines=("ME London",))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(after, GBP, OIL))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP,
                      changes=[{"name": "EURUSD", "connectorSymbolName": "EURUSD"}])
    assert cloud.calls == [
        ("POST", LP_SYMBOLS, {"liquidityProviderId": LP}),
        # Only the four fields of a setting, the markup as a whole number, the filters as
        # read - and no __skipValidation.
        ("PUT", LP_SYMBOLS, {"liquidityProviderId": LP, "symbols": [
            entry(EUR, connectorSymbolName="EURUSD"), entry(GBP), entry(OIL)]}),
        ("POST", LP_SYMBOLS, {"liquidityProviderId": LP})]
    assert put_body(cloud)["symbols"][1] == {
        "name": "GBPUSD", "connectorSymbolName": "GBP/USD", "markup": 2,
        "priceFilter": {"priceChangePercentage": 0.5, "priceChangePoints": None,
                        "tickCount": 3}}
    assert result == {
        "httpStatus": 200, "ok": True, "lpId": LP, "asRole": "full", "symbolsSent": 3,
        "changed": [{"name": "EURUSD",
                     "changed": {"connectorSymbolName": ["EUR/USD", "EURUSD"]}}],
        "removed": [], "catalogue": {"before": 3, "after": 3}, "failed": [], "unchanged": []}


def test_a_change_keeps_the_fields_it_leaves_out_and_sets_the_ones_it_names(cloud, run_tool):
    new_filter = {"priceChangePoints": 15, "tickCount": 4}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(GBP))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(
        row("GBPUSD", "GBP/USD", 5, spike(points=15, ticks=4))))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP, changes=[
        {"name": "GBPUSD", "markup": 5, "priceFilter": new_filter}])
    assert put_body(cloud)["symbols"] == [{"name": "GBPUSD", "connectorSymbolName": "GBP/USD",
                                           "markup": 5, "priceFilter": new_filter}]
    assert result["ok"] is True and result["failed"] == []
    assert result["changed"] == [{"name": "GBPUSD", "changed": {
        "markup": [2, 5],
        "priceFilter": [spike(percentage=0.5), spike(points=15, ticks=4)]}}]


def test_null_turns_a_price_filter_off(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(GBP))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(row("GBPUSD", "GBP/USD", 2)))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP,
                      changes=[{"name": "GBPUSD", "priceFilter": None}])
    assert put_body(cloud)["symbols"][0]["priceFilter"] is None
    assert result["changed"][0]["changed"] == {"priceFilter": [spike(percentage=0.5), None]}


def test_a_name_is_found_whatever_its_case_and_the_held_name_is_sent(cloud, run_tool):
    # The Cloud matches a name exactly: another case would be a symbol the LP does not hold.
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(GBP))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    run_tool(server.set_lp_symbols, LP, changes=[{"name": "gbpusd", "markup": 3}])
    assert [s["name"] for s in put_body(cloud)["symbols"]] == ["GBPUSD"]


@pytest.mark.contract_exempt   # a wrong value on purpose
def test_values_go_to_the_cloud_as_given(cloud, run_tool):
    # A negative test reads the Cloud's 400: the tool checks no value.
    refusal = {"status": 400, "errors": {"Symbols": [
        "The connector symbol name of EURUSD cannot be blank"]}}
    both = {"priceChangePercentage": 0, "priceChangePoints": 5, "tickCount": -1}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    cloud.on("PUT", LP_SYMBOLS, status=400, json_body=refusal)
    result = run_tool(server.set_lp_symbols, LP, changes=[
        {"name": "EURUSD", "connectorSymbolName": "  ", "markup": "many"},
        {"name": "GBPUSD", "priceFilter": both}])
    sent = put_body(cloud)["symbols"]
    assert (sent[0]["connectorSymbolName"], sent[0]["markup"]) == ("  ", "many")
    assert sent[1]["priceFilter"] == both
    assert (result["httpStatus"], result["ok"], result["body"]) == (400, False, refusal)
    # nothing was applied: the second read shows the list as it was
    assert (result["changed"], result["removed"]) == ([], [])
    assert "failed" not in result and "warning" not in result


def test_nothing_is_sent_when_the_lp_holds_the_values(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    result = run_tool(server.set_lp_symbols, LP, changes=[
        {"name": "EURUSD", "connectorSymbolName": "EUR/USD"},
        {"name": "GBPUSD", "markup": 2, "priceFilter": {"priceChangePercentage": 0.5,
                                                        "tickCount": 3}}])
    assert paths(cloud) == [("POST", LP_SYMBOLS)]
    assert result == {"ok": True, "changed": [], "removed": [],
                      "unchanged": ["EURUSD", "GBPUSD"],
                      "note": "the LP already holds these values - nothing was sent"}


def test_a_symbol_the_lp_does_not_hold_is_refused_before_the_write(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR))
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "AUDCAD", "markup": 1}],
                      remove=["NZDUSD"], confirm=True)
    assert result["notFound"] == ["AUDCAD", "NZDUSD"]
    assert "This route adds no symbol" in result["error"]
    assert "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", LP_SYMBOLS)]


@pytest.mark.parametrize("arguments", [
    {"changes": [{"name": "EURUSD", "markup": 1}, {"name": "eurusd", "markup": 2}]},
    {"changes": [{"name": "EURUSD", "markup": 1}], "remove": ["EURUSD"]},
    {"remove": ["EURUSD", "EURUSD"]},
])
def test_a_symbol_listed_twice_is_refused_before_the_write(cloud, run_tool, arguments):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    result = run_tool(server.set_lp_symbols, LP, confirm=True, **arguments)
    assert result["listedTwice"] == ["EURUSD"] and "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", LP_SYMBOLS)]


@pytest.mark.parametrize("arguments, words", [
    ({}, "Nothing to change"),
    ({"changes": [], "remove": []}, "Nothing to change"),
    ({"changes": [{"markup": 1}]}, "changes[0]: name is missing"),
    ({"changes": [{"name": " ", "markup": 1}]}, "changes[0]: name is missing"),
    ({"changes": [{"name": "EURUSD"}]}, "changes[0]: no field to change"),
    ({"changes": [{"name": "EURUSD", "connectorName": "X"}]}, "unknown key(s) ['connectorName']"),
    ({"changes": [{"name": "EURUSD", "__skipValidation": True, "markup": 1}]},
     "unknown key(s) ['__skipValidation']"),
    # the keys of update_lp_symbols: the Cloud would drop them and keep an empty filter
    ({"changes": [{"name": "EURUSD", "priceFilter": {"percentage": 0.5, "tickCount": 3}}]},
     "unknown key(s) ['percentage'] in priceFilter"),
    ({"remove": ["EURUSD", ""]}, "remove[1]: a symbol name is missing"),
    ({"symbols": [], "remove": ["EURUSD"]}, "do not pass changes or remove"),
    ({"symbols": [entry(EUR)], "changes": [{"name": "EURUSD", "markup": 1}]},
     "do not pass changes or remove"),
])
def test_a_call_the_tool_cannot_carry_out_as_asked_sends_nothing(cloud, run_tool, arguments,
                                                                 words):
    result = run_tool(server.set_lp_symbols, LP, confirm=True, **arguments)
    assert words in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_a_read_without_in_use_is_an_older_clouds_and_nothing_is_built_from_it(cloud, run_tool):
    # Its rows carry no price filter: a list built from them would turn every filter off.
    old = {k: v for k, v in GBP.items()
           if k not in ("priceFilter", "matchingEngines", "inUse", "isCoreSymbol", "description")}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(old))
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "GBPUSD", "markup": 3}])
    assert "older than the route" in result["error"]
    assert "update_lp_symbols" in result["error"] and "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", LP_SYMBOLS)]


@pytest.mark.parametrize("meta", [{"total": 3, "hasMore": False},
                                  {"total": 2, "hasMore": True}])
def test_a_read_that_says_it_is_not_whole_stops_the_tool(cloud, meta):
    # a list built from one page would remove every symbol beyond it
    cloud.on("POST", LP_SYMBOLS, json_body={"items": [EUR, GBP], "metaData": meta})
    with pytest.raises(RuntimeError, match="is not whole"):
        asyncio.run(server.set_lp_symbols(LP, changes=[{"name": "GBPUSD", "markup": 5}]))
    assert paths(cloud) == [("POST", LP_SYMBOLS)]


def test_a_read_whose_count_is_its_rows_is_whole(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body={"items": [EUR, GBP],
                                            "metaData": {"total": 2, "hasMore": False}})
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "GBPUSD", "markup": 5}],
                      dry_run=True)
    assert result["dryRun"] is True


def test_a_failed_read_is_raised_and_nothing_is_sent(cloud):
    cloud.on("POST", LP_SYMBOLS, status=500, json_body={"status": 500, "traceId": "t"})
    with pytest.raises(httpx.HTTPStatusError, match="no liquidity provider with this id"):
        asyncio.run(server.set_lp_symbols(LP, changes=[{"name": "GBPUSD", "markup": 3}]))
    assert paths(cloud) == [("POST", LP_SYMBOLS)]


def test_dry_run_reads_and_sends_nothing(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "GBPUSD", "markup": 5},
                                                          {"name": "EURUSD", "markup": 0}],
                      remove=["OIL"], confirm=True, dry_run=True)
    assert paths(cloud) == [("POST", LP_SYMBOLS)]
    assert result == {
        "dryRun": True, "lpId": LP,
        "plan": {"change": [{"name": "GBPUSD", "changed": {"markup": [2, 5]}}],
                 "remove": [{"name": "OIL", "inUse": False, "matchingEngines": []}],
                 "unchanged": ["EURUSD"]},
        "symbolsToSend": 2, "note": "nothing was sent"}


# --- set_lp_symbols: removals ----------------------------------------------------------------

def test_a_removal_without_confirm_returns_the_plan_and_sends_nothing(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"])
    assert paths(cloud) == [("POST", LP_SYMBOLS)]
    assert result["dryRun"] is True and result["symbolsToSend"] == 2
    assert result["plan"]["remove"] == [{"name": "OIL", "inUse": False, "matchingEngines": []}]
    assert "is sent only with confirm=True" in result["note"]
    assert "warnings" not in result


def test_a_confirmed_removal_sends_the_list_without_the_symbol(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP, remove=["oil"], confirm=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "symbols": [entry(EUR), entry(GBP)]}
    assert (result["ok"], result["removed"], result["changed"]) == (True, ["OIL"], [])
    assert result["catalogue"] == {"before": 3, "after": 2} and result["failed"] == []


def test_the_plan_warns_that_a_symbol_in_use_cannot_leave(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    result = run_tool(server.set_lp_symbols, LP, remove=["EURUSD"])
    assert result["plan"]["remove"] == [{"name": "EURUSD", "inUse": True,
                                         "matchingEngines": ["ME London"]}]
    assert "in use by a matching engine: ['EURUSD']" in result["warnings"][0]
    assert "remove_liquidity_pool_symbol_configuration" in result["warnings"][0]


def test_the_removal_of_a_symbol_in_use_is_still_the_clouds_to_refuse(cloud, run_tool):
    refusal = {"status": 400, "errors": {"Symbols": [
        "Symbol EURUSD is in use by ME London and cannot be removed"]}}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    cloud.on("PUT", LP_SYMBOLS, status=400, json_body=refusal)
    result = run_tool(server.set_lp_symbols, LP, remove=["EURUSD"], confirm=True)
    assert put_body(cloud)["symbols"] == [entry(GBP)]
    assert (result["httpStatus"], result["ok"], result["body"]) == (400, False, refusal)
    assert result["removed"] == [] and result["catalogue"] == {"before": 2, "after": 2}


def test_the_plan_warns_before_the_last_symbol_leaves(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(OIL))
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"])
    assert result["symbolsToSend"] == 0
    assert any("stops the connector" in w for w in result["warnings"])


# --- set_lp_symbols: what the LP holds afterwards ---------------------------------------------

def test_a_200_whose_values_the_lp_does_not_hold_is_not_ok(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))    # before and after alike
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "GBPUSD", "markup": 5}])
    assert (result["httpStatus"], result["ok"], result["changed"]) == (200, False, [])
    assert result["failed"] == [{"name": "GBPUSD", "differs": {"markup": [2, 5]},
                                 "message": "the LP holds other values than were sent"}]


def test_a_200_after_which_a_removed_symbol_is_still_there_is_not_ok(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, OIL))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"], confirm=True)
    assert result["ok"] is False and result["removed"] == []
    assert result["failed"] == [{"name": "OIL", "message":
                                 "left out of the list, and the LP still holds it"}]


def test_an_error_after_which_the_list_changed_is_said_so(cloud, run_tool):
    # The liquidity manager can apply the list and lose its answer: the Cloud says 400.
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, OIL))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR))
    cloud.on("PUT", LP_SYMBOLS, status=400, json_body={"status": 400, "detail": "try later"})
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"], confirm=True)
    assert (result["httpStatus"], result["ok"], result["removed"]) == (400, False, ["OIL"])
    assert "yet the LP's list changed" in result["warning"]


def test_no_answer_is_returned_and_the_list_is_read_again(cloud, run_tool, lost):
    lost("_put_status")
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, OIL))
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"], confirm=True)
    assert result["httpStatus"] is None and result["ok"] is False
    assert "may or may not have been applied" in result["error"]
    assert paths(cloud) == [("POST", LP_SYMBOLS), ("POST", LP_SYMBOLS)]
    assert result["removed"] == [] and "warning" not in result


def test_a_list_that_cannot_be_read_back_is_not_ok(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, OIL))
    cloud.on("POST", LP_SYMBOLS, status=400, json_body={
        "status": 400, "detail": "The Liquidity Manager could not complete the request."})
    cloud.on("PUT", LP_SYMBOLS, status=200)
    result = run_tool(server.set_lp_symbols, LP, remove=["OIL"], confirm=True)
    assert (result["httpStatus"], result["ok"]) == (200, False)
    assert "could not be read" in result["readBack"]
    assert "get_liquidity_provider_symbols" in result["readBack"]


def test_the_write_waits_longer_than_a_read(cloud, run_tool, monkeypatch):
    patched, seen = server.httpx.AsyncClient, []

    def client(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return patched(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, OIL))
    cloud.on("PUT", LP_SYMBOLS, status=200)
    run_tool(server.set_lp_symbols, LP, remove=["OIL"], confirm=True)
    assert seen == [30.0, server._LP_SET_SYMBOLS_TIMEOUT, 30.0]


def test_set_lp_symbols_as_role_writes_with_that_pat_and_returns_the_refusal(cloud, run_tool,
                                                                            lp_pat):
    refusal = {"status": 403, "detail": "User doesn't have required permission "
                                        "'LiquidityProviderConfigure'"}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP))
    cloud.on("PUT", LP_SYMBOLS, status=403, json_body=refusal)
    result = run_tool(server.set_lp_symbols, LP, changes=[{"name": "GBPUSD", "markup": 5}],
                      as_role="lp")
    assert [r.headers["authorization"] for r in cloud.requests] == [
        "Bearer test-pat", "Bearer lp-pat", "Bearer test-pat"]
    assert (result["httpStatus"], result["ok"], result["asRole"]) == (403, False, "lp")
    assert result["body"] == refusal and result["changed"] == []


# --- set_lp_symbols: a whole list as given ----------------------------------------------------

def test_a_given_list_without_confirm_returns_what_it_would_do(cloud, run_tool):
    given = [entry(GBP, markup=7), {"name": "AUDCAD", "connectorSymbolName": "AUD/CAD"}]
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    result = run_tool(server.set_lp_symbols, LP, symbols=given)
    assert paths(cloud) == [("POST", LP_SYMBOLS)]
    assert result["plan"] == {
        "change": [{"name": "GBPUSD", "changed": {"markup": [2, 7]}}],
        "remove": [{"name": "EURUSD", "inUse": True, "matchingEngines": ["ME London"]},
                   {"name": "OIL", "inUse": False, "matchingEngines": []}],
        "notHeld": ["AUDCAD"]}
    assert result["symbolsToSend"] == 2 and len(result["warnings"]) == 2
    assert "a whole list given as `symbols` is sent only with confirm=True" in result["note"]


@pytest.mark.contract_exempt   # a wrong value on purpose
def test_a_given_list_is_sent_as_it_is(cloud, run_tool):
    # What the checked path refuses: a symbol the LP does not hold, an empty entry, a
    # symbol twice, an extra key - each is the Cloud's to refuse.
    refusal = {"status": 400, "errors": {"Symbols": ["Symbols must not contain empty entries"]}}
    given = [{"name": "AUDCAD", "connectorSymbolName": "AUD/CAD", "markup": 1},
             None, entry(GBP), entry(GBP), {"name": "OIL", "digits": 9}]
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(EUR, GBP, OIL))
    cloud.on("PUT", LP_SYMBOLS, status=400, json_body=refusal)
    result = run_tool(server.set_lp_symbols, LP, symbols=given, confirm=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "symbols": given}
    assert (result["httpStatus"], result["body"], result["symbolsSent"]) == (400, refusal, 5)
    assert "unchanged" not in result


def test_an_empty_given_list_empties_the_lp_only_when_confirmed(cloud, run_tool):
    # Three reads: the plan's, the confirmed call's, and the read-back after the write.
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(OIL))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(OIL))
    cloud.on("POST", LP_SYMBOLS, json_body=symbols())
    cloud.on("PUT", LP_SYMBOLS, status=200)
    plan = run_tool(server.set_lp_symbols, LP, symbols=[])
    assert plan["dryRun"] is True and any("stops the connector" in w for w in plan["warnings"])
    assert ("PUT", LP_SYMBOLS) not in paths(cloud)
    result = run_tool(server.set_lp_symbols, LP, symbols=[], confirm=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "symbols": []}
    assert (result["ok"], result["removed"]) == (True, ["OIL"])


def test_a_given_list_reaches_the_cloud_for_an_lp_whose_list_cannot_be_read(cloud, run_tool):
    # A negative test: the Cloud's own answer for an unknown id or a backup.
    cloud.on("POST", LP_SYMBOLS, status=500, json_body={"status": 500, "traceId": "t"})
    cloud.on("PUT", LP_SYMBOLS, status=404, json_body=NOT_FOUND)
    plan = run_tool(server.set_lp_symbols, LP, symbols=[entry(GBP)])
    assert plan["plan"] == {"heldNotRead": True} and ("PUT", LP_SYMBOLS) not in paths(cloud)
    result = run_tool(server.set_lp_symbols, LP, symbols=[entry(GBP)], confirm=True)
    assert put_body(cloud) == {"liquidityProviderId": LP, "symbols": [entry(GBP)]}
    assert (result["httpStatus"], result["body"]) == (404, NOT_FOUND)
    assert "could not be read" in result["readBack"]


def test_a_given_list_on_an_older_cloud_returns_its_answer_and_names_the_other_tool(cloud,
                                                                                    run_tool):
    old = {k: v for k, v in GBP.items() if k not in ("priceFilter", "inUse")}
    cloud.on("POST", LP_SYMBOLS, json_body=symbols(old))
    cloud.on("PUT", LP_SYMBOLS, status=405, headers={"allow": "POST"})
    cloud.serve_spec("configuration", f"POST {LP_SYMBOLS}")
    result = run_tool(server.set_lp_symbols, LP, symbols=[entry(GBP)], confirm=True)
    assert (result["httpStatus"], result["ok"]) == (405, False)
    assert f"this Cloud build has no PUT {LP_SYMBOLS}" in result["hint"]
    assert "update_lp_symbols" in result["hint"]
