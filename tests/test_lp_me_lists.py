"""The lists of LP connectors and matching engines, the removal of an LP, and the statuses
read of several engines at once.

Both lists answer {items, metaData}, write an id as a string,
and give a pool only {id, name}: its id is the virtual pool's id, the one the pool tools take.
"""

import asyncio

import httpx
import pytest

import server

CFG = "/api/v1/config/"
LP_ALL = CFG + "liquidity-provider/all"
LP_STATUSES = CFG + "liquidity-provider/statuses"
ME_ALL = CFG + "matching-engine/all"
ME_STATUSES = CFG + "matching-engine/statuses"
MAKER = CFG + "fix-session/maker"
QUERY = CFG + "matching-engine/liquidity-pool/symbol/configuration/query"
SPEC = "/api/v2.0/configuration.json"

LP, LP2, ME, ME2 = 4101, 4102, 4201, 4202
EMPTY_405 = {"status": 405, "headers": {"allow": "GET"}}
STUB_501 = {"status": 501, "json_body": {"title": "Not Implemented", "status": 501}}


def lp_item(lp_id, name="LP-A"):
    return {"id": str(lp_id), "name": name, "location": "Equinix London (LD4)",
            "quoteSessionConnectorType": "FIX 4.4", "tradeSessionConnectorType": "FIX 4.4",
            "lei": None}


def me_item(me_id, *pools, name="ME London"):
    return {"id": str(me_id), "name": name, "location": "Equinix London (LD4)",
            "liquidityPools": [{"id": pool_id, "name": f"Pool {pool_id}"} for pool_id in pools]}


def listed(*items):
    return {"items": list(items), "metaData": {"total": len(items), "hasMore": False}}


def state(component_id, status="Running", version="26.11.10"):
    return {"id": str(component_id), "status": status, "version": version}


def maker(maker_id, symbol):
    return {"makerId": str(maker_id), "coreSymbol": symbol, "connectorSymbolName": "",
            "connectorSymbolNameSource": 0}


def pool_row(symbol, *primary, secondary=()):
    return {"coreSymbol": symbol, "primaryMakers": [maker(m, symbol) for m in primary],
            "secondaryMakers": [maker(m, symbol) for m in secondary] or None}


def pool_page(*rows):
    return {"items": list(rows), "metaData": {"total": len(rows), "hasMore": False},
            "refs": {"makers": [], "makerSymbols": []}}


def spec_with_me_list(beta: bool) -> dict:
    """The part of a Cloud's spec _me_list_live reads: matching-engine/all, a stub or not."""
    summary = "Get all matching engines" + (" (BETA)" if beta else "")
    return {"paths": {ME_ALL: {"post": {"summary": summary}}}}


# --- get_liquidity_providers -------------------------------------------------------------

def test_lp_list_sends_an_empty_body_and_gives_ids_as_ints(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP), lp_item(LP2, "LP-B")))
    result = run_tool(server.get_liquidity_providers)
    assert cloud.calls == [("POST", LP_ALL, {})]
    assert [i["id"] for i in result["items"]] == [LP, LP2]
    assert result["items"][0]["quoteSessionConnectorType"] == "FIX 4.4"
    assert "hint" not in result and "status" not in result["items"][0]


def test_lp_list_with_status_reads_every_state_in_one_request(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP), lp_item(LP2)))
    cloud.on("POST", LP_STATUSES, json_body=listed(state(LP, "Stopped", None)))
    result = run_tool(server.get_liquidity_providers, with_status=True)
    assert cloud.calls[1] == ("POST", LP_STATUSES, {"liquidityProviderIds": [LP, LP2]})
    assert [(i["status"], i["version"]) for i in result["items"]] == [("Stopped", None),
                                                                      (None, None)]


def test_lp_list_keeps_the_list_when_the_states_cannot_be_read(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP)))
    cloud.on("POST", LP_STATUSES, status=403, json_body={"status": 403, "detail": "No access"})
    result = run_tool(server.get_liquidity_providers, with_status=True)
    assert result["items"][0]["id"] == LP and "No access" in result["statusError"]


def test_lp_list_that_is_empty_points_at_the_role(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed())
    result = run_tool(server.get_liquidity_providers, with_status=True)
    assert 'get_faq("empty_list")' in result["hint"]
    assert cloud.calls == [("POST", LP_ALL, {})]   # no states read for no LP


def test_lp_list_on_an_older_cloud_names_the_other_way_to_the_ids(cloud):
    cloud.on("POST", LP_ALL, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {LP_STATUSES}")
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_liquidity_providers())
    message = str(raised.value)
    assert f"this Cloud build has no POST {LP_ALL}" in message
    assert "get_fix_sessions_by_maker" in message


# --- get_matching_engines ----------------------------------------------------------------

def test_me_list_gives_each_pool_the_ids_the_pool_tools_take(cloud, run_tool):
    cloud.on("POST", ME_ALL, json_body=listed(me_item(ME, 1000, 1001), me_item(ME2)))
    result = run_tool(server.get_matching_engines)
    assert cloud.calls == [("POST", ME_ALL, {})]
    first, second = result["items"]
    assert first["id"] == ME and first["location"] == "Equinix London (LD4)"
    assert first["liquidityPools"] == [
        {"matchingEngineId": ME, "liquidityPoolId": 1000, "name": "Pool 1000"},
        {"matchingEngineId": ME, "liquidityPoolId": 1001, "name": "Pool 1001"}]
    assert second["liquidityPools"] == []


def test_me_list_with_status_reads_every_state_in_one_request(cloud, run_tool):
    cloud.on("POST", ME_ALL, json_body=listed(me_item(ME, 1000), me_item(ME2)))
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME), state(ME2, "Unknown", None)))
    result = run_tool(server.get_matching_engines, with_status=True)
    assert cloud.calls[1] == ("POST", ME_STATUSES, {"matchingEngineIds": [ME, ME2]})
    assert [i["status"] for i in result["items"]] == ["Running", "Unknown"]


def test_me_list_that_is_empty_points_at_the_role(cloud, run_tool):
    cloud.on("POST", ME_ALL, json_body=listed())
    assert 'get_faq("empty_list")' in run_tool(server.get_matching_engines)["hint"]


def test_me_list_stub_of_an_older_cloud_says_so_and_names_the_other_way(cloud):
    cloud.on("POST", ME_ALL, **STUB_501)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_matching_engines())
    message = str(raised.value)
    assert "only as a placeholder (501 Not Implemented)" in message
    assert "refs.liquidityPools" in message


@pytest.mark.contract_exempt   # a call to a stub the spec marks BETA: the case under test
def test_a_stub_of_a_route_with_no_other_way_names_none(cloud):
    stub = CFG + "matching-engine/state"
    cloud.on("POST", stub, **STUB_501)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server._post(stub, {"matchingEngineId": ME}))
    message = str(raised.value)
    assert message.endswith("a newer Cloud build implements it")


# --- get_matching_engine_statuses --------------------------------------------------------

def test_me_statuses_on_an_older_cloud_asks_about_one_engine_per_request(cloud, run_tool):
    # There the Cloud answers Unknown for healthy engines asked about together.
    cloud.on("GET", SPEC, json_body=spec_with_me_list(beta=True))
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME)))
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME2)))
    cloud.on("POST", ME_STATUSES, json_body=listed())
    result = run_tool(server.get_matching_engine_statuses, [ME, ME2, ME, 999999])
    assert [c for c in cloud.calls if c[0] == "POST"] == [
        ("POST", ME_STATUSES, {"matchingEngineIds": [ME]}),
        ("POST", ME_STATUSES, {"matchingEngineIds": [ME2]}),
        ("POST", ME_STATUSES, {"matchingEngineIds": [999999]})]
    assert result == {"items": [state(ME), state(ME2)],
                      "metaData": {"total": 2, "hasMore": False}, "notReturned": [999999]}


def test_me_statuses_on_a_cloud_with_the_list_asks_once(cloud, run_tool):
    cloud.on("GET", SPEC, json_body=spec_with_me_list(beta=False))
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME), state(ME2)))
    result = run_tool(server.get_matching_engine_statuses, [ME, ME2, 999999])
    assert [c for c in cloud.calls if c[0] == "POST"] == [
        ("POST", ME_STATUSES, {"matchingEngineIds": [ME, ME2, 999999]})]
    assert result["notReturned"] == [999999]


def test_me_statuses_without_a_readable_spec_takes_the_safe_way(cloud, run_tool):
    cloud.on("GET", SPEC, status=500, json_body={"status": 500})
    cloud.on("GET", "/api/v1.0/configuration.json", status=500, json_body={"status": 500})
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME)))
    run_tool(server.get_matching_engine_statuses, [ME, ME2])
    assert [c[2] for c in cloud.calls if c[0] == "POST"] == [
        {"matchingEngineIds": [ME]}, {"matchingEngineIds": [ME2]}]


def test_me_statuses_of_one_engine_reads_no_spec(cloud, run_tool):
    cloud.on("POST", ME_STATUSES, json_body=listed(state(ME)))
    run_tool(server.get_matching_engine_statuses, ME)
    assert cloud.calls == [("POST", ME_STATUSES, {"matchingEngineIds": [ME]})]


# --- delete_liquidity_provider: the dry run ----------------------------------------------

def prepare_plan(cloud, engines=None):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP), lp_item(LP2, "LP-B")))
    cloud.on("POST", LP_STATUSES, json_body=listed(state(LP)))
    cloud.on("POST", MAKER, json_body={
        "items": [{"makerId": str(LP), "connectorType": "FIX 4.4", "fixSessionType":
                   "QuoteSession", "fixSessionName": "QUOTE", "senderCompId": "S",
                   "targetCompId": "T", "remoteHost": "lp.example.test", "remotePort": 1,
                   "isDeleted": False}],
        "metaData": {"total": 1, "hasMore": False}, "refs": {"makers": []}})
    cloud.on("POST", ME_ALL, json_body=engines or listed(me_item(ME, 1000, 1001)))


def test_dry_run_reads_and_sends_nothing(cloud, run_tool):
    prepare_plan(cloud)
    cloud.on("POST", QUERY, json_body=pool_page(
        pool_row("EURUSD", LP), pool_row("GBPUSD", LP, secondary=(LP2,)),
        pool_row("USDJPY", LP2)))
    cloud.on("POST", QUERY, json_body=pool_page(pool_row("XAUUSD", LP2)))
    plan = run_tool(server.delete_liquidity_provider, LP)
    assert all(c[0] == "POST" for c in cloud.calls)
    assert cloud.calls[1] == ("POST", LP_STATUSES, {"liquidityProviderIds": [LP]})
    assert cloud.calls[2] == ("POST", MAKER, {"skip": 0, "take": 1000, "includeDeleted": False,
                                              "makers": [LP]})
    assert [c[2]["liquidityPool"] for c in cloud.calls if c[1] == QUERY] == [
        {"matchingEngineId": ME, "liquidityPoolId": 1000, "baseStreamId": 1},
        {"matchingEngineId": ME, "liquidityPoolId": 1001, "baseStreamId": 1}]
    assert plan["dryRun"] is True
    assert plan["lp"] == {"id": LP, "name": "LP-A", "location": "Equinix London (LD4)",
                          "status": "Running"}
    assert plan["fixSessions"] == [{"fixSessionName": "QUOTE", "fixSessionType": "QuoteSession",
                                    "connectorType": "FIX 4.4"}]
    # EURUSD: LP is its only maker, so it leaves the pool. GBPUSD keeps LP2 as failover.
    assert plan["pools"] == [{"matchingEngineId": ME, "liquidityPoolId": 1000,
                              "name": "Pool 1000", "symbols": ["EURUSD", "GBPUSD"],
                              "lastMakerOf": ["EURUSD"]}]
    assert plan["poolsNotRead"] == [] and "get_symbol_usage" in plan["warning"]
    assert f"delete_liquidity_provider({LP}, confirm=True)" in plan["toDelete"]


def test_dry_run_names_a_pool_it_could_not_read(cloud, run_tool):
    prepare_plan(cloud)
    cloud.on("POST", QUERY, status=404,
             json_body={"status": 404, "detail": "Virtual liquidity pool not found"})
    cloud.on("POST", QUERY, json_body=pool_page(pool_row("XAUUSD", LP2)))
    plan = run_tool(server.delete_liquidity_provider, LP)
    assert plan["pools"] == [] and "warning" not in plan
    assert [p["liquidityPoolId"] for p in plan["poolsNotRead"]] == [1000]
    assert "Virtual liquidity pool not found" in plan["poolsNotRead"][0]["why"]


def test_dry_run_says_when_the_lp_is_outside_the_role(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP2, "LP-B")))
    cloud.on("POST", LP_STATUSES, json_body=listed(state(LP)))
    cloud.on("POST", MAKER, json_body={"items": [], "metaData": {"total": 0, "hasMore": False},
                                       "refs": {"makers": []}})
    cloud.on("POST", ME_ALL, json_body=listed())
    plan = run_tool(server.delete_liquidity_provider, LP)
    [note] = plan["notes"]
    assert "outside the PAT's role" in note and 'get_faq("empty_list")' in note


def test_dry_run_of_a_listed_lp_carries_no_note(cloud, run_tool):
    prepare_plan(cloud, engines=listed())
    assert "notes" not in run_tool(server.delete_liquidity_provider, LP)


def test_dry_run_refuses_an_lp_the_client_does_not_have(cloud, run_tool):
    cloud.on("POST", LP_ALL, json_body=listed(lp_item(LP2)))
    cloud.on("POST", LP_STATUSES, json_body=listed())
    plan = run_tool(server.delete_liquidity_provider, LP)
    assert "Nothing was sent" in plan["error"]
    assert [c[1] for c in cloud.calls] == [LP_ALL, LP_STATUSES]


def test_dry_run_on_an_older_cloud_still_reads_the_state_and_the_sessions(cloud, run_tool):
    cloud.on("POST", LP_ALL, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {LP_STATUSES}")
    cloud.on("POST", LP_STATUSES, json_body=listed(state(LP, "Stopped", None)))
    cloud.on("POST", MAKER, json_body={"items": [], "metaData": {"total": 0, "hasMore": False},
                                       "refs": {"makers": []}})
    cloud.on("POST", ME_ALL, **STUB_501)
    plan = run_tool(server.delete_liquidity_provider, LP)
    assert plan["lp"] == {"id": LP, "status": "Stopped"}
    assert "name is not shown" in plan["notes"][0]
    assert "no pool was checked" in plan["poolsNotRead"][0]["why"]


@pytest.mark.parametrize("bad", [0, -5])
def test_delete_refuses_what_is_not_an_lp_id(cloud, run_tool, bad):
    assert "Nothing was sent" in run_tool(server.delete_liquidity_provider, bad,
                                          confirm=True)["error"]
    assert cloud.requests == []


# --- delete_liquidity_provider: confirm=True ---------------------------------------------

def test_delete_sends_the_id_in_the_path_and_reads_the_state_after(cloud, run_tool):
    cloud.on("DELETE", f"{CFG}liquidity-provider/{LP}",
             json_body={"liquidityProviderId": LP, "cleanedMatchingEngineIds": [ME]})
    cloud.on("POST", LP_STATUSES, json_body=listed())
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True)
    assert cloud.calls[0][:2] == ("DELETE", f"{CFG}liquidity-provider/{LP}")
    assert cloud.calls[1] == ("POST", LP_STATUSES, {"liquidityProviderIds": [LP]})
    assert result == {"deleted": True, "liquidityProviderId": LP,
                      "cleanedMatchingEngineIds": [ME], "statusAfter": None}


def test_delete_without_an_answer_says_it_may_still_run(cloud, run_tool, monkeypatch):
    async def lost(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_delete", lost)
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True)
    assert result["deleted"] is None and "may still be running" in result["error"]
    assert cloud.requests == []


def test_delete_treats_a_gateway_timeout_as_no_answer(cloud, run_tool):
    cloud.on("DELETE", f"{CFG}liquidity-provider/{LP}", status=504, text="Gateway Timeout")
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True)
    assert result["deleted"] is None and "504" in result["error"]


def test_delete_raises_the_refusal_of_the_cloud(cloud):
    cloud.on("DELETE", f"{CFG}liquidity-provider/{LP}", status=404,
             json_body={"status": 404, "detail": "Liquidity provider is not found"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.delete_liquidity_provider(LP, confirm=True))
    assert "Liquidity provider is not found" in str(raised.value)


def test_a_delete_answered_with_no_body_is_reported_as_done(cloud, run_tool):
    cloud.on("DELETE", f"{CFG}liquidity-provider/{LP}", status=200)
    cloud.on("POST", f"{CFG}liquidity-provider/statuses", json_body={"items": []})
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True)
    assert (result["deleted"], result["statusAfter"]) == (True, None)
    assert result["cleanedMatchingEngineIds"] is None
