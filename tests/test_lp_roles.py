"""as_role on the LP tools that read and change an existing LP connector: the list, the
states, the symbol catalogue and its export, the two symbol imports, the execution
timeouts and the removal.

A permission test needs the refusal of one route. So the role's PAT goes on the request of
the route the tool is named for and on no other: the reads that prepare a write or check it
keep the main PAT. With a role's PAT a refusal is the result and is returned; with the main
one the tools answer as they always did, which the tools' own tests pin.
"""

import asyncio

import pytest

import server
from test_lp_connectors import (
    EUR,
    GBP,
    LP,
    LP_EXPORT,
    LP_IMPORT,
    LP_SYMBOLS,
    MAKERS,
    SESSIONS,
    SYMBOLS_LINK,
    TIMEOUTS,
    TIMEOUTS_ALL,
    edited,
    lp_json,
    lp_reads,
    makers,
    ok_rows,
    put_answer,
    timeout_reads,
    timeouts_all,
)

CFG = "/api/v1/config/"
LP_ALL = CFG + "liquidity-provider/all"
LP_STATUSES = CFG + "liquidity-provider/statuses"
LP_DELETE = f"{CFG}liquidity-provider/{LP}"

MAIN, ROLE = "Bearer test-pat", "Bearer lp-pat"
NO_GRANT = {"status": 403, "title": "Forbidden", "detail": "No access"}
LP_ROW = {"id": str(LP), "name": "LP-A", "location": "Equinix London (LD4)",
          "quoteSessionConnectorType": "FIX 4.4", "tradeSessionConnectorType": "FIX 4.4",
          "lei": None}
RUNNING = {"items": [{"id": str(LP), "status": "Running", "version": "26.11.10"}],
           "metaData": {"total": 1, "hasMore": False}}


@pytest.fixture
def lp_pat(monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "lp", "lp-pat")


def pats(cloud):
    """The PAT of every request, None for the download of a signed link."""
    return [r.headers.get("authorization") for r in cloud.requests]


def refusal_of(result):
    """A returned refusal without the hint a 403 carries: that the PAT works and its role
    lacks the component or the right."""
    assert "the PAT works" in result.get("hint", "the PAT works")
    return {key: value for key, value in result.items() if key != "hint"}


def calls(tmp_path):
    """One call of each tool with `as_role` left to the test."""
    sheet = edited(tmp_path, [EUR])
    return [
        lambda role: server.get_liquidity_providers(as_role=role),
        lambda role: server.get_liquidity_provider_statuses(LP, as_role=role),
        lambda role: server.get_liquidity_provider_symbols(LP, as_role=role),
        lambda role: server.export_lp_symbols(LP, as_role=role),
        lambda role: server.update_lp_symbols(LP, [{"name": "EURUSD.x", "markup": 1}],
                                              as_role=role),
        lambda role: server.import_lp_symbols(LP, sheet, as_role=role),
        lambda role: server.get_lp_execution_timeouts(LP, as_role=role),
        lambda role: server.set_lp_execution_timeouts(
            LP, [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}], as_role=role),
        lambda role: server.delete_liquidity_provider(LP, confirm=True, as_role=role),
    ]


# --- a role the server cannot send -----------------------------------------------------------

@pytest.mark.parametrize("index", range(9))
def test_an_unknown_role_is_refused_before_anything_is_sent(cloud, tmp_path, index):
    with pytest.raises(RuntimeError, match="Unknown as_role 'admin'"):
        asyncio.run(calls(tmp_path)[index]("admin"))
    assert cloud.requests == []


@pytest.mark.parametrize("index", range(9))
def test_a_role_without_a_pat_names_its_variable_and_sends_nothing(cloud, tmp_path, index):
    with pytest.raises(RuntimeError, match="YB_CLOUD_PAT_TOKEN_LP"):
        asyncio.run(calls(tmp_path)[index]("lp"))
    assert cloud.requests == []


# --- the reads -------------------------------------------------------------------------------

@pytest.mark.parametrize("tool, arguments, path", [
    (server.get_liquidity_providers, (), LP_ALL),
    (server.get_liquidity_provider_statuses, (LP,), LP_STATUSES),
    (server.get_liquidity_provider_symbols, (LP,), LP_SYMBOLS),
    (server.export_lp_symbols, (LP,), LP_EXPORT),
])
def test_a_read_sends_the_role_pat_and_returns_its_refusal(cloud, run_tool, lp_pat, tool,
                                                          arguments, path):
    cloud.on("POST", path, status=403, json_body=NO_GRANT)
    result = run_tool(tool, *arguments, as_role="lp")
    assert pats(cloud) == [ROLE]
    assert refusal_of(result) == {"httpStatus": 403, "ok": False, "body": NO_GRANT,
                                  "asRole": "lp"}


def test_the_list_keeps_the_main_pat_for_the_states(cloud, run_tool, lp_pat):
    cloud.on("POST", LP_ALL, json_body={"items": [dict(LP_ROW)],
                                        "metaData": {"total": 1, "hasMore": False}})
    cloud.on("POST", LP_STATUSES, json_body=RUNNING)
    result = run_tool(server.get_liquidity_providers, with_status=True, as_role="lp")
    assert pats(cloud) == [ROLE, MAIN]
    assert result["asRole"] == "lp"
    assert (result["items"][0]["id"], result["items"][0]["status"]) == (LP, "Running")


def test_a_read_a_role_may_make_answers_in_the_tools_shape_and_names_the_role(cloud, run_tool,
                                                                             lp_pat):
    cloud.on("POST", LP_STATUSES, json_body=RUNNING)
    cloud.on("POST", LP_SYMBOLS, json_body=lp_json([EUR, GBP]))
    cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
    states = run_tool(server.get_liquidity_provider_statuses, LP, as_role="lp")
    symbols = run_tool(server.get_liquidity_provider_symbols, LP, symbol_search="gbp",
                       as_role="lp")
    link = run_tool(server.export_lp_symbols, LP, as_role="lp")
    assert pats(cloud) == [ROLE, ROLE, ROLE]
    assert states == {**RUNNING, "asRole": "lp"}
    assert [row["name"] for row in symbols["items"]] == ["GBPUSD.x"]
    assert (symbols["metaData"]["total"], symbols["metaData"]["hasMore"]) == (1, False)
    assert symbols["asRole"] == "lp"
    assert link == {**SYMBOLS_LINK, "asRole": "lp"}


def test_a_bare_500_under_a_role_is_returned_with_the_hint(cloud, run_tool, lp_pat):
    cloud.on("POST", LP_SYMBOLS, status=500, json_body={"status": 500, "traceId": "t"})
    result = run_tool(server.get_liquidity_provider_symbols, 999999, as_role="lp")
    assert (result["httpStatus"], result["asRole"]) == (500, "lp")
    assert "no liquidity provider with this id" in result["hint"]


def test_the_timeouts_read_checks_the_lp_with_the_main_pat(cloud, run_tool, lp_pat):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", TIMEOUTS_ALL, status=403, json_body=NO_GRANT)
    result = run_tool(server.get_lp_execution_timeouts, LP, as_role="lp")
    assert pats(cloud) == [MAIN, ROLE]
    assert refusal_of(result) == {"lpId": LP, "httpStatus": 403, "ok": False,
                                  "body": NO_GRANT, "asRole": "lp"}


def test_the_timeouts_a_role_may_read_come_in_the_tools_shape(cloud, run_tool, lp_pat):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", TIMEOUTS_ALL, json_body=timeouts_all(13000, EURUSD_x=20000))
    result = run_tool(server.get_lp_execution_timeouts, LP, as_role="lp")
    assert result == {"lpId": LP, "tradeSession": "ACME-TRADES", "default": 13000,
                      "overrides": [{"coreSymbol": "EURUSD_x", "executionTimeout": 20000}],
                      "symbolCount": 1, "asRole": "lp"}


# --- the writes: the role's PAT on the write alone -------------------------------------------

def test_set_timeouts_puts_with_the_role_and_returns_the_refusal(cloud, run_tool, lp_pat):
    refusal = {"status": 403, "detail": "User doesn't have required permission "
                                        "'LiquidityProviderExecutionTimeoutSetup'"}
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 13000}))
    cloud.on("PUT", TIMEOUTS, status=403, json_body=refusal)
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}], as_role="lp")
    assert pats(cloud) == [MAIN, MAIN, ROLE, MAIN]
    assert (result["ok"], result["asRole"], result["updated"]) == (False, "lp", [])
    assert (result["put"]["httpStatus"], result["put"]["body"]) == (403, refusal)
    assert result["failed"][0]["holds"] == 13000


def test_set_timeouts_a_role_may_write_answers_as_ever_and_names_the_role(cloud, run_tool,
                                                                         lp_pat):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 9000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(("EURUSD_x", "Success", None)))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}], as_role="lp")
    assert result == {"ok": True,
                      "updated": [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}],
                      "unchanged": [], "failed": [], "put": {"httpStatus": 202, "itemsSent": 1},
                      "asRole": "lp"}


def test_update_lp_symbols_uploads_with_the_role_and_returns_the_refusal(cloud, run_tool,
                                                                        lp_pat):
    refusal = {"status": 403, "detail": "User doesn't have required permission "
                                        "'LiquidityProviderConfigure'"}
    lp_reads(cloud, [EUR, GBP], [EUR, GBP])
    cloud.on("POST", LP_IMPORT, status=403, json_body=refusal)
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}],
                      as_role="lp")
    # the catalogue, the export and its file; the upload; the three reads again
    assert pats(cloud) == [MAIN, MAIN, None, ROLE, MAIN, MAIN, None]
    assert (result["asRole"], result["updated"]) == ("lp", [])
    assert (result["import"]["httpStatus"], result["import"]["body"]) == (403, refusal)
    assert [row["name"] for row in result["failed"]] == ["EURUSD.x"]


def test_import_lp_symbols_uploads_with_the_role_and_returns_the_refusal(cloud, run_tool,
                                                                        lp_pat, tmp_path):
    lp_reads(cloud, [EUR, GBP], [EUR, GBP])
    cloud.on("POST", LP_IMPORT, status=403, json_body=NO_GRANT)
    sheet = edited(tmp_path, [("EURUSD.x", "EURUSD", 0, None, None, None), GBP])
    result = run_tool(server.import_lp_symbols, LP, sheet, as_role="lp")
    assert pats(cloud) == [MAIN, MAIN, None, ROLE, MAIN, MAIN, None]
    assert (result["asRole"], result["updated"]) == ("lp", [])
    assert (result["import"]["httpStatus"], result["import"]["body"]) == (403, NO_GRANT)


def test_a_dry_run_of_a_symbol_write_sends_no_role_pat(cloud, run_tool, lp_pat):
    lp_reads(cloud, [EUR, GBP])
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}],
                      dry_run=True, as_role="lp")
    assert ROLE not in pats(cloud)
    assert (result["dryRun"], result["asRole"]) == (True, "lp")


def test_an_upload_a_role_may_make_is_read_back_with_the_main_pat(cloud, run_tool, lp_pat):
    lp_reads(cloud, [EUR, GBP], [("EURUSD.x", "EUR/USD", 1, None, None, None), GBP])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}],
                      as_role="lp")
    assert pats(cloud) == [MAIN, MAIN, None, ROLE, MAIN, MAIN, None]
    assert (result["ok"], result["asRole"]) == (True, "lp")
    assert "body" not in result["import"]


# --- the removal -----------------------------------------------------------------------------

def test_delete_sends_the_role_pat_on_the_delete_and_returns_the_refusal(cloud, run_tool,
                                                                        lp_pat):
    cloud.on("DELETE", LP_DELETE, status=403, json_body=NO_GRANT)
    cloud.on("POST", LP_STATUSES, json_body=RUNNING)
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True, as_role="lp")
    assert pats(cloud) == [ROLE, MAIN]
    assert refusal_of(result) == {"deleted": False, "liquidityProviderId": LP, "asRole": "lp",
                                  "httpStatus": 403, "ok": False, "body": NO_GRANT,
                                  "statusAfter": "Running"}


def test_a_delete_a_role_may_make_answers_as_ever_and_names_the_role(cloud, run_tool, lp_pat):
    cloud.on("DELETE", LP_DELETE,
             json_body={"liquidityProviderId": LP, "cleanedMatchingEngineIds": []})
    cloud.on("POST", LP_STATUSES, json_body={"items": [], "metaData": {"total": 0}})
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True, as_role="lp")
    assert result == {"deleted": True, "liquidityProviderId": LP,
                      "cleanedMatchingEngineIds": [], "statusAfter": None, "asRole": "lp"}


def test_a_500_on_a_role_delete_does_not_say_the_lp_is_still_there(cloud, run_tool, lp_pat):
    cloud.on("DELETE", LP_DELETE, status=500, json_body={"status": 500, "traceId": "t"})
    cloud.on("POST", LP_STATUSES, json_body=RUNNING)
    result = run_tool(server.delete_liquidity_provider, LP, confirm=True, as_role="lp")
    assert (result["deleted"], result["httpStatus"]) == (None, 500)


def test_the_delete_plan_under_a_role_is_read_with_the_main_pat(cloud, run_tool, lp_pat):
    cloud.on("POST", LP_ALL, json_body={"items": [], "metaData": {"total": 0, "hasMore": False}})
    cloud.on("POST", LP_STATUSES, json_body={"items": [], "metaData": {"total": 0}})
    plan = run_tool(server.delete_liquidity_provider, LP, as_role="lp")
    assert set(pats(cloud)) == {MAIN}
    assert plan["asRole"] == "lp" and "main PAT" in plan["note"]
