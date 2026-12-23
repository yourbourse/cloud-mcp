"""LP, matching-engine, pool, symbol, validation, operation and Liquidity Finder tools.

The request bodies were checked against the Cloud's API, and every guard has a test.
"""

import asyncio
import io

import httpx
import openpyxl
import pytest

import server

CFG = "/api/v1/config/"
LP_STATUSES = CFG + "liquidity-provider/statuses"
LP_SYMBOLS = CFG + "liquidity-provider/symbols"
LP_EXPORT = CFG + "liquidity-provider/session/parameter/export"
ME_STATUSES = CFG + "matching-engine/statuses"
MAKER = CFG + "fix-session/maker"
VALIDATION = CFG + "component-validation/results/latest"
SEARCH = CFG + "symbol/search"
DETAILS = CFG + "symbol/details"
USAGE = CFG + "symbol/usage"
POOL = CFG + "matching-engine/liquidity-pool/symbol/configuration"
QUERY = POOL + "/query"
FINDER = CFG + "liquidity-finder/"

LP, LP2, ME = 50002, 91600, 91502
POOL_REF = {"matchingEngineId": ME, "liquidityPoolId": 1000, "baseStreamId": 1}
NO_ACCESS = {"title": "Access denied", "status": 403, "detail": "No access"}
BARE_500 = {"status": 500, "traceId": "00-abc-def-00"}
SIGNED = "https://storage.example.test/bucket/export.xlsx?X-Goog-Signature=abc"


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


def state(component_id, status="Running", version="26.10.1"):
    return {"id": str(component_id), "status": status, "version": version}


def states(*rows):
    return {"items": list(rows), "metaData": {"total": len(rows), "hasMore": False}}


def maker(maker_id, symbol, name=""):
    return {"makerId": maker_id, "coreSymbol": symbol, "connectorSymbolName": name,
            "connectorSymbolNameSource": 0}


def pool_row(symbol, primary=(LP,), secondary=None):
    return {"coreSymbol": symbol, "coreSymbolDescription": None,
            "primaryMakers": [maker(m, symbol) for m in primary],
            "secondaryMakers": None if secondary is None else [maker(m, symbol) for m in secondary],
            "failoverTimeoutSeconds": 15 if secondary else None,
            "failbackDelaySeconds": 60 if secondary else None,
            "failoverActiveHours": None}


def pool_page(rows, total=None, maker_symbols=None):
    return {"items": rows,
            "metaData": {"total": len(rows) if total is None else total, "hasMore": False},
            "refs": {"makers": [{"makerId": str(LP), "name": "LP-A"}],
                     "makerSymbols": maker_symbols or [],
                     "defaultFailoverTimeoutSeconds": 15, "defaultFailbackDelaySeconds": 60,
                     "maxFailoverLimit": 3}}


def batch(*symbols, failed=()):
    items = [{"resource": s, "status": "Success", "message": None} for s in symbols]
    items += [{"resource": s, "status": "Failed", "message": why} for s, why in failed]
    return {"items": items, "metaData": {"total": len(items), "success": len(symbols),
                                         "failed": len(failed)}}


def capped(rows, total, has_more=False):
    return {"items": rows, "metaData": {"total": total, "hasMore": has_more}}


def xlsx(rows) -> bytes:
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Name", "Type", "Value"])
    for row in rows:
        if row is None:         # a formatted row with no values, as a hand-edited sheet has
            sheet.cell(row=sheet.max_row + 1, column=1).number_format = "0.00"
        else:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@pytest.fixture
def no_answer(monkeypatch):
    """Make one server helper fail the way a timed-out request does; returns the calls."""
    def install(name):
        calls = []

        async def lost(*args, **kwargs):
            calls.append((args, kwargs))
            raise httpx.ReadTimeout("timed out")

        monkeypatch.setattr(server, name, lost)
        return calls
    return install


# --- LP start / stop / restart ----------------------------------------------------------

LP_ACTIONS = [(server.start_liquidity_provider, "start"),
              (server.stop_liquidity_provider, "stop"),
              (server.restart_liquidity_provider, "restart")]


@pytest.mark.parametrize("tool, verb", LP_ACTIONS)
def test_lp_action_refuses_a_role_it_does_not_know_and_sends_nothing(cloud, tool, verb):
    # It used to fall back to the main PAT: as_role="ME" really stopped the LP.
    with pytest.raises(RuntimeError, match="Unknown as_role 'ME'"):
        asyncio.run(tool(LP, as_role="ME"))
    assert cloud.requests == []


@pytest.mark.parametrize("tool, verb", LP_ACTIONS)
def test_lp_action_without_an_answer_is_a_result_that_says_to_read_the_state(
        cloud, run_tool, no_answer, tool, verb):
    no_answer("_post_status")
    result = run_tool(tool, LP)
    assert result["ok"] is False and result["httpStatus"] is None
    assert verb in result["error"] and "get_liquidity_provider_statuses" in result["error"]
    assert (result["lpId"], result["action"], result["asRole"]) == (LP, verb, "full")


def test_lp_action_explains_the_403_that_covers_two_cases(cloud, run_tool):
    cloud.on("POST", CFG + "liquidity-provider/start", status=403, json_body=NO_ACCESS)
    hint = run_tool(server.start_liquidity_provider, LP)["hint"]
    assert "another client" in hint and "does not exist" in hint
    assert "PAT" in hint                                    # the expiry hint is kept


def test_lp_action_leaves_a_permission_403_without_the_ownership_hint(cloud, run_tool):
    cloud.on("POST", CFG + "liquidity-provider/stop", status=403, json_body={
        "detail": "User doesn't have required permission 'LiquidityProviderStop'"})
    assert "another client" not in run_tool(server.stop_liquidity_provider, LP)["hint"]


def test_restart_of_a_stopped_lp_points_at_start(cloud, run_tool):
    cloud.on("POST", CFG + "liquidity-provider/restart", status=404, json_body={"status": 404})
    assert "start_liquidity_provider" in run_tool(server.restart_liquidity_provider, LP)["hint"]


def test_a_404_on_stop_gets_no_restart_hint(cloud, run_tool):
    cloud.on("POST", CFG + "liquidity-provider/stop", status=404, json_body={"status": 404})
    assert "hint" not in run_tool(server.stop_liquidity_provider, LP)


# --- get_liquidity_provider_statuses ----------------------------------------------------

def test_lp_statuses_names_the_ids_the_cloud_dropped(cloud, run_tool):
    cloud.on("POST", LP_STATUSES, json_body=states(state(LP)))
    result = run_tool(server.get_liquidity_provider_statuses, [LP, 999999, LP])
    assert cloud.calls == [("POST", LP_STATUSES, {"liquidityProviderIds": [LP, 999999]})]
    assert result["notReturned"] == [999999]
    assert result["items"] == [state(LP)]


def test_lp_statuses_takes_one_id_and_adds_nothing_when_all_came_back(cloud, run_tool):
    cloud.on("POST", LP_STATUSES, json_body=states(state(LP, "Stopped")))
    result = run_tool(server.get_liquidity_provider_statuses, LP)
    assert cloud.calls[0][2] == {"liquidityProviderIds": [LP]}
    assert "notReturned" not in result


# --- get_liquidity_provider_symbols -----------------------------------------------------

def lp_symbol(name, connector):
    return {"name": name, "connectorSymbolName": connector, "digits": 5, "type": "Forex"}


LP_ROWS = [lp_symbol("AUDCAD.x", "AUD/CAD"), lp_symbol("EURUSD.x", "EUR/USD"),
           lp_symbol("GOLD.x", "XAUUSD"), lp_symbol("EURJPY.x", "EJ")]


def test_lp_symbols_returns_the_rows_with_a_count(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body={"items": LP_ROWS})
    result = run_tool(server.get_liquidity_provider_symbols, LP)
    assert cloud.calls == [("POST", LP_SYMBOLS, {"liquidityProviderId": LP})]
    digest = result["metaData"].pop("digest")
    assert result == {"items": LP_ROWS, "metaData": {"total": 4, "hasMore": False}}
    assert len(digest) == 16


def test_lp_symbols_filters_on_both_names_without_case(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body={"items": LP_ROWS})
    by_core = run_tool(server.get_liquidity_provider_symbols, LP, symbol_search="Eur")
    by_connector = run_tool(server.get_liquidity_provider_symbols, LP, symbol_search="xAu")
    assert [r["name"] for r in by_core["items"]] == ["EURUSD.x", "EURJPY.x"]
    assert [r["name"] for r in by_connector["items"]] == ["GOLD.x"]
    assert (by_core["metaData"]["total"], by_core["metaData"]["hasMore"]) == (2, False)


def test_lp_symbols_pages_the_answer_itself(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body={"items": LP_ROWS})
    result = run_tool(server.get_liquidity_provider_symbols, LP, skip=1, take=2)
    assert [r["name"] for r in result["items"]] == ["EURUSD.x", "GOLD.x"]
    assert (result["metaData"]["total"], result["metaData"]["hasMore"]) == (4, True)


def lp_symbol_full(name, connector, markup=0, engines=()):
    return {**lp_symbol(name, connector), "marginCurrency": "AUD", "profitCurrency": "CAD",
            "contractSize": 100000, "markup": markup, "priceFilter": None,
            "matchingEngines": [{"id": str(e), "name": f"ME {e}"} for e in engines],
            "inUse": bool(engines), "isCoreSymbol": True, "description": None}


def test_lp_symbols_compact_keeps_the_names_the_markup_and_where_the_symbol_is_used(cloud):
    rows = [lp_symbol_full("AUDCAD", "AUDCAD"), lp_symbol_full("AUDCAD.x", "AUDCAD", 3, (ME, 91503))]
    cloud.on("POST", LP_SYMBOLS, json_body={"items": rows})
    text = run_raw(server.get_liquidity_provider_symbols, LP, compact=True)
    assert "\n" not in text
    assert server.json.loads(text)["items"] == [
        {"name": "AUDCAD", "connectorSymbolName": "AUDCAD", "markup": 0, "inUse": False,
         "matchingEngineIds": []},
        {"name": "AUDCAD.x", "connectorSymbolName": "AUDCAD", "markup": 3, "inUse": True,
         "matchingEngineIds": [str(ME), "91503"]}]


def digest_of(cloud, run_tool, rows, **kwargs):
    cloud._answers.pop(("POST", LP_SYMBOLS), None)   # the queue keeps its last answer: start anew
    cloud.on("POST", LP_SYMBOLS, json_body={"items": rows})
    return run_tool(server.get_liquidity_provider_symbols, LP, **kwargs)["metaData"]["digest"]


def test_lp_symbols_digest_is_of_the_whole_list_whatever_the_page_or_the_shape(cloud, run_tool):
    rows = [lp_symbol_full("AUDCAD", "AUDCAD"), lp_symbol_full("EURUSD.x", "EUR/USD", 0, (ME,))]
    whole = digest_of(cloud, run_tool, rows)
    assert digest_of(cloud, run_tool, rows, take=1) == whole
    assert digest_of(cloud, run_tool, rows, compact=True) == whole
    assert digest_of(cloud, run_tool, rows[::-1]) == whole
    assert digest_of(cloud, run_tool, [dict(reversed(list(r.items()))) for r in rows]) == whole


def test_lp_symbols_digest_changes_with_any_field_of_any_row(cloud, run_tool):
    rows = [lp_symbol_full("AUDCAD", "AUDCAD"), lp_symbol_full("EURUSD.x", "EUR/USD", 0, (ME,))]
    whole = digest_of(cloud, run_tool, rows)
    unused = [rows[0], lp_symbol_full("EURUSD.x", "EUR/USD")]
    renamed = [lp_symbol_full("AUDCAD", "AUD/CAD"), rows[1]]
    digests = {whole, digest_of(cloud, run_tool, unused), digest_of(cloud, run_tool, renamed),
               digest_of(cloud, run_tool, rows[:1]), digest_of(cloud, run_tool, rows, symbol_search="eur")}
    assert len(digests) == 5


def test_lp_symbols_explains_the_bare_500_of_an_unknown_id(cloud):
    cloud.on("POST", LP_SYMBOLS, status=500, json_body=BARE_500)
    with pytest.raises(httpx.HTTPStatusError, match="no liquidity provider with this id"):
        run_raw(server.get_liquidity_provider_symbols, 999999)


def test_lp_symbols_leaves_a_403_as_the_cloud_worded_it(cloud):
    cloud.on("POST", LP_SYMBOLS, status=403, json_body=NO_ACCESS)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_liquidity_provider_symbols, 91507)
    assert "No access" in str(raised.value)
    assert "no liquidity provider with this id" not in str(raised.value)


# --- get_matching_engine_statuses -------------------------------------------------------

# Several ids: one request, or one per id on a build without the fix - tests/test_lp_me_lists.py.

def test_me_statuses_takes_a_single_id(cloud, run_tool):
    cloud.on("POST", ME_STATUSES, json_body=states(state(91502)))
    result = run_tool(server.get_matching_engine_statuses, 91502)
    assert cloud.calls == [("POST", ME_STATUSES, {"matchingEngineIds": [91502]})]
    assert "notReturned" not in result


# --- get_component_validation_results, operations ---------------------------------------

def test_validation_sends_the_three_filters_under_the_contract_names(cloud, run_tool):
    cloud.on("POST", VALIDATION, json_body={"items": [], "metaData": {"total": 0}})
    run_tool(server.get_component_validation_results, [91513], "taker_for", ["Error"])
    run_tool(server.get_component_validation_results)
    run_tool(server.get_component_validation_results, [])
    assert [c[2] for c in cloud.calls] == [
        {"componentIds": [91513], "errorCode": "taker_for", "severities": ["Error"]},
        {}, {"componentIds": []}]


def test_validation_refuses_a_severity_the_api_does_not_have(cloud, run_tool):
    result = run_tool(server.get_component_validation_results, severities=["Fatal"])
    assert "Fatal" in result["error"] and cloud.requests == []


def issue(component, code, message, context=None, related=None, severity="Error",
          at="2026-01-01T10:00:00Z"):
    return {"componentId": component, "validatedAt": at, "code": code, "message": message,
            "severity": severity, "configPath": "$.Pools[0]", "relatedComponentId": related,
            "suggestedAction": "Add it", "context": context}


def validation_answer():
    """Two components; the symbol in a context, in a message only, or nowhere."""
    return {"items": [
        issue(101, "FIXSERVER_NOT_TAKER_FOR_SYMBOL",
              "FIX server is not configured as a taker for symbol 'XAUUSD' in matching engine 202",
              context={"EcnSymbolName": "XAUUSD", "MatchingEngineId": 202}, related=202),
        issue(202, "ME_SYMBOL_NO_MAKERS", "Symbol 'EURUSD.a' in pool 'Main' has no makers",
              at="2026-01-01T11:00:00Z"),
        issue(202, "ME_SYMBOL_NO_MAKERS", "Symbol 'GBPUSD' in pool 'Main' has no makers",
              at="2026-01-01T11:00:00Z"),
        issue(202, "ME_ORPHANED_FAILOVER_FEED", "A failover feed references a removed provider",
              related=303, severity="Warning", at="2026-01-01T11:00:00Z")],
        "metaData": {"total": 4, "hasMore": False},
        "refs": {"components": [{"id": 202, "name": "Alice ME", "type": "MatchingEngine"},
                                {"id": 101, "name": "Component 101", "type": "MTBridge"}],
                 "clients": [{"id": 1, "companyName": "Alice"}]}}


def test_validation_answers_compact_rows_and_the_counts_per_component(cloud, run_tool):
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    result = run_tool(server.get_component_validation_results)
    assert result["components"] == [
        {"componentId": 101, "name": "Component 101", "validatedAt": "2026-01-01T10:00:00Z",
         "issues": 1, "byCode": {"FIXSERVER_NOT_TAKER_FOR_SYMBOL": 1}},
        {"componentId": 202, "name": "Alice ME", "validatedAt": "2026-01-01T11:00:00Z",
         "issues": 3, "byCode": {"ME_SYMBOL_NO_MAKERS": 2, "ME_ORPHANED_FAILOVER_FEED": 1}}]
    assert result["metaData"] == {"total": 4, "shown": 4, "hasMore": False}
    assert result["items"][0] == {
        "componentId": 101, "severity": "Error", "code": "FIXSERVER_NOT_TAKER_FOR_SYMBOL",
        "message": "FIX server is not configured as a taker for symbol 'XAUUSD' in matching "
                   "engine 202", "relatedComponentId": 202}
    assert "relatedComponentId" not in result["items"][1]   # null in the Cloud's row
    assert "refs" not in result
    assert not any(k in row for row in result["items"]
                   for k in ("configPath", "suggestedAction", "context", "validatedAt"))


def test_validation_summary_has_the_counts_only(cloud, run_tool):
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    result = run_tool(server.get_component_validation_results, shape="summary")
    assert "items" not in result and [c["issues"] for c in result["components"]] == [1, 3]
    assert result["metaData"] == {"total": 4, "shown": 0, "hasMore": False}


def test_validation_full_keeps_the_clouds_rows_and_refs(cloud, run_tool):
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    result = run_tool(server.get_component_validation_results, shape="full")
    assert result["items"] == validation_answer()["items"]
    assert result["refs"] == validation_answer()["refs"]


@pytest.mark.parametrize("search, codes", [
    ("xauusd", ["FIXSERVER_NOT_TAKER_FOR_SYMBOL"]),   # from the context, any letter case
    ("EURUSD", ["ME_SYMBOL_NO_MAKERS"]),              # from the message, a part of the name
    ("usd", ["FIXSERVER_NOT_TAKER_FOR_SYMBOL", "ME_SYMBOL_NO_MAKERS", "ME_SYMBOL_NO_MAKERS"]),
    ("AUDCAD", []),
])
def test_validation_keeps_the_issues_that_name_the_symbol(cloud, run_tool, search, codes):
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    result = run_tool(server.get_component_validation_results, symbol_search=search)
    assert [i["code"] for i in result["items"]] == codes
    assert result["metaData"]["total"] == len(codes)
    assert sum(c["issues"] for c in result["components"]) == len(codes)
    assert cloud.calls[0][2] == {}   # the Cloud has no symbol filter: nothing is sent for it


def test_validation_pages_over_the_issues(cloud, run_tool):
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    cloud.on("POST", VALIDATION, json_body=validation_answer())
    first = run_tool(server.get_component_validation_results, take=3)
    last = run_tool(server.get_component_validation_results, skip=3, take=3)
    assert first["metaData"] == {"total": 4, "shown": 3, "hasMore": True}
    assert last["metaData"] == {"total": 4, "shown": 1, "hasMore": False}
    assert last["items"][0]["code"] == "ME_ORPHANED_FAILOVER_FEED"
    assert len(first["components"]) == 2   # the counts cover every issue, not the page


@pytest.mark.parametrize("kwargs", [{"shape": "raw"}, {"take": 0}, {"take": 1001},
                                    {"skip": -1}])
def test_validation_refuses_a_shape_or_page_before_sending(cloud, run_tool, kwargs):
    result = run_tool(server.get_component_validation_results, **kwargs)
    assert "Nothing was sent" in result["error"] and cloud.requests == []


@pytest.mark.parametrize("tool, path", [
    (server.get_operation_status, "operation/status"),
    (server.get_operation_details, "operation/details")])
def test_operation_reads_send_the_id(cloud, run_tool, tool, path):
    op = "aaaaaaaa-0000-4000-8000-000000000005"
    cloud.on("POST", CFG + path, json_body={"status": "Completed"})
    assert run_tool(tool, op) == {"status": "Completed"}
    assert cloud.calls == [("POST", CFG + path, {"operationId": op})]


# --- search_symbols, get_symbol_details, get_symbol_usage -------------------------------

def test_search_symbols_sends_skip_and_take_at_the_top_level(cloud, run_tool):
    # It sent {"pagination": {...}}: the query has no such field, so Take was 0 -> 400.
    cloud.on("POST", SEARCH, json_body=capped([{"name": "EURUSD"}], 1))
    run_tool(server.search_symbols, "EUR", skip=3, take=20)
    assert cloud.calls == [("POST", SEARCH, {"skip": 3, "take": 20, "searchTerm": "EUR"})]


def test_search_symbols_can_match_the_name_only_or_list_everything(cloud, run_tool):
    cloud.on("POST", SEARCH, json_body=capped([], 0))
    run_tool(server.search_symbols, "EUR", name_only=True)
    run_tool(server.search_symbols)
    run_tool(server.search_symbols, take=5000)
    assert [c[2] for c in cloud.calls] == [{"skip": 0, "take": 50, "nameFilter": "EUR"},
                                           {"skip": 0, "take": 50},
                                           {"skip": 0, "take": 1000}]


def test_search_symbols_below_the_cap_computes_has_more_from_the_total(cloud, run_tool):
    cloud.on("POST", SEARCH, json_body=capped([{"name": f"S{i}"} for i in range(5)], 49))
    cloud.on("POST", SEARCH, json_body=capped([{"name": f"S{i}"} for i in range(4)], 49))
    first = run_tool(server.search_symbols, take=5)
    last = run_tool(server.search_symbols, skip=45, take=5)
    assert first["metaData"] == {"total": 49, "hasMore": True}       # the Cloud said false
    assert last["metaData"] == {"total": 49, "hasMore": False}


def test_search_symbols_at_the_cap_says_the_total_is_a_floor(cloud, run_tool):
    # 198 symbols, take 5: total 50 on every page, hasMore true even on the empty one.
    cloud.on("POST", SEARCH, json_body=capped([{"name": f"S{i}"} for i in range(5)], 50, True))
    cloud.on("POST", SEARCH, json_body=capped([{"name": "S50"}], 50, True))
    full = run_tool(server.search_symbols, skip=45, take=5)
    short = run_tool(server.search_symbols, skip=50, take=5)
    assert full["metaData"] == {"total": 50, "hasMore": True, "totalCapped": True}
    assert short["metaData"] == {"total": 50, "hasMore": False, "totalCapped": True}


def test_search_symbols_refuses_a_skip_the_take_cannot_reach(cloud, run_tool):
    cloud.on("POST", SEARCH, json_body=capped([], 50, True))
    assert "error" not in run_tool(server.search_symbols, skip=51, take=5)   # the last reachable
    refused = run_tool(server.search_symbols, skip=52, take=5)               # the Cloud: bare 500
    assert "take=5" in refused["error"] and "1000" in refused["fix"]
    assert len(cloud.calls) == 1


def test_symbol_details_sends_the_name(cloud, run_tool):
    # It sent {"symbol": ...}: the query's field is `name`, so every call was a 400.
    cloud.on("POST", DETAILS, json_body={"symbolId": 1, "name": "EURUSD.x1"})
    assert run_tool(server.get_symbol_details, "EURUSD.x1")["symbolId"] == 1
    assert cloud.calls == [("POST", DETAILS, {"name": "EURUSD.x1"})]


def test_symbol_usage_sends_a_list_for_one_symbol_or_many(cloud, run_tool):
    # It sent {"symbol": ...}: the query takes `symbols`, a list, so every call was a 400.
    cloud.on("POST", USAGE, json_body={"items": []})
    run_tool(server.get_symbol_usage, "EURUSD.x1")
    run_tool(server.get_symbol_usage, ["EURUSD.x1", "XAUUSD.x1"])
    assert [c[2] for c in cloud.calls] == [{"symbols": ["EURUSD.x1"]},
                                           {"symbols": ["EURUSD.x1", "XAUUSD.x1"]}]


# --- export_lp_session_parameters -------------------------------------------------------

EXPORT = {"originalFileName": "LP_QUOTES.xlsx", "contentType": "XLSX", "signedUrl": SIGNED}
SIGNED_PATH = "/bucket/export.xlsx"


def test_lp_export_without_save_to_returns_the_link_and_downloads_nothing(cloud, run_tool):
    cloud.on("POST", LP_EXPORT, json_body=EXPORT)
    result = run_tool(server.export_lp_session_parameters, LP, "YOURBOURSE-QUOTES")
    assert cloud.calls == [("POST", LP_EXPORT, {"liquidityProviderId": LP,
                                                "sessionName": "YOURBOURSE-QUOTES"})]
    assert result == {"httpStatus": 200, "ok": True, "body": EXPORT}


def test_lp_export_saves_the_file_and_counts_its_parameters(cloud, run_tool, tmp_path):
    content = xlsx([["SenderCompID", "String", "acme_q"], None,
                    ["UserPassword", "Password", None]])
    cloud.on("POST", LP_EXPORT, json_body=EXPORT)
    cloud.on("GET", SIGNED_PATH, content=content)
    target = tmp_path / "quotes.xlsx"
    result = run_tool(server.export_lp_session_parameters, LP, "YOURBOURSE-QUOTES", str(target))
    assert target.read_bytes() == content
    assert result["body"]["savedBytes"] == len(content)
    assert result["body"]["parameterCount"] == 2
    assert "warning" not in result["body"]


def test_lp_export_warns_when_the_sheet_is_empty(cloud, run_tool, tmp_path):
    # A session name the LP does not have: 200 and a sheet with the header only.
    cloud.on("POST", LP_EXPORT, json_body=EXPORT)
    cloud.on("GET", SIGNED_PATH, content=xlsx([]))
    body = run_tool(server.export_lp_session_parameters, LP, "NO-SUCH",
                    str(tmp_path / "x.xlsx"))["body"]
    assert body["parameterCount"] == 0
    assert "'NO-SUCH'" in body["warning"] and "get_fix_sessions_by_maker" in body["warning"]


def test_lp_export_explains_the_bare_500_of_an_unknown_id(cloud, run_tool):
    cloud.on("POST", LP_EXPORT, status=500, json_body=BARE_500)
    result = run_tool(server.export_lp_session_parameters, 999999, "YOURBOURSE-QUOTES")
    assert result["ok"] is False and "no liquidity provider with this id" in result["hint"]


def test_lp_export_adds_no_hint_to_a_403(cloud, run_tool):
    cloud.on("POST", LP_EXPORT, status=403, json_body=NO_ACCESS)
    hint = run_tool(server.export_lp_session_parameters, 91507, "YOURBOURSE-QUOTES")["hint"]
    assert "no liquidity provider" not in hint


# --- get_fix_sessions_by_maker ----------------------------------------------------------

def test_maker_sessions_send_the_filters_and_compute_has_more(cloud, run_tool):
    cloud.on("POST", MAKER, json_body=capped([{"makerId": LP}], 2))
    result = run_tool(server.get_fix_sessions_by_maker, [LP], ["QuoteSession"], True, 0, 1)
    assert cloud.calls == [("POST", MAKER, {"skip": 0, "take": 1, "includeDeleted": True,
                                            "makers": [LP],
                                            "fixSessionTypes": ["QuoteSession"]})]
    assert result["metaData"] == {"total": 2, "hasMore": True}       # the Cloud said false


def test_maker_sessions_keep_take_inside_the_range_and_pass_an_empty_filter(cloud, run_tool):
    cloud.on("POST", MAKER, json_body=capped([], 0))
    run_tool(server.get_fix_sessions_by_maker, take=0)
    run_tool(server.get_fix_sessions_by_maker, take=5000)
    run_tool(server.get_fix_sessions_by_maker, maker_ids=[])
    assert [c[2]["take"] for c in cloud.calls] == [1, 1000, 100]
    assert "makers" not in cloud.calls[0][2] and cloud.calls[2][2]["makers"] == []


# --- get_liquidity_pool_symbol_configuration --------------------------------------------

def test_pool_read_asks_for_the_pool_symbols_only_by_default(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")], total=112))
    result = run_tool(server.get_liquidity_pool_symbol_configuration, ME, 1000,
                      core_symbol_search="EUR", skip=10, take=1)
    assert cloud.calls == [("POST", QUERY, {
        "liquidityPool": POOL_REF, "pagination": {"skip": 10, "take": 1},
        "onlyConfigured": True, "coreSymbolSearchTerm": "EUR"})]
    assert result["metaData"] == {"total": 112, "hasMore": True}     # the Cloud said false


def test_pool_read_can_list_every_symbol_of_the_client(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([]))
    run_tool(server.get_liquidity_pool_symbol_configuration, ME, 1000, 2,
             only_configured=False, take=5000)
    body = cloud.calls[0][2]
    assert body["onlyConfigured"] is False and "coreSymbolSearchTerm" not in body
    assert body["liquidityPool"]["baseStreamId"] == 2 and body["pagination"]["take"] == 1000


def test_pool_read_fills_the_lp_side_names_from_refs(cloud, run_tool):
    names = [dict(maker(LP, "EURUSD", "EUR/USD"), connectorSymbolNameSource="FromMakerConfiguration"),
             dict(maker(LP2, "EURUSD", "EURUSD.x"), connectorSymbolNameSource="Cached"),
             dict(maker(LP, "GOLD", "XAUUSD"), connectorSymbolNameSource="AutoGenerated")]
    cloud.on("POST", QUERY, json_body=pool_page(
        [pool_row("EURUSD", primary=(LP,), secondary=(LP2,)), pool_row("GOLD")],
        maker_symbols=names))
    result = run_tool(server.get_liquidity_pool_symbol_configuration, ME, 1000)
    eurusd, gold = result["items"]
    assert eurusd["primaryMakers"] == [dict(maker(LP, "EURUSD", "EUR/USD"),
                                            connectorSymbolNameSource="FromMakerConfiguration")]
    assert eurusd["secondaryMakers"][0]["connectorSymbolName"] == "EURUSD.x"
    assert gold["primaryMakers"][0]["connectorSymbolName"] == "XAUUSD"
    assert "makerSymbols" not in result["refs"] and result["refs"]["maxFailoverLimit"] == 3


def test_pool_read_verbose_keeps_the_name_table(cloud, run_tool):
    names = [maker(LP, "EURUSD", "EUR/USD")]
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")], maker_symbols=names))
    result = run_tool(server.get_liquidity_pool_symbol_configuration, ME, 1000, verbose=True)
    assert result["refs"]["makerSymbols"] == names


# --- apply_liquidity_pool_symbol_configuration ------------------------------------------

READ_ALL = {"liquidityPool": POOL_REF, "onlyConfigured": True,
            "pagination": {"skip": 0, "take": 1000}}


def test_pool_apply_reads_the_pool_then_sends_rebuilt_maker_entries(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")]))
    cloud.on("POST", POOL, json_body=batch("EURUSD", "GOLD"))
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000, [
        {"coreSymbol": "EURUSD", "primaryMakers": [
            {"makerId": str(LP), "coreSymbol": "WRONG", "connectorSymbolNameSource": 0},
            {"makerId": LP2, "connectorSymbolName": "EUR/USD"}]},
        {"coreSymbol": "GOLD", "primaryMakers": [{"makerId": LP}], "secondaryMakers": None},
    ])
    assert cloud.calls == [
        ("POST", QUERY, READ_ALL),
        ("POST", POOL, {"liquidityPool": POOL_REF, "items": [
            {"coreSymbol": "EURUSD", "primaryMakers": [
                {"makerId": LP, "coreSymbol": "EURUSD", "connectorSymbolName": ""},
                {"makerId": LP2, "coreSymbol": "EURUSD", "connectorSymbolName": "EUR/USD"}]},
            {"coreSymbol": "GOLD", "secondaryMakers": None, "primaryMakers": [
                {"makerId": LP, "coreSymbol": "GOLD", "connectorSymbolName": ""}]}]}),
    ]
    assert result["metaData"] == {"total": 2, "success": 2, "failed": 0}


def test_pool_apply_refuses_a_write_that_drops_a_maker(cloud, run_tool):
    # An item replaces the row: "add LP2 to EURUSD" sent as [LP2] would remove LP.
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD"), pool_row("GOLD")]))
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000, [
        {"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP2}]},
        {"coreSymbol": "GOLD", "primaryMakers": [{"makerId": LP}, {"makerId": LP2}]}])
    assert result["wouldRemove"] == [{"coreSymbol": "EURUSD", "makersRemoved": [LP]}]
    assert "allow_removals=True" in result["fix"]
    assert [c[1] for c in cloud.calls] == [QUERY]


def test_pool_apply_refuses_a_write_that_drops_a_failover(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD", secondary=(LP2,))]))
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000, [
        {"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP}, {"makerId": LP2}]}])
    assert result["wouldRemove"] == [{"coreSymbol": "EURUSD", "makersRemoved": [],
                                      "failoverRemoved": True}]
    assert [c[1] for c in cloud.calls] == [QUERY]


def test_pool_apply_lets_a_maker_move_between_primary_and_failover(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD", primary=(LP, LP2))]))
    cloud.on("POST", POOL, json_body=batch("EURUSD"))
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000, [
        {"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP}],
         "secondaryMakers": [{"makerId": LP2}], "failoverTimeoutSeconds": 20}])
    assert "error" not in result and [c[1] for c in cloud.calls] == [QUERY, POOL]


def test_pool_apply_with_allow_removals_writes_without_the_read(cloud, run_tool):
    cloud.on("POST", POOL, json_body=batch("EURUSD"))
    run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000,
             [{"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP2}]}],
             allow_removals=True)
    assert [c[1] for c in cloud.calls] == [POOL]


def test_pool_apply_reads_a_large_pool_page_by_page(cloud, run_tool):
    first = [pool_row(f"S{i}") for i in range(1000)]
    cloud.on("POST", QUERY, json_body=pool_page(first, total=1001))
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("LAST")], total=1001))
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000,
                      [{"coreSymbol": "LAST", "primaryMakers": [{"makerId": LP2}]}])
    assert [c[2]["pagination"]["skip"] for c in cloud.calls] == [0, 1000]
    assert result["wouldRemove"] == [{"coreSymbol": "LAST", "makersRemoved": [LP]}]


@pytest.mark.parametrize("configurations, why", [
    ([], "configurations is empty"),
    ([{"coreSymbol": "EURUSD", "primaryMakers": []}], "primaryMakers is empty"),
    ([{"coreSymbol": "EURUSD"}], "primaryMakers is empty"),
    ([{"primaryMakers": [{"makerId": LP}]}], "coreSymbol is missing"),
    ([{"coreSymbol": "A", "primaryMakers": [{"makerId": LP}]},
      {"coreSymbol": "A", "primaryMakers": [{"makerId": LP}]}], "listed twice"),
    ([{"coreSymbol": "A", "primaryMakers": [{"makerId": 0}]}], "must be a list of"),
    ([{"coreSymbol": "A", "primaryMakers": [LP]}], "must be a list of"),
    ([{"coreSymbol": "A", "primaryMakers": [{"makerId": LP}],
       "secondaryMakers": [{"makerId": n} for n in (1, 2, 3, 4)]}], "more than 3"),
    ([{"coreSymbol": f"S{i}", "primaryMakers": [{"makerId": LP}]} for i in range(101)],
     "the limit is 100"),
])
def test_pool_apply_checks_the_items_before_any_request(cloud, run_tool, configurations, why):
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000, configurations)
    assert why in result["error"] and "othing" in result["error"]
    assert cloud.requests == []


def test_pool_apply_without_an_answer_says_not_to_repeat(cloud, run_tool, no_answer):
    calls = no_answer("_post")
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000,
                      [{"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP}]}],
                      allow_removals=True)
    assert result["ok"] is False and result["httpStatus"] is None
    assert "do NOT repeat" in result["error"]
    assert calls[0][1] == {"timeout": 300.0}                # a batch takes minutes


def test_pool_apply_treats_a_gateway_timeout_as_no_answer(cloud, run_tool):
    cloud.on("POST", POOL, status=504, text="Gateway Time-out")
    result = run_tool(server.apply_liquidity_pool_symbol_configuration, ME, 1000,
                      [{"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP}]}],
                      allow_removals=True)
    assert result["httpStatus"] == 504 and "do NOT repeat" in result["error"]


def test_pool_apply_raises_the_refusal_of_the_cloud(cloud):
    cloud.on("POST", POOL, status=404, json_body={"detail": "Virtual liquidity pool not found"})
    with pytest.raises(httpx.HTTPStatusError, match="Virtual liquidity pool not found"):
        run_raw(server.apply_liquidity_pool_symbol_configuration, ME, 1001,
                [{"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": LP}]}],
                allow_removals=True)


# --- remove_liquidity_pool_symbol_configuration -----------------------------------------

def usage(*rows):
    return {"items": [{"type": kind, "componentName": name, "symbolName": symbol}
                      for kind, name, symbol in rows]}


def test_pool_remove_sends_only_the_symbols_that_are_in_the_pool(cloud, run_tool):
    # The Cloud answers Success for a name that is not in the pool: a typo read as done.
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD"), pool_row("GOLD")]))
    cloud.on("POST", USAGE, json_body=usage(("MatchingEngine", "1000 (ME Main)", "GOLD")))
    cloud.on("DELETE", POOL, json_body=batch("GOLD"))
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000,
                      ["GOLD", "GOLD", "gold", "NOSUCH"])
    assert cloud.calls == [("POST", QUERY, READ_ALL),
                           ("POST", USAGE, {"symbols": ["GOLD"]}),
                           ("DELETE", POOL, {"liquidityPool": POOL_REF, "items": ["GOLD"]})]
    assert result["notInPool"] == ["gold", "NOSUCH"]
    assert result["metaData"] == {"total": 1, "success": 1, "failed": 0}


def test_pool_remove_sends_nothing_when_no_symbol_is_in_the_pool(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")]))
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000, ["EURUSDX"])
    assert [c[1] for c in cloud.calls] == [QUERY]
    assert result["notInPool"] == ["EURUSDX"] and result["items"] == []
    assert "nothing was sent" in result["note"]


def test_pool_remove_refuses_when_a_bridge_uses_a_symbol(cloud, run_tool):
    # Removing the last LP strips the pool and every per-symbol setting from the bridge.
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD"), pool_row("GOLD")]))
    cloud.on("POST", USAGE, json_body=usage(
        ("MTBridge", "MT5_Gateway", "EURUSD"), ("MTBridge", "MT4_Bridge", "EURUSD"),
        ("MatchingEngine", "1000 (ME Main)", "EURUSD"), ("MatchingEngine", "1000 (ME Main)", "GOLD")))
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000,
                      ["EURUSD", "GOLD"])
    assert result["usedBy"] == {"EURUSD": ["MT5_Gateway", "MT4_Bridge"]}
    assert "allow_cascade=True" in result["fix"]
    assert [c[0] for c in cloud.calls] == ["POST", "POST"]            # no DELETE


def test_pool_remove_with_allow_cascade_skips_the_usage_check(cloud, run_tool):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")]))
    cloud.on("DELETE", POOL, json_body=batch("EURUSD"))
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000, ["EURUSD"],
                      allow_cascade=True)
    assert [(c[0], c[1]) for c in cloud.calls] == [("POST", QUERY), ("DELETE", POOL)]
    assert "notInPool" not in result


@pytest.mark.parametrize("symbols, why", [
    ([], "core_symbols is empty"),
    ([f"S{i}" for i in range(21)], "the limit is 20"),
])
def test_pool_remove_checks_the_list_before_any_request(cloud, run_tool, symbols, why):
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000, symbols)
    assert why in result["error"] and cloud.requests == []


def test_pool_remove_without_an_answer_says_not_to_repeat(cloud, run_tool, no_answer):
    cloud.on("POST", QUERY, json_body=pool_page([pool_row("EURUSD")]))
    calls = no_answer("_delete")
    result = run_tool(server.remove_liquidity_pool_symbol_configuration, ME, 1000, ["EURUSD"],
                      allow_cascade=True)
    assert result["httpStatus"] is None and "do NOT repeat" in result["error"]
    assert calls[0][1] == {"timeout": 300.0}


def test_pool_remove_passes_a_404_of_the_read_and_deletes_nothing(cloud):
    cloud.on("POST", QUERY, status=404, json_body={"detail": "Matching engine not found"})
    with pytest.raises(httpx.HTTPStatusError, match="Matching engine not found"):
        run_raw(server.remove_liquidity_pool_symbol_configuration, 999999, 1000, ["EURUSD"])
    assert [c[0] for c in cloud.calls] == ["POST"]


# --- Liquidity Finder -------------------------------------------------------------------

def finder_lp(maker_id, name):
    return {"makerId": maker_id, "name": name, "isPremium": True}


def test_finder_list_sends_no_search_field_the_query_does_not_have(cloud, run_tool):
    cloud.on("POST", FINDER + "search", json_body=capped([finder_lp(1, "Alpha")], 1))
    result = run_tool(server.find_liquidity_providers, skip=2, take=5, maker_ids=[1, 2])
    assert cloud.calls == [("POST", FINDER + "search", {"makers": [1, 2], "skip": 2, "take": 5})]
    assert result["metaData"] == {"total": 1, "hasMore": False}


def test_finder_list_filters_by_name_itself_over_every_page(cloud, run_tool):
    # `searchTerm` is not in the query: the Cloud ignored it and returned every LP.
    page_one = [finder_lp(i, f"LP {i}") for i in range(999)] + [finder_lp(999, "Alpha Prime")]
    cloud.on("POST", FINDER + "search", json_body=capped(page_one, 1002))
    cloud.on("POST", FINDER + "search", json_body=capped(
        [finder_lp(1000, "ALPHA Two"), finder_lp(1001, "Beta")], 1002))
    result = run_tool(server.find_liquidity_providers, "Alpha", skip=1, take=1)
    assert [c[2] for c in cloud.calls] == [{"skip": 0, "take": 1000}, {"skip": 1000, "take": 1000}]
    assert [r["name"] for r in result["items"]] == ["ALPHA Two"]
    assert result["metaData"] == {"total": 2, "hasMore": False}


def test_finder_symbols_sends_the_exact_names_under_the_contract_field(cloud, run_tool):
    # `coreSymbolSearchTerm` is not in the query: every symbol of every LP came back.
    cloud.on("POST", FINDER + "symbols", json_body=capped([{"symbol": "EUR/USD"}], 1))
    run_tool(server.find_lp_by_symbol, "EURUSD", take=10)
    run_tool(server.find_lp_by_symbol, ["EURUSD", "EUR/USD"], skip=5, maker_ids=[7])
    assert [c[2] for c in cloud.calls] == [
        {"makerSymbols": ["EURUSD"], "skip": 0, "take": 10},
        {"makerSymbols": ["EURUSD", "EUR/USD"], "skip": 5, "take": 50, "makers": [7]}]


def test_finder_symbols_reads_the_capped_total_and_refuses_an_unreachable_skip(cloud, run_tool):
    cloud.on("POST", FINDER + "symbols", json_body=capped([{"symbol": "X"}] * 5, 50, True))
    assert run_tool(server.find_lp_by_symbol, "X", take=5)["metaData"]["totalCapped"] is True
    assert "error" in run_tool(server.find_lp_by_symbol, "X", skip=500, take=5)
    assert "error" in run_tool(server.find_liquidity_providers, skip=500, take=5)
    assert len(cloud.calls) == 1
