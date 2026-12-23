"""Report tools: what each one sends to the Cloud and how it reads the answer.

The filter names were checked against the Cloud's API: it ignores a field it does not know, so a
wrong name is a filter that silently does nothing.
"""

import asyncio

import pytest

import server

R = "/api/v1/report/"
COMPONENTS = R + "config/component"
CORE_SYMBOLS = R + "config/core-symbols"
TRADE_EXECUTION = R + "trade-execution"
TRADE_BLOTTER = R + "trade-blotter"
DRILL_DOWN = R + "trade-blotter/execution"
ORDER_BLOTTER = R + "order-blotter"
MARKOUTS = R + "markouts"
MARKOUTS_AGG = R + "markouts/aggregated"
FIX = R + "fix-message"
OPEN_POSITIONS = R + "open-position"
MAKER_POSITIONS = R + "maker/open-position"
TICKS_RAW = R + "ticks/maker/raw"
TICKS_AGG = R + "ticks/maker/aggregated"

FROM, TO = "2026-10-09T12:00:00.000Z", "2026-10-09T12:05:00.000Z"
WINDOW = {"from": {"type": "Absolute", "value": FROM}, "to": {"type": "Absolute", "value": TO}}
MT5, MT4, LP, FIX_SERVER = 1000000000000001, 91513, 50002, 1700000004
SOH = "\x01"


def rows(n, **extra):
    return [{"n": i, **extra} for i in range(n)]


def page(items, **meta):
    return {"items": items, "metaData": meta, "refs": {}}


def sent(cloud, index=-1):
    """The JSON body of a request the tool made (the last one by default)."""
    return cloud.calls[index][2]


# --- _report_page ------------------------------------------------------------

def test_report_page_recomputes_has_more_below_the_total():
    result = page(rows(1), total=4, hasMore=False)
    assert server._report_page(result, 0, 100)["metaData"] == {"total": 4, "hasMore": True}


def test_report_page_keeps_has_more_false_on_the_last_page():
    result = page(rows(1), total=4, hasMore=False)
    assert server._report_page(result, 3, 100)["metaData"] == {"total": 4, "hasMore": False}


def test_report_page_marks_a_total_the_cloud_stopped_counting_at():
    result = page(rows(10), total=100, hasMore=True)
    meta = server._report_page(result, 0, 10_000)["metaData"]
    assert meta == {"total": 100, "hasMore": True, "totalCapped": True}
    assert "hint" not in result


def test_report_page_flags_the_cap_when_the_last_reachable_row_is_read():
    result = page(rows(100), hasMore=True)
    server._report_page(result, 900, 1000)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "first 1000 rows" in result["hint"]


def test_report_page_flags_the_cap_on_an_empty_page_past_it():
    result = page([], hasMore=True)
    assert server._report_page(result, 1000, 1000)["metaData"]["capReached"] is True


def test_report_page_does_not_flag_the_cap_when_nothing_is_left():
    result = page(rows(100), hasMore=False)
    assert server._report_page(result, 900, 1000) == page(rows(100), hasMore=False)


def test_report_page_leaves_an_answer_without_a_list_alone():
    assert server._report_page({"detail": "x"}, 0, 1000) == {"detail": "x"}


def test_report_page_flags_the_last_page_a_skip_reaches_below_the_cap():
    # Every report takes skip 0-9999 (its pagination schema; a larger one is a 400), so a
    # report whose own bound lies further (markouts aggregated, 50 000) stops paging there.
    result = page(rows(100), hasMore=True)
    server._report_page(result, 9900, 50_000)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "no skip above 9999" in result["hint"]


def test_report_page_pages_on_while_the_next_skip_is_one_the_api_takes():
    result = page(rows(100), hasMore=True)
    server._report_page(result, 9899, 50_000)
    assert result == page(rows(100), hasMore=True)


# --- report config -----------------------------------------------------------

def test_report_components_posts_an_empty_body(cloud, run_tool):
    cloud.on("POST", COMPONENTS, json_body={"items": [{"componentId": "50002"}]})
    assert run_tool(server.get_report_components) == {"items": [{"componentId": "50002"}]}
    assert cloud.calls == [("POST", COMPONENTS, {})]


def test_report_components_sends_types_and_deleted(cloud, run_tool):
    cloud.on("POST", COMPONENTS, json_body={"items": []})
    run_tool(server.get_report_components, ["LiquidityProvider", "MT5"], True)
    assert sent(cloud) == {"types": ["LiquidityProvider", "MT5"], "includeDeleted": True}


def symbols_answer(*names):
    return {"refs": {"profiles": []}, "metaData": {"total": len(names), "hasMore": False},
            "items": [{"name": n, "type": "Forex", "decimalPlaces": 5} for n in names]}


def test_core_symbols_pages_the_whole_list_here(cloud, run_tool):
    cloud.on("POST", CORE_SYMBOLS, json_body=symbols_answer("AUDCAD", "EURUSD", "XAUUSD"))
    result = run_tool(server.get_report_core_symbols, take=2)
    assert cloud.calls == [("POST", CORE_SYMBOLS, {})]
    assert [r["name"] for r in result["items"]] == ["AUDCAD", "EURUSD"]
    assert result["metaData"] == {"total": 3, "hasMore": True}
    assert result["refs"] == {"profiles": []}


def test_core_symbols_last_page_has_no_more(cloud, run_tool):
    cloud.on("POST", CORE_SYMBOLS, json_body=symbols_answer("AUDCAD", "EURUSD", "XAUUSD"))
    result = run_tool(server.get_report_core_symbols, skip=2, take=2)
    assert [r["name"] for r in result["items"]] == ["XAUUSD"]
    assert result["metaData"] == {"total": 3, "hasMore": False}


def test_core_symbols_search_ignores_case_and_counts_the_matches(cloud, run_tool):
    cloud.on("POST", CORE_SYMBOLS, json_body=symbols_answer("AUDCAD", "XAUUSD", "XAUEUR.r"))
    result = run_tool(server.get_report_core_symbols, "Xau")
    assert [r["name"] for r in result["items"]] == ["XAUUSD", "XAUEUR.r"]
    assert result["metaData"] == {"total": 2, "hasMore": False}


def test_core_symbols_passes_an_unexpected_answer_through(cloud, run_tool):
    cloud.on("POST", CORE_SYMBOLS, json_body={"detail": "odd"})
    assert run_tool(server.get_report_core_symbols) == {"detail": "odd"}


# --- trade execution ---------------------------------------------------------

def test_trade_execution_sends_only_the_window_by_default(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([], hasMore=False))
    run_tool(server.get_trade_execution_report, FROM, TO)
    assert cloud.calls == [("POST", TRADE_EXECUTION,
                            {"filter": WINDOW, "pagination": {"skip": 0, "take": 100}})]


def test_trade_execution_uses_the_contract_field_names(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([], hasMore=False))
    run_tool(server.get_trade_execution_report, FROM, TO, server_ids=[MT5],
             liquidity_provider_ids=[LP], symbols=["EURUSD"], logins=["1001", "!1004"],
             groups=["real\\A"], hedging_types=["ABook", "Mixed"],
             execution_results=["Filled"], trace_ids=["58515_1"], skip=20, take=5)
    assert sent(cloud) == {
        "filter": {**WINDOW, "servers": [MT5], "makers": [LP], "symbols": ["EURUSD"],
                   "logins": ["1001", "!1004"], "groups": ["real\\A"],
                   "hedgingTypes": ["ABook", "Mixed"], "executionResults": ["Filled"],
                   "traceIds": ["58515_1"]},
        "pagination": {"skip": 20, "take": 5}}


def test_trade_execution_leaves_empty_lists_out(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([], hasMore=False))
    run_tool(server.get_trade_execution_report, FROM, TO, server_ids=[], symbols=[],
             hedging_types=[])
    assert sent(cloud)["filter"] == WINDOW


def test_trade_execution_newest_first_and_take_cap(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([], hasMore=False))
    run_tool(server.get_trade_execution_report, FROM, TO, newest_first=True, take=5000)
    assert sent(cloud) == {"filter": {**WINDOW, "sorting": "Desc"},
                           "pagination": {"skip": 0, "take": 1000}}


TE_ROW = {"createdTimestamp": "2026-10-09T12:00:01+00:00", "takerComponentId": str(MT5),
          "coreSymbol": "EURUSD", "hedgingType": "ABook", "executionResult": "Filled",
          "otherComponentId": str(LP), "traceId": "58515_1", "marginCurrencyToJPYRate": 1.5,
          "takerRandomMarkup": 0}


def test_trade_execution_keeps_the_default_columns(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([dict(TE_ROW)], hasMore=False))
    result = run_tool(server.get_trade_execution_report, FROM, TO)
    assert result["items"] == [{k: v for k, v in TE_ROW.items()
                                if k not in ("marginCurrencyToJPYRate", "takerRandomMarkup")}]
    assert result["refs"] == {}


def test_trade_execution_full_and_columns(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([dict(TE_ROW)], hasMore=False))
    assert run_tool(server.get_trade_execution_report, FROM, TO, full=True)["items"] == [TE_ROW]
    result = run_tool(server.get_trade_execution_report, FROM, TO,
                      columns=["coreSymbol", "takerRandomMarkup"])
    assert result["items"] == [{"coreSymbol": "EURUSD", "takerRandomMarkup": 0}]


# A name that matches no field - `time` for `createdTimestamp` - is refused by each report tool
# with `columns`, which then lists the row's fields.

def test_trade_execution_refuses_a_column_no_row_has(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page([dict(TE_ROW)], hasMore=False))
    result = run_tool(server.get_trade_execution_report, FROM, TO,
                      columns=["coreSymbol", "noSuchField"])
    assert result["unknownColumns"] == ["noSuchField"] and "items" not in result
    assert result["availableColumns"] == sorted(TE_ROW)
    assert "noSuchField" in result["error"]


def test_trade_execution_says_when_the_cap_is_reached(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page(rows(1000), hasMore=True))
    result = run_tool(server.get_trade_execution_report, FROM, TO, skip=9000, take=1000, full=True)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "first 10000 rows" in result["hint"]


def test_trade_execution_below_the_cap_has_no_hint(cloud, run_tool):
    cloud.on("POST", TRADE_EXECUTION, json_body=page(rows(1000), hasMore=True))
    result = run_tool(server.get_trade_execution_report, FROM, TO, take=1000, full=True)
    assert result["metaData"] == {"hasMore": True} and "hint" not in result


# --- trade blotter -----------------------------------------------------------

TB_ROW = {"tradeId": "800001", "dealId": 40000001, "executionId": "7000000000000000001",
          "senderId": str(MT5), "symbol": "EURUSD", "executionResult": "Filled",
          "liquidityProviderOrderId": "7000000000000000003", "makerSpread": 0.1}


# What the portal's Trade blotter page sends (captured in the browser on 2026-10-10): the five
# results of its "Result" filter, no `servers`.
PAGE_RESULTS = ["Filled", "PartiallyFilled", "Rejected", "Cancelled", "Expired"]


def test_trade_blotter_rows_body(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [], "metaData": {"hasMore": False}})
    run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5, MT4])
    assert sent(cloud) == {
        "filter": {**WINDOW, "servers": [MT5, MT4], "executionResults": PAGE_RESULTS,
                   "hedgingType": "Any"},
        "pagination": {"skip": 0, "take": 100}}


def test_trade_blotter_rows_without_servers_asks_as_the_page_does(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [], "metaData": {"hasMore": False}})
    run_tool(server.get_trade_blotter_rows, FROM, TO)
    assert sent(cloud) == {
        "filter": {**WINDOW, "executionResults": PAGE_RESULTS, "hedgingType": "Any"},
        "pagination": {"skip": 0, "take": 100}}
    run_tool(server.get_trade_blotter_rows, FROM, TO, [])
    assert "servers" not in sent(cloud)["filter"]


def test_trade_blotter_rows_new_is_sent_only_when_named(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [], "metaData": {"hasMore": False}})
    run_tool(server.get_trade_blotter_rows, FROM, TO, execution_results=PAGE_RESULTS + ["New"])
    assert sent(cloud)["filter"]["executionResults"] == PAGE_RESULTS + ["New"]


def test_trade_blotter_rows_filters_and_order(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [], "metaData": {"hasMore": False}})
    run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], execution_results=["Replaced"],
             hedging_type="Partial", newest_first=True, skip=5, take=2000)
    assert sent(cloud) == {
        "filter": {**WINDOW, "servers": [MT5], "executionResults": ["Replaced"],
                   "hedgingType": "Partial", "sorting": "Desc"},
        "pagination": {"skip": 5, "take": 1000}}


def test_trade_blotter_rows_reports_has_more(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [dict(TB_ROW)],
                                               "metaData": {"hasMore": True}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], take=1)
    assert result == {"total": 1, "shown": 1, "hasMore": True,
                      "items": [{k: v for k, v in TB_ROW.items() if k != "makerSpread"}]}


def test_trade_blotter_rows_last_page(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [dict(TB_ROW)],
                                               "metaData": {"hasMore": False}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], full=True)
    assert result == {"total": 1, "shown": 1, "hasMore": False, "items": [TB_ROW]}


def test_trade_blotter_rows_past_the_cap(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [], "metaData": {"hasMore": True}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], skip=1000, take=5)
    assert result["hasMore"] is True and result["capReached"] is True and result["items"] == []
    assert "first 1000 rows" in result["hint"]


def test_trade_blotter_rows_trade_id_found(cloud, run_tool):
    other = dict(TB_ROW, tradeId="1")
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [other, dict(TB_ROW)],
                                               "metaData": {"hasMore": True}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], trade_id=800001,
                      columns=["tradeId"])
    assert result == {"total": 2, "shown": 1, "hasMore": True, "items": [{"tradeId": "800001"}]}


def test_trade_blotter_rows_refuses_a_column_no_row_has(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [dict(TB_ROW)],
                                               "metaData": {"hasMore": False}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, columns=["tradeId", "time"])
    assert result["unknownColumns"] == ["time"] and "items" not in result
    assert result["availableColumns"] == sorted(TB_ROW)


def test_trade_blotter_rows_trade_id_missing_from_a_partial_page_warns(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [dict(TB_ROW)],
                                               "metaData": {"hasMore": True}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], trade_id=7)
    assert result["shown"] == 0 and "this page only" in result["warning"]


def test_trade_blotter_rows_trade_id_missing_from_the_whole_window(cloud, run_tool):
    cloud.on("POST", TRADE_BLOTTER, json_body={"items": [dict(TB_ROW)],
                                               "metaData": {"hasMore": False}})
    result = run_tool(server.get_trade_blotter_rows, FROM, TO, [MT5], trade_id=7)
    assert result["shown"] == 0 and "warning" not in result


def drill_down(sender):
    return {"trade": {"tradeId": "800001", "senderId": str(sender)}, "executions": [{}]}


def test_drill_down_sends_the_ids_as_integers(cloud, run_tool):
    cloud.on("POST", DRILL_DOWN, json_body=drill_down(MT5))
    result = run_tool(server.get_trade_blotter_execution, MT5, "800001", "7000000000000000001",
                      "7000000000000000003")
    assert cloud.calls == [("POST", DRILL_DOWN, {
        "senderId": MT5, "tradeId": 800001, "executionId": 7000000000000000001,
        "liquidityProviderOrderId": 7000000000000000003})]
    assert result == drill_down(MT5)


def test_drill_down_without_an_lp_order_id(cloud, run_tool):
    cloud.on("POST", DRILL_DOWN, json_body=drill_down(MT5))
    run_tool(server.get_trade_blotter_execution, MT5, 800001, "7000000000000000001", "")
    assert sent(cloud) == {"senderId": MT5, "tradeId": 800001,
                           "executionId": 7000000000000000001}


def test_drill_down_refuses_an_id_that_is_not_a_number(cloud, run_tool):
    result = run_tool(server.get_trade_blotter_execution, MT5, 800001, "7.69e18")
    assert "whole numbers" in result["error"] and cloud.calls == []


def test_drill_down_warns_when_the_trade_is_another_servers(cloud, run_tool):
    cloud.on("POST", DRILL_DOWN, json_body=drill_down(MT4))
    result = run_tool(server.get_trade_blotter_execution, MT5, 800001, "7000000000000000001")
    assert f"belongs to server {MT4}, not {MT5}" in result["warning"]
    assert result["trade"]["tradeId"] == "800001"


# --- order blotter and markouts -----------------------------------------------

OB_ROW = {"createdTimestamp": "2026-10-09T12:00:01+00:00", "traceId": "58515_1",
          "takerComponentId": str(MT5), "coreSymbol": "EURUSD", "makerComponentId": str(LP),
          "decimalPlaces": 5, "orderExecutions": [{"coreSymbol": "EURUSD"}, {"coreSymbol": "EURUSD"}]}


@pytest.mark.parametrize("tool, args", [
    (server.get_order_blotter, (FROM, TO)),
    (server.get_markouts_report, (FROM, TO)),
    (server.get_open_positions, ()),
])
def test_bridge_ids_is_refused_and_nothing_is_sent(cloud, run_tool, tool, args):
    result = run_tool(tool, *args, bridge_ids=[91515])
    assert "bridge_ids is not a filter" in result["error"] and "server_ids" in result["fix"]
    assert cloud.calls == []


def test_bridge_ids_positional_is_refused_too(cloud, run_tool):
    assert "error" in run_tool(server.get_order_blotter, FROM, TO, [91515])
    assert "error" in run_tool(server.get_markouts_report, FROM, TO, [91515])
    assert "error" in run_tool(server.get_open_positions, [91515])
    assert cloud.calls == []


def test_order_blotter_uses_the_contract_field_names(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([], hasMore=False))
    run_tool(server.get_order_blotter, FROM, TO, symbols=["EURUSD"], skip=3, take=7,
             server_ids=[MT5], liquidity_provider_ids=[LP], logins=["1001"], groups=["g"],
             trace_ids=["58515_1"], newest_first=True)
    assert cloud.calls == [("POST", ORDER_BLOTTER, {
        "filter": {**WINDOW, "servers": [MT5], "makers": [LP], "symbols": ["EURUSD"],
                   "logins": ["1001"], "groups": ["g"], "traceIds": ["58515_1"],
                   "sorting": "Desc"},
        "pagination": {"skip": 3, "take": 7}})]


def test_order_blotter_without_filters(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([], hasMore=False))
    run_tool(server.get_order_blotter, FROM, TO, take=5000)
    assert sent(cloud) == {"filter": WINDOW, "pagination": {"skip": 0, "take": 1000}}


def test_order_blotter_counts_the_executions_instead_of_listing_them(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([dict(OB_ROW)], hasMore=False))
    result = run_tool(server.get_order_blotter, FROM, TO)
    assert result["items"] == [{"createdTimestamp": "2026-10-09T12:00:01+00:00",
                                "traceId": "58515_1", "takerComponentId": str(MT5),
                                "coreSymbol": "EURUSD", "makerComponentId": str(LP),
                                "executions": 2}]


def test_order_blotter_full_keeps_the_executions(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([dict(OB_ROW)], hasMore=False))
    assert run_tool(server.get_order_blotter, FROM, TO, full=True)["items"] == [OB_ROW]


def test_order_blotter_columns(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([dict(OB_ROW)], hasMore=False))
    result = run_tool(server.get_order_blotter, FROM, TO, columns=["decimalPlaces", "executions"])
    assert result["items"] == [{"decimalPlaces": 5, "executions": 2}]


def test_order_blotter_refuses_a_column_no_row_has(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([dict(OB_ROW)], hasMore=False))
    result = run_tool(server.get_order_blotter, FROM, TO,
                      columns=["time", "symbol", "coreSymbol", "executions"])
    assert result["unknownColumns"] == ["time", "symbol"] and "items" not in result
    # the derived `executions` counts as a field of the row
    assert "executions" in result["availableColumns"]
    assert "createdTimestamp" in result["availableColumns"]


def test_order_blotter_full_ignores_columns(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([dict(OB_ROW)], hasMore=False))
    result = run_tool(server.get_order_blotter, FROM, TO, columns=["time"], full=True)
    assert result["items"] == [OB_ROW]


def test_order_blotter_no_rows_nothing_to_check(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([], hasMore=False))
    result = run_tool(server.get_order_blotter, FROM, TO, columns=["time"])
    assert result["items"] == [] and "error" not in result


def test_order_blotter_past_the_cap(cloud, run_tool):
    cloud.on("POST", ORDER_BLOTTER, json_body=page([], hasMore=True))
    result = run_tool(server.get_order_blotter, FROM, TO, skip=1000, take=5)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "first 1000 rows" in result["hint"]


def test_markouts_uses_the_contract_field_names(cloud, run_tool):
    cloud.on("POST", MARKOUTS, json_body=page([], hasMore=False))
    run_tool(server.get_markouts_report, FROM, TO, symbols=["XAUUSD"], skip=1, take=2,
             server_ids=[MT5], liquidity_provider_ids=[LP], logins=["1001"],
             groups=["real\\*"], newest_first=True)
    assert cloud.calls == [("POST", MARKOUTS, {
        "filter": {**WINDOW, "servers": [MT5], "makers": [LP], "symbols": ["XAUUSD"],
                   "logins": ["1001"], "groups": ["real\\*"], "sorting": "Desc"},
        "pagination": {"skip": 1, "take": 2}})]


def test_markouts_rows_columns_and_cap(cloud, run_tool):
    cloud.on("POST", MARKOUTS, json_body=page(rows(100, price=1.1), hasMore=True))
    result = run_tool(server.get_markouts_report, FROM, TO, skip=900)
    assert result["items"][0] == {"n": 0, "price": 1.1}
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    result = run_tool(server.get_markouts_report, FROM, TO, columns=["price"])
    assert result["items"][0] == {"price": 1.1} and "hint" not in result


def test_markouts_refuses_a_column_no_row_has(cloud, run_tool):
    cloud.on("POST", MARKOUTS, json_body=page(rows(2, price=1.1), hasMore=False))
    result = run_tool(server.get_markouts_report, FROM, TO, columns=["price", "markout"])
    assert result["unknownColumns"] == ["markout"] and "items" not in result
    assert result["availableColumns"] == ["n", "price"]


AGG_ROW = {"entityId": "1001", "hedgingType": "ABook", "totalMarkoutInUsd": 5.5,
           "commissionInUsd": 1.0, "curve": [{"horizon": 1, "value": 0.1}]}


def test_markouts_aggregated_body(cloud, run_tool):
    cloud.on("POST", MARKOUTS_AGG, json_body={"items": [], "metaData": {"hasMore": False},
                                              "methodology": {"weighting": "Volume-weighted"}})
    result = run_tool(server.get_markouts_aggregated, FROM, TO, dimension="Symbol",
                      logins=["1001"], groups=["g"], symbols=["EURUSD"], servers=[MT5],
                      skip=10, take=5000)
    assert cloud.calls == [("POST", MARKOUTS_AGG, {
        "filter": {**WINDOW, "dimension": "Symbol", "logins": ["1001"], "groups": ["g"],
                   "symbols": ["EURUSD"], "servers": [MT5]},
        "pagination": {"skip": 10, "take": 1000}})]
    assert result == {"items": [], "metaData": {"hasMore": False},
                      "methodology": {"weighting": "Volume-weighted"}}


def test_markouts_aggregated_refuses_an_unknown_dimension(cloud):
    with pytest.raises(ValueError, match="dimension must be one of"):
        asyncio.run(server.get_markouts_aggregated(FROM, TO, dimension="Account"))
    assert cloud.calls == []


def test_markouts_aggregated_drops_the_curve_unless_asked(cloud, run_tool):
    cloud.on("POST", MARKOUTS_AGG, json_body={"items": [dict(AGG_ROW)],
                                              "metaData": {"hasMore": False}})
    plain = run_tool(server.get_markouts_aggregated, FROM, TO)["items"][0]
    assert "curve" not in plain and plain["totalMarkoutInUsd"] == 5.5
    assert run_tool(server.get_markouts_aggregated, FROM, TO, include_curve=True)["items"] == [AGG_ROW]


def test_markouts_aggregated_fields_keep_the_keys(cloud, run_tool):
    cloud.on("POST", MARKOUTS_AGG, json_body={"items": [dict(AGG_ROW)],
                                              "metaData": {"hasMore": False}})
    result = run_tool(server.get_markouts_aggregated, FROM, TO, fields=["commissionInUsd"])
    assert result["items"] == [{"entityId": "1001", "hedgingType": "ABook", "commissionInUsd": 1.0}]
    result = run_tool(server.get_markouts_aggregated, FROM, TO, fields=["commissionInUsd"],
                      include_curve=True)
    assert set(result["items"][0]) == {"entityId", "hedgingType", "commissionInUsd", "curve"}


def test_markouts_aggregated_stops_where_no_skip_reaches(cloud, run_tool):
    # Its handler would serve 50 000 rows, but no report takes a skip above 9999: the
    # page at skip 9900 is the last one paging can read.
    cloud.on("POST", MARKOUTS_AGG, json_body={"items": [dict(AGG_ROW)] * 100,
                                              "metaData": {"hasMore": True}})
    result = run_tool(server.get_markouts_aggregated, FROM, TO, skip=9_900)
    assert sent(cloud)["pagination"] == {"skip": 9_900, "take": 100}
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "no skip above 9999" in result["hint"]


# --- MiFIR -------------------------------------------------------------------
# Field names and shapes from the reporting spec (MifirFilter, MifirTradeModel,
# MifirUserModel, MifirResponse) and a live read of a test Cloud on 2026-11-17.

MIFIR = R + "regulatory/mifir"
MIFIR_USER = {"login": 1001, "firstName": "Alice", "lastName": "Example",
              "clientIdCodeType": "", "clientIdCode": "", "clientDob": ""}


def mifir_trade(deal, **extra):
    row = {"takerComponentId": str(MT5), "login": "1001", "dealId": deal, "symbol": "EURUSD",
           "side": 0, "countryIsoCode": "DE", "createdTimestamp": f"2026-10-09T12:00:0{deal % 10}.5",
           "lei": None, "volume": 1.0, "openPrice": 1.1, "investmentDecision": None,
           "executionWithinFirm": None, "decisionMakerCode": None, "transmission": 0,
           "tradingPlatform": "Mt5", "tradeEntryType": "Open"}
    row.update(extra)
    return row


def test_mifir_trades_by_default_with_only_the_window(cloud, run_tool):
    cloud.on("POST", MIFIR + "/trades", json_body=page([], total=0, hasMore=False))
    run_tool(server.get_mifir_report, FROM, TO, server_ids=[], logins=[], symbols=[])
    assert cloud.calls == [("POST", MIFIR + "/trades",
                            {"filter": WINDOW, "pagination": {"skip": 0, "take": 100}})]


def test_mifir_uses_the_contract_field_names(cloud, run_tool):
    cloud.on("POST", MIFIR + "/trades", json_body=page([mifir_trade(5001)], total=1, hasMore=False))
    result = run_tool(server.get_mifir_report, FROM, TO, server_ids=[MT5],
                      logins=["1001", "!1004"], groups=["real\\A"], symbols=["EURUSD"],
                      skip=20, take=5000)
    assert sent(cloud) == {
        "filter": {**WINDOW, "servers": [MT5], "logins": ["1001", "!1004"],
                   "groups": ["real\\A"], "symbols": ["EURUSD"]},
        "pagination": {"skip": 20, "take": 1000}}
    assert list(result["items"][0]) == list(server._MIFIR_TRADE_COLUMNS)


def test_mifir_full_and_columns(cloud, run_tool):
    row = mifir_trade(5001)
    cloud.on("POST", MIFIR + "/trades", json_body=page([dict(row)], total=1, hasMore=False))
    assert run_tool(server.get_mifir_report, FROM, TO, full=True)["items"] == [row]
    result = run_tool(server.get_mifir_report, FROM, TO, columns=["dealId", "lei"])
    assert result["items"] == [{"dealId": 5001, "lei": None}]


def test_mifir_refuses_a_column_no_row_has(cloud, run_tool):
    cloud.on("POST", MIFIR + "/trades", json_body=page([mifir_trade(5001)], total=1, hasMore=False))
    result = run_tool(server.get_mifir_report, FROM, TO, columns=["dealId", "dealTime"])
    assert result["unknownColumns"] == ["dealTime"] and "items" not in result


def test_mifir_users_come_whole(cloud, run_tool):
    cloud.on("POST", MIFIR + "/users", json_body={"items": [dict(MIFIR_USER)],
                                                  "metaData": {"total": 1, "hasMore": False}})
    result = run_tool(server.get_mifir_report, FROM, TO, "users", logins=["1001"])
    assert cloud.calls[0][1] == MIFIR + "/users"
    assert sent(cloud)["filter"] == {**WINDOW, "logins": ["1001"]}
    assert result["items"] == [MIFIR_USER]


def test_mifir_refuses_an_unknown_part_and_sends_nothing(cloud, run_tool):
    result = run_tool(server.get_mifir_report, FROM, TO, "both")
    assert cloud.calls == [] and "Nothing was sent" in result["error"]


def test_mifir_says_when_the_cap_is_reached(cloud, run_tool):
    cloud.on("POST", MIFIR + "/trades", json_body=page(rows(1000), hasMore=True))
    result = run_tool(server.get_mifir_report, FROM, TO, skip=9000, take=1000, full=True)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "first 10000 rows" in result["hint"]


def mifir_answer(trades, users, has_more=False):
    return {"trades": {"items": trades, "metaData": {"total": len(trades), "hasMore": has_more},
                       "refs": {}},
            "users": {"items": users, "metaData": {"total": len(users), "hasMore": False}},
            "refs": {"takers": [{"componentId": str(MT5), "internalId": "7", "name": "MT5-Test",
                                 "type": "MT5", "isDeleted": False}]}}


def test_mifir_summary_counts_both_parts_from_one_read(cloud, run_tool):
    trades = [mifir_trade(5001),
              mifir_trade(5002, side=1, tradeEntryType="Close", investmentDecision="ALGO1",
                          executionWithinFirm="ALGO1"),
              mifir_trade(5004, login="1002", symbol="GBPUSD", countryIsoCode=None)]
    users = [dict(MIFIR_USER), {**MIFIR_USER, "login": 1002, "clientIdCode": "X1"}]
    cloud.on("POST", MIFIR, json_body=mifir_answer(trades, users))
    result = run_tool(server.get_mifir_report, FROM, TO, "summary", skip=5, take=10)
    assert cloud.calls == [("POST", MIFIR, {"filter": WINDOW, "pagination": {"skip": 0, "take": 1000}})]
    t = result["trades"]
    assert (t["total"], t["hasMore"], t["read"]) == (3, False, 3)
    assert (t["firstTime"], t["lastTime"]) == ("2026-10-09T12:00:01.5", "2026-10-09T12:00:04.5")
    assert t["dealIds"] == {"min": 5001, "max": 5004, "contiguous": False}
    assert t["logins"] == 2
    assert t["bySymbol"] == {"EURUSD": 2, "GBPUSD": 1}
    assert t["bySide"] == {"buy": 2, "sell": 1}
    assert t["byTradeEntryType"] == {"Open": 2, "Close": 1}
    assert t["byCountryIsoCode"] == {"DE": 2, "(none)": 1}
    assert t["investmentDecision"] == {"ALGO1": {"rows": 1, "dealIds": [5002]}}
    assert t["filled"]["dealId"] == 3 and t["filled"]["executionWithinFirm"] == 1
    assert "lei" not in t["filled"] and t["filled"]["countryIsoCode"] == 2
    assert result["users"] == {"total": 2, "hasMore": False, "read": 2, "logins": [1001, 1002],
                               "withoutClientIdCode": 1}
    assert result["takers"] == [{"componentId": str(MT5), "name": "MT5-Test", "type": "MT5"}]
    assert "hint" not in result


def test_mifir_summary_says_when_it_counts_only_part_of_the_window(cloud, run_tool):
    cloud.on("POST", MIFIR, json_body=mifir_answer([mifir_trade(5001)], [], has_more=True))
    result = run_tool(server.get_mifir_report, FROM, TO, "summary")
    assert result["trades"]["hasMore"] is True and "first 1000 rows" in result["hint"]


def test_mifir_summary_of_an_empty_window(cloud, run_tool):
    cloud.on("POST", MIFIR, json_body=mifir_answer([], []))
    result = run_tool(server.get_mifir_report, FROM, TO, "summary")
    assert result["trades"] == {"total": 0, "hasMore": False, "read": 0}
    assert result["users"]["logins"] == [] and result["takers"][0]["type"] == "MT5"


# --- FIX messages --------------------------------------------------------------

def fix_item(raw, fields=None):
    return {"timestamp": "2026-10-10T10:27:53.758+00:00", "type": "Logon", "raw": raw,
            "componentId": str(LP), "fields": fields if fields is not None else []}


def fix_answer(*items, has_more=False):
    return {"refs": {"makers": [], "servers": []}, "metaData": {"hasMore": has_more},
            "items": list(items)}


def test_fix_messages_only_the_window(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer())
    run_tool(server.get_fix_messages, FROM, TO)
    assert cloud.calls == [("POST", FIX, {"filter": WINDOW,
                                          "pagination": {"skip": 0, "take": 100}})]


def test_fix_messages_for_an_lp_switch_the_fix_servers_off(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer())
    run_tool(server.get_fix_messages, FROM, TO, liquidity_provider_ids=[LP])
    assert sent(cloud)["filter"] == {**WINDOW, "makers": [LP], "servers": []}


def test_fix_messages_for_a_fix_server_switch_the_lps_off(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer())
    run_tool(server.get_fix_messages, FROM, TO, server_ids=[FIX_SERVER])
    assert sent(cloud)["filter"] == {**WINDOW, "makers": [], "servers": [FIX_SERVER]}


def test_fix_messages_with_both_sides(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer())
    run_tool(server.get_fix_messages, FROM, TO, [LP], [FIX_SERVER])
    assert sent(cloud)["filter"] == {**WINDOW, "makers": [LP], "servers": [FIX_SERVER]}


def test_fix_messages_other_filters(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer())
    run_tool(server.get_fix_messages, FROM, TO, sender_comp_ids=["A_t"], target_comp_ids=["B"],
             accounts=["acc"], trace_ids=["1_2"], symbols=["EUR/USD"],
             message_types=["NewOrderSingle"], direction="Incoming", skip=10, take=5000)
    assert sent(cloud) == {
        "filter": {**WINDOW, "senderCompIds": ["A_t"], "targetCompIds": ["B"],
                   "accounts": ["acc"], "traceIds": ["1_2"], "symbols": ["EUR/USD"],
                   "includedTypes": ["NewOrderSingle"], "directions": ["Incoming"]},
        "pagination": {"skip": 10, "take": 1000}}


LOGON = SOH.join(["8=FIX.4.4", "35=A", "49=acme_t1", "553=user", "554=p|w%d", "1554=keep",
                  "925=new", "96=blob", "1402=enc", "1404=enc2", "55=EURUSD", "10=212", ""])


def test_fix_messages_mask_every_secret_tag_in_raw(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(LOGON)))
    result = run_tool(server.get_fix_messages, FROM, TO)
    assert result["items"][0]["raw"] == SOH.join([
        "8=FIX.4.4", "35=A", "49=acme_t1", "553=user", "554=***", "1554=keep", "925=***",
        "96=***", "1402=***", "1404=***", "55=EURUSD", "10=212", ""])
    assert result["maskedSecrets"] == 5


def test_fix_messages_mask_a_secret_that_starts_the_message(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(f"554=secret{SOH}35=A{SOH}")))
    assert run_tool(server.get_fix_messages, FROM, TO)["items"][0]["raw"] == f"554=***{SOH}35=A{SOH}"


def test_fix_messages_mask_a_pipe_delimited_copy(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer(fix_item("8=FIX.4.4|35=A|554=secret|10=1|")))
    result = run_tool(server.get_fix_messages, FROM, TO)
    assert result["items"][0]["raw"] == "8=FIX.4.4|35=A|554=***|10=1|"
    assert result["maskedSecrets"] == 1


def test_fix_messages_mask_the_parsed_fields(cloud, run_tool):
    fields = [{"tagId": 554, "tagName": "Password", "value": "secret", "tag": "Password"},
              {"tagId": "925", "tagName": "NewPassword", "value": "secret2"},
              {"tagId": None, "tagName": "password", "value": "secret3"},
              {"tagId": 96, "value": "blob"},
              {"tagId": 554, "tagName": "Password", "value": ""},
              {"tagId": 553, "tagName": "Username", "value": "user"}]
    cloud.on("POST", FIX, json_body=fix_answer(fix_item("35=A" + SOH, fields)))
    result = run_tool(server.get_fix_messages, FROM, TO, include_fields=True)
    assert [f["value"] for f in result["items"][0]["fields"]] == ["***", "***", "***", "***", "", "user"]
    assert result["maskedSecrets"] == 4


def test_fix_messages_drop_the_fields_by_default_but_still_count_them(cloud, run_tool):
    fields = [{"tagId": 554, "tagName": "Password", "value": "secret"}]
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(f"35=A{SOH}554=secret{SOH}", fields)))
    result = run_tool(server.get_fix_messages, FROM, TO)
    assert "fields" not in result["items"][0]
    assert result["maskedSecrets"] == 2
    assert "secret" not in server.json.dumps(result)


def test_fix_messages_say_when_the_cap_is_reached(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer(*[fix_item("35=0" + SOH)] * 1000, has_more=True))
    result = run_tool(server.get_fix_messages, FROM, TO, take=1000)
    assert result["metaData"] == {"hasMore": True, "capReached": True}
    assert "first 1000 rows" in result["hint"]


EXEC_REPORT = SOH.join(["8=FIX.4.4", "35=8", "49=SRV", "56=A_t", "11=777", "37=888", "17=999",
                        "39=2", "150=F", "55=EURUSD", "54=1", "38=1000000", "40=1", "59=3",
                        "31=1.10011", "32=500000", "151=0", "14=1000000", "6=1.10016",
                        "60=20261016-11:58:45.112", "10=055", ""])
BOOK = SOH.join(["8=FIX.4.4", "35=W", "262=EURUSDt1", "55=EURUSD", "268=3",
                 "269=0", "270=1.10010", "271=1000000", "269=1", "270=1.10012", "271=500000",
                 "269=2", "270=1.10011", "271=7", "10=1", ""])


def test_fix_messages_summary_keeps_the_fill_tags_by_name(cloud, run_tool):
    item = {**fix_item(EXEC_REPORT), "type": "ExecutionReport", "direction": "Outgoing",
            "senderCompId": "SRV", "targetCompId": "A_t", "traceId": "", "orderId": None}
    cloud.on("POST", FIX, json_body=fix_answer(item))
    row = run_tool(server.get_fix_messages, FROM, TO, summary=True)["items"][0]
    assert not {"raw", "fields", "traceId", "orderId"} & set(row)
    assert row["msg"] == {
        "ClOrdID": "777", "OrderID": "888", "ExecID": "999", "OrdStatus": "2", "ExecType": "F",
        "Symbol": "EURUSD", "Side": "1", "OrderQty": "1000000", "OrdType": "1",
        "TimeInForce": "3", "LastPx": "1.10011", "LastQty": "500000", "LeavesQty": "0",
        "CumQty": "1000000", "AvgPx": "1.10016", "TransactTime": "20261016-11:58:45.112"}
    assert (row["senderCompId"], row["direction"], row["componentId"]) == ("SRV", "Outgoing", str(LP))


def test_fix_messages_summary_turns_a_book_into_levels(cloud, run_tool):
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(BOOK)))
    row = run_tool(server.get_fix_messages, FROM, TO, summary=True)["items"][0]
    assert row["bids"] == [["1.10010", "1000000"]]
    assert row["asks"] == [["1.10012", "500000"]]
    assert row["msg"] == {"MDReqID": "EURUSDt1", "Symbol": "EURUSD"}


MD_REQUEST = SOH.join(["8=FIX.4.4", "35=V", "262=EURUSD", "263=1", "264=0", "265=0",
                       "267=2", "269=0", "269=1", "146=1", "55=EURUSD", "10=1", ""])


def test_fix_messages_summary_gives_a_market_data_request_no_book(cloud, run_tool):
    # The request names the entry types it wants (269=0, 269=1) and carries no price.
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(MD_REQUEST)))
    row = run_tool(server.get_fix_messages, FROM, TO, summary=True)["items"][0]
    assert "bids" not in row and "asks" not in row
    assert row["msg"] == {"MDReqID": "EURUSD", "Symbol": "EURUSD"}


def test_fix_messages_summary_never_carries_a_secret(cloud, run_tool):
    fields = [{"tagId": 554, "tagName": "Password", "value": "p|w%d"}]
    cloud.on("POST", FIX, json_body=fix_answer(fix_item(LOGON, fields)))
    result = run_tool(server.get_fix_messages, FROM, TO, summary=True)
    assert result["maskedSecrets"] == 6
    text = server.json.dumps(result)
    assert "p|w" not in text and "***" not in text and "enc" not in text


# --- open positions ------------------------------------------------------------

def test_open_positions_sends_a_filter_and_no_pagination(cloud, run_tool):
    cloud.on("POST", OPEN_POSITIONS, json_body={"items": [], "refs": {}})
    run_tool(server.get_open_positions)
    assert cloud.calls == [("POST", OPEN_POSITIONS, {"filter": {}})]


def test_open_positions_uses_the_contract_field_names(cloud, run_tool):
    cloud.on("POST", OPEN_POSITIONS, json_body={"items": [], "refs": {}})
    run_tool(server.get_open_positions, symbols=["BTCUSD"], server_ids=[MT5],
             liquidity_provider_ids=[LP], logins=["9990"], groups=["real\\*"])
    assert sent(cloud) == {"filter": {"servers": [MT5], "makers": [LP], "symbols": ["BTCUSD"],
                                      "logins": ["9990"], "groups": ["real\\*"]}}


def test_open_positions_pages_the_whole_answer_here(cloud, run_tool):
    cloud.on("POST", OPEN_POSITIONS, json_body={"items": rows(11), "refs": {"makers": []}})
    result = run_tool(server.get_open_positions, skip=4, take=5)
    assert [r["n"] for r in result["items"]] == [4, 5, 6, 7, 8]
    assert result["metaData"] == {"total": 11, "hasMore": True}
    result = run_tool(server.get_open_positions, skip=10, take=5)
    assert [r["n"] for r in result["items"]] == [10]
    assert result["metaData"] == {"total": 11, "hasMore": False}


def test_maker_open_positions_body(cloud, run_tool):
    cloud.on("POST", MAKER_POSITIONS, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_open_positions, [LP], ["BTCUSD"], 5, 500)
    assert cloud.calls == [("POST", MAKER_POSITIONS, {
        "filter": {"makers": [LP], "symbols": ["BTCUSD"]},
        "pagination": {"skip": 5, "take": 100}})]


def test_maker_open_positions_without_filters(cloud, run_tool):
    cloud.on("POST", MAKER_POSITIONS, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_open_positions)
    assert sent(cloud) == {"filter": {}, "pagination": {"skip": 0, "take": 50}}


def test_maker_open_positions_has_more_is_recomputed(cloud, run_tool):
    cloud.on("POST", MAKER_POSITIONS, json_body=page(rows(1), total=4, hasMore=False))
    result = run_tool(server.get_maker_open_positions, take=1)
    assert result["metaData"] == {"total": 4, "hasMore": True}


def test_maker_open_positions_past_the_cap(cloud, run_tool):
    cloud.on("POST", MAKER_POSITIONS, json_body=page(rows(50), total=100, hasMore=True))
    result = run_tool(server.get_maker_open_positions, skip=50, take=50)
    assert result["metaData"] == {"total": 100, "hasMore": True, "totalCapped": True,
                                  "capReached": True}
    assert "first 100 rows" in result["hint"]


# --- maker ticks -----------------------------------------------------------------

def test_ticks_raw_with_an_explicit_window(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM, date_to=TO,
             skip=10, take=5000, newest_first=True)
    assert cloud.calls == [("POST", TICKS_RAW, {
        "filter": {**WINDOW, "makers": [LP], "symbols": ["EURUSD"], "sorting": "Desc"},
        "pagination": {"skip": 10, "take": 1000}})]


def test_ticks_raw_default_window_is_the_last_minutes(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], 7)
    filt = sent(cloud)["filter"]
    assert set(filt) == {"from", "to", "makers", "symbols"}
    assert filt["makers"] == [LP] and filt["symbols"] == ["EURUSD"]
    stamp = "%Y-%m-%dT%H:%M:%S.000Z"
    begin = server.datetime.strptime(filt["from"]["value"], stamp)
    end = server.datetime.strptime(filt["to"]["value"], stamp)
    assert filt["from"]["type"] == filt["to"]["type"] == "Absolute"
    assert (end - begin).total_seconds() == 7 * 60
    assert sent(cloud)["pagination"] == {"skip": 0, "take": 10}


def test_ticks_raw_needs_both_dates_to_leave_minutes_back(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM)
    assert sent(cloud)["filter"]["from"]["value"] != FROM


def test_ticks_raw_a_small_page_of_a_complete_window(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page(rows(10), total=848, hasMore=False))
    result = run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM, date_to=TO)
    assert result["metaData"] == {"total": 848, "hasMore": True}
    assert "warning" not in result


def test_ticks_raw_total_is_a_floor_when_the_cloud_stopped_counting(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page(rows(10), total=100, hasMore=True))
    result = run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM, date_to=TO)
    assert result["metaData"] == {"total": 100, "hasMore": True, "totalCapped": True}
    assert "warning" not in result


def test_ticks_raw_warns_when_a_slice_may_have_been_cut(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page(rows(1000), total=1001, hasMore=False))
    result = run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM, date_to=TO,
                      take=1000)
    assert result["metaData"] == {"total": 1001, "hasMore": True}
    assert "at most 1001 ticks" in result["warning"]


def test_ticks_raw_just_below_a_full_slice_does_not_warn(cloud, run_tool):
    cloud.on("POST", TICKS_RAW, json_body=page(rows(1000), total=1000, hasMore=False))
    result = run_tool(server.get_maker_ticks_raw, [LP], ["EURUSD"], date_from=FROM, date_to=TO,
                      take=1000)
    assert result["metaData"] == {"total": 1000, "hasMore": False} and "warning" not in result


def test_ticks_aggregated_sends_no_window(cloud, run_tool):
    cloud.on("POST", TICKS_AGG, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_ticks_aggregated, [LP], ["XAUUSD"])
    assert cloud.calls == [("POST", TICKS_AGG, {
        "filter": {"makers": [LP], "symbols": ["XAUUSD"]},
        "pagination": {"skip": 0, "take": 50}})]


def test_ticks_aggregated_per_lp_and_no_filters(cloud, run_tool):
    cloud.on("POST", TICKS_AGG, json_body=page([], total=0, hasMore=False))
    run_tool(server.get_maker_ticks_aggregated, per_lp=True, skip=5, take=5000)
    assert sent(cloud) == {"filter": {"view": "MakerCoreSymbol"},
                           "pagination": {"skip": 5, "take": 1000}}


def test_ticks_aggregated_has_more_is_recomputed(cloud, run_tool):
    cloud.on("POST", TICKS_AGG, json_body=page(rows(5), total=40, hasMore=False))
    result = run_tool(server.get_maker_ticks_aggregated, take=5)
    assert result["metaData"] == {"total": 40, "hasMore": True}


def test_ticks_aggregated_lists_a_crossed_row(cloud, run_tool):
    # An LP feed that merges two price ladders crosses its own book; the Cloud stores the
    # tick as sent and the report returns it.
    crossed = {"coreSymbol": "EURUSD", "bidMakerId": LP, "askMakerId": LP,
               "bestBid": 1.12782, "bestAsk": 1.12634, "spread": -0.00148}
    normal = {"coreSymbol": "GBPUSD", "bidMakerId": LP, "askMakerId": LP,
              "bestBid": 1.30000, "bestAsk": 1.30002, "spread": 0.00002}
    cloud.on("POST", TICKS_AGG, json_body=page([crossed, normal], total=2, hasMore=False))
    result = run_tool(server.get_maker_ticks_aggregated, [LP], per_lp=True)
    assert result["items"] == [crossed, normal]
    assert result["crossed"] == [{"coreSymbol": "EURUSD", "bidMakerId": LP, "askMakerId": LP}]
    assert "own top of book" in result["warning"]


def test_ticks_aggregated_adds_nothing_when_no_row_is_crossed(cloud, run_tool):
    locked = {"coreSymbol": "GBPUSD", "bestBid": 1.3, "bestAsk": 1.3}
    one_sided = {"coreSymbol": "XAUUSD", "bestBid": None, "bestAsk": 2650.1}
    cloud.on("POST", TICKS_AGG, json_body=page([locked, one_sided], total=2, hasMore=False))
    result = run_tool(server.get_maker_ticks_aggregated)
    assert "crossed" not in result and "warning" not in result


# --- time allowed ----------------------------------------------------------------

@pytest.mark.parametrize("tool, args", [
    (server.get_trade_execution_report, (FROM, TO)),
    (server.get_trade_blotter_rows, (FROM, TO, [MT5])),
    (server.get_order_blotter, (FROM, TO)),
    (server.get_markouts_report, (FROM, TO)),
    (server.get_markouts_aggregated, (FROM, TO)),
    (server.get_mifir_report, (FROM, TO)),
    (server.get_mifir_report, (FROM, TO, "users")),
    (server.get_mifir_report, (FROM, TO, "summary")),
    (server.get_fix_messages, (FROM, TO)),
    (server.get_open_positions, ()),
    (server.get_maker_open_positions, ()),
    (server.get_maker_ticks_raw, ([LP], ["EURUSD"])),
    (server.get_maker_ticks_aggregated, ()),
])
def test_reports_get_the_long_timeout(monkeypatch, tool, args):
    seen = {}

    async def fake_post(path, body=None, timeout=30.0):
        seen["timeout"] = timeout
        return {"items": [], "metaData": {"hasMore": False}}

    monkeypatch.setattr(server, "_post", fake_post)
    asyncio.run(tool(*args))
    assert seen["timeout"] == server._REPORT_TIMEOUT == 120.0
