"""LP connectors: the LP's own symbol catalogue (export_lp_symbols, update_lp_symbols,
import_lp_symbols), its FIX-session parameters (update_lp_session_parameters) and its
execution timeouts (get_ / set_lp_execution_timeouts).

The two Excel imports answer 200 and mark a row Success whether or not the LP's liquidity
manager took it, a symbol import rewrites all three settings of a row, and a session import
creates a session it does not know. So a write tool reads first, uploads a sheet it builds
itself with only the rows that change, and reads again. A test queues the reads before and
after, and looks at the sheet and the form fields that went out.
"""

import asyncio
import io
import json
import re

import httpx
import openpyxl
import pytest

import server

CFG = "/api/v1/config/"
LP_SYMBOLS = CFG + "liquidity-provider/symbols"
LP_EXPORT = LP_SYMBOLS + "/export"
LP_IMPORT = LP_SYMBOLS + "/import"
MAKERS = CFG + "fix-session/maker"
TIMEOUTS = CFG + "liquidity-provider/trade-session/execution-timeout"
TIMEOUTS_ALL = TIMEOUTS + "/all"
SESSION_EXPORT = CFG + "liquidity-provider/session/parameter/export"
SESSION_IMPORT = CFG + "liquidity-provider/session/parameter/import"

LP = 4242
SYMBOLS_PATH = "/bucket/lp-symbols.xlsx"
SYMBOLS_LINK = {"originalFileName": "Client_LP_Symbols_Export.xlsx", "contentType": "XLSX",
                "signedUrl": "https://storage.example.test" + SYMBOLS_PATH + "?X-Goog-Signature=a"}
SESSION_PATH = "/bucket/lp-session.xlsx"
SESSION_LINK = {"originalFileName": "Client_LP_QUOTES_Parameters_Export.xlsx",
                "contentType": "XLSX",
                "signedUrl": "https://storage.example.test" + SESSION_PATH + "?X-Goog-Signature=b"}
LP_HEADER = ["Core symbol", "Connector symbol name", "Markup", "Price spike in percentage",
             "Price spike in points", "Tick count"]
SESSION_HEADER = ["Name", "Type", "Value"]

# A symbol of an LP: (name, LP-side name, markup, spike in percent, spike in points, ticks).
EUR = ("EURUSD.x", "EUR/USD", 0, None, None, None)
GBP = ("GBPUSD.x", "GBP/USD", 2, 0.5, None, 3)
OIL = ("OIL.x", "XTIUSD", 0, None, 20, 2)


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


def xlsx(header, rows) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    if header is not None:
        sheet.append(header)
    for row in rows:
        sheet.append(list(row))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def lp_json(state):
    """The LP's catalogue as liquidity-provider/symbols answers it: no price filter."""
    return {"items": [{"name": name, "connectorSymbolName": connector, "digits": 5,
                       "type": "Forex", "marginCurrency": "EUR", "profitCurrency": "USD",
                       "contractSize": 100000, "initialMargin": 0, "tickSize": 0,
                       "tickValue": 0, "markup": markup}
                      for name, connector, markup, *_ in state]}


def lp_reads(cloud, *states, export=None):
    """Queue what one read of the LP's catalogue is, per state: the JSON rows, then the
    export and its file. `export` replaces the file of the first state."""
    for index, state in enumerate(states):
        cloud.on("POST", LP_SYMBOLS, json_body=lp_json(state))
        cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
        content = export if index == 0 and export is not None else xlsx(LP_HEADER, state)
        cloud.on("GET", SYMBOLS_PATH, content=content)


def lp_answer(*rows, errors=()):
    """The LP symbol import's answer: a (name, status, message) per sheet row, then the
    items without `resource` - the refusal of the whole file or a failed save."""
    items = [{"resource": {"importedRowId": i + 2, "displayMessages": [], "coreSymbol": name},
              "status": status, "message": message}
             for i, (name, status, message) in enumerate(rows)]
    items += [{"resource": None, "status": "Failed", "message": text} for text in errors]
    failed = sum(1 for item in items if item["status"] == "Failed")
    return {"items": items,
            "metaData": {"total": len(items), "success": len(items) - failed, "failed": failed}}


def ok_rows(*names):
    return lp_answer(*[(name, "Success", None) for name in names])


def paths(cloud):
    return [(r.method, r.url.path) for r in cloud.requests]


def body(cloud, index):
    return json.loads(cloud.requests[index].content)


def upload(cloud, path):
    """(the rows of the workbook in the last upload to `path`, its dimensions, the other
    form fields)."""
    request = [r for r in cloud.requests if r.url.path == path][-1]
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    rows, dims, fields = None, None, {}
    for part in request.content.split(b"--" + boundary):
        head, _, data = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', head)
        if not name:
            continue
        data = data.rstrip(b"\r\n")
        if b"filename=" in head:
            workbook = openpyxl.load_workbook(io.BytesIO(data))
            sheet = workbook.worksheets[0]
            rows = [list(r) for r in sheet.iter_rows(values_only=True)]
            dims = (len(workbook.worksheets), sheet.dimensions)
        else:
            fields[name.group(1).decode()] = data.decode()
    return rows, dims, fields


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


@pytest.fixture
def timeouts(monkeypatch, cloud):
    """The timeout of every httpx client the server opens, in order."""
    patched, seen = server.httpx.AsyncClient, []

    def client(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return patched(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    return seen


# --- export_lp_symbols ------------------------------------------------------------------

def test_export_lp_symbols_names_the_lp_and_returns_the_link(cloud, run_tool):
    cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
    assert run_tool(server.export_lp_symbols, LP) == SYMBOLS_LINK
    assert cloud.calls == [("POST", LP_EXPORT, {"liquidityProviderId": LP})]


def test_export_lp_symbols_saves_the_file_and_counts_the_symbols(cloud, run_tool, tmp_path):
    content = xlsx(LP_HEADER, [EUR, GBP, OIL])
    cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
    cloud.on("GET", SYMBOLS_PATH, content=content)
    target = tmp_path / "lp.xlsx"
    result = run_tool(server.export_lp_symbols, LP, save_to=str(target))
    assert target.read_bytes() == content
    assert result["savedTo"] == str(target) and result["symbolCount"] == 3
    assert "warning" not in result
    assert "authorization" not in cloud.requests[-1].headers   # the signed link needs no PAT


def test_export_lp_symbols_warns_on_a_header_only_sheet(cloud, run_tool, tmp_path):
    cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
    cloud.on("GET", SYMBOLS_PATH, content=xlsx(LP_HEADER, []))
    result = run_tool(server.export_lp_symbols, LP, save_to=str(tmp_path / "lp.xlsx"))
    assert result["symbolCount"] == 0
    assert "failed to read them" in result["warning"]


def test_export_lp_symbols_explains_a_bare_500(cloud):
    cloud.on("POST", LP_EXPORT, status=500, json_body={"status": 500, "traceId": "t"})
    with pytest.raises(httpx.HTTPStatusError, match="no liquidity provider with this id"):
        run_raw(server.export_lp_symbols, 999999)


# --- update_lp_symbols ------------------------------------------------------------------

def test_update_uploads_one_full_row_and_reports_the_second_read(cloud, run_tool):
    lp_reads(cloud, [EUR, GBP], [("EURUSD.x", "EURUSD", 0, None, None, None), GBP])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP,
                      [{"name": "EURUSD.x", "connectorSymbolName": "EURUSD"}])
    assert paths(cloud) == [("POST", LP_SYMBOLS), ("POST", LP_EXPORT), ("GET", SYMBOLS_PATH),
                            ("POST", LP_IMPORT),
                            ("POST", LP_SYMBOLS), ("POST", LP_EXPORT), ("GET", SYMBOLS_PATH)]
    assert body(cloud, 0) == {"liquidityProviderId": LP} == body(cloud, 1)
    rows, dims, fields = upload(cloud, LP_IMPORT)
    assert rows == [LP_HEADER, ["EURUSD.x", "EURUSD", 0, None, None, None]]
    # the import reads the first sheet and wants it 6 columns wide
    assert dims == (1, "A1:F2")
    assert fields == {"liquidityProviderId": str(LP)}
    assert result == {
        "ok": True,
        "updated": [{"name": "EURUSD.x", "changed": {"connectorSymbolName": ["EUR/USD", "EURUSD"]}}],
        "failed": [], "catalogue": {"before": 2, "after": 2},
        "import": {"httpStatus": 200, "rowsSent": 1, "rowsAnswered": 1}, "unchanged": [],
    }


def test_update_keeps_the_fields_a_change_leaves_out(cloud, run_tool):
    # the import overwrites all three: the markup and the filter go back as the LP holds them
    lp_reads(cloud, [GBP, OIL], [("GBPUSD.x", "GBP-USD", 2, 0.5, None, 3), OIL])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("GBPUSD.x"))
    result = run_tool(server.update_lp_symbols, LP,
                      [{"name": "GBPUSD.x", "connectorSymbolName": "GBP-USD"}])
    assert upload(cloud, LP_IMPORT)[0] == [LP_HEADER, ["GBPUSD.x", "GBP-USD", 2, 0.5, None, 3]]
    assert result["ok"] is True and [u["name"] for u in result["updated"]] == ["GBPUSD.x"]


def test_update_sends_a_markup_and_a_filter_in_points(cloud, run_tool):
    lp_reads(cloud, [EUR], [("EURUSD.x", "EUR/USD", 3, None, 15, 4)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [
        {"name": "EURUSD.x", "markup": 3, "priceFilter": {"points": 15, "tickCount": 4}}])
    assert upload(cloud, LP_IMPORT)[0][1] == ["EURUSD.x", "EUR/USD", 3, None, 15, 4]
    assert result["updated"] == [{"name": "EURUSD.x", "changed": {
        "markup": [0, 3], "priceFilter": [None, {"points": 15, "tickCount": 4}]}}]


def test_update_removes_a_filter_with_null(cloud, run_tool):
    lp_reads(cloud, [GBP], [("GBPUSD.x", "GBP/USD", 2, None, None, None)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("GBPUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "GBPUSD.x", "priceFilter": None}])
    assert upload(cloud, LP_IMPORT)[0][1] == ["GBPUSD.x", "GBP/USD", 2, None, None, None]
    assert result["updated"] == [{"name": "GBPUSD.x", "changed": {
        "priceFilter": [{"percentage": 0.5, "tickCount": 3}, None]}}]


def test_update_sends_nothing_when_the_lp_holds_the_values(cloud, run_tool):
    lp_reads(cloud, [EUR, GBP])
    result = run_tool(server.update_lp_symbols, LP, [
        {"name": "EURUSD.x", "connectorSymbolName": "EUR/USD"},
        {"name": "GBPUSD.x", "priceFilter": {"percentage": 0.5, "tickCount": 3}}])
    assert ("POST", LP_IMPORT) not in paths(cloud)
    assert result == {"ok": True, "updated": [], "unchanged": ["EURUSD.x", "GBPUSD.x"],
                      "note": "the LP already holds these values - nothing was sent"}


def test_update_sends_only_the_symbols_that_change(cloud, run_tool):
    lp_reads(cloud, [EUR, GBP], [EUR, ("GBPUSD.x", "GBP/USD", 5, 0.5, None, 3)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("GBPUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 0},
                                                     {"name": "GBPUSD.x", "markup": 5}])
    assert [row[0] for row in upload(cloud, LP_IMPORT)[0][1:]] == ["GBPUSD.x"]
    assert result["unchanged"] == ["EURUSD.x"] and result["import"]["rowsSent"] == 1


def test_update_finds_a_symbol_whatever_its_case_and_sends_the_stored_name(cloud, run_tool):
    lp_reads(cloud, [EUR], [("EURUSD.x", "EUR/USD", 1, None, None, None)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "eurusd.X", "markup": 1}])
    assert upload(cloud, LP_IMPORT)[0][1][0] == "EURUSD.x"
    assert result["updated"][0]["name"] == "EURUSD.x"


def test_update_refuses_a_symbol_the_lp_does_not_have(cloud, run_tool):
    lp_reads(cloud, [EUR])
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1},
                                                     {"name": "AUDCAD", "markup": 1}])
    assert result["notFound"] == ["AUDCAD"] and "Nothing was sent" in result["error"]
    assert "apply_liquidity_pool_symbol_configuration" in result["fix"]
    assert ("POST", LP_IMPORT) not in paths(cloud)


@pytest.mark.parametrize("changes, words", [
    ([], "changes is empty"),
    ([{"connectorSymbolName": "EURUSD"}], "name is missing"),
    ([{"name": "EURUSD.x"}], "no field to change"),
    ([{"name": "EURUSD.x", "digits": 5}], "unknown key(s) ['digits']"),
    ([{"name": "EURUSD.x", "connectorSymbolName": ""}], "connectorSymbolName is empty"),
    ([{"name": "EURUSD.x", "connectorSymbolName": " EUR/USD"}], "spaces around it"),
    ([{"name": "EURUSD.x", "connectorSymbolName": "EUR\nUSD"}], "line break"),
    ([{"name": "EURUSD.x", "connectorSymbolName": "X" * 128}], "longer than 127"),
    ([{"name": "EURUSD.x", "connectorSymbolName": 5}], "is not text"),
    ([{"name": "EURUSD.x", "markup": 1.5}], "markup 1.5 is not a whole number"),
    ([{"name": "EURUSD.x", "markup": True}], "markup True is not a whole number"),
    ([{"name": "EURUSD.x", "priceFilter": {"percentage": 0.5, "points": 3, "tickCount": 2}}],
     "not both"),
    ([{"name": "EURUSD.x", "priceFilter": {"percentage": 0.5}}], "needs a tickCount"),
    ([{"name": "EURUSD.x", "priceFilter": {"tickCount": 3}}], "needs a price spike"),
    ([{"name": "EURUSD.x", "priceFilter": {}}], "pass null to remove"),
    ([{"name": "EURUSD.x", "priceFilter": {"pct": 1, "tickCount": 2}}], "priceFilter is {"),
    ([{"name": "EURUSD.x", "priceFilter": {"points": -1, "tickCount": 2}}], "0 or more"),
    ([{"name": "EURUSD.x", "priceFilter": {"percentage": -0.5, "tickCount": 2}}], "0 or more"),
    ([{"name": "EURUSD.x", "markup": 1}, {"name": "eurusd.X", "markup": 2}], "more than once"),
])
def test_update_refuses_a_bad_change_before_any_request(cloud, run_tool, changes, words):
    result = run_tool(server.update_lp_symbols, LP, changes)
    assert words in result["error"]
    assert "Nothing was sent" in result["error"] or "nothing to change" in result["error"]
    assert cloud.requests == []


def test_update_dry_run_reads_and_sends_nothing(cloud, run_tool):
    lp_reads(cloud, [EUR, GBP])
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 4},
                                                     {"name": "GBPUSD.x", "markup": 2}],
                      dry_run=True)
    assert result == {"dryRun": True,
                      "plan": [{"name": "EURUSD.x", "changed": {"markup": [0, 4]}}],
                      "unchanged": ["GBPUSD.x"], "note": "nothing was sent"}
    assert ("POST", LP_IMPORT) not in paths(cloud)


def test_update_lists_a_row_the_lp_did_not_take_although_the_answer_says_success(cloud, run_tool):
    # the row reads Success also when the liquidity manager refused it
    lp_reads(cloud, [EUR], [EUR])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP,
                      [{"name": "EURUSD.x", "connectorSymbolName": "EURUSD"}])
    assert result["ok"] is False and result["updated"] == []
    assert result["failed"] == [{"name": "EURUSD.x",
                                 "differs": {"connectorSymbolName": ["EUR/USD", "EURUSD"]},
                                 "message": "the LP holds other values than were sent: the "
                                            "row was not taken"}]


def test_update_passes_on_the_message_of_a_refused_row(cloud, run_tool):
    lp_reads(cloud, [EUR], [EUR])
    cloud.on("POST", LP_IMPORT, json_body=lp_answer(
        ("EURUSD.x", "Failed", "Core symbol with name EURUSD.x is not found.")))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 9}])
    assert result["failed"][0]["message"] == "Core symbol with name EURUSD.x is not found."


def test_update_reports_the_refusal_of_the_whole_file(cloud, run_tool):
    lp_reads(cloud, [EUR], [EUR])
    cloud.on("POST", LP_IMPORT, json_body=lp_answer(errors=["File format is incorrect."]))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 9}])
    assert result["import"]["error"] == "File format is incorrect."
    assert result["failed"][0]["message"] == "File format is incorrect."


def test_update_stops_when_the_export_does_not_match_the_catalogue(cloud):
    # the export answers a header-only sheet when its own read of the LP fails
    lp_reads(cloud, [EUR, GBP], export=xlsx(LP_HEADER, []))
    with pytest.raises(RuntimeError, match="the LP's export lists 0 symbols and its catalogue 2"):
        run_raw(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}])
    assert ("POST", LP_IMPORT) not in paths(cloud)


def test_update_stops_when_the_export_and_the_catalogue_disagree_on_a_row(cloud):
    lp_reads(cloud, [EUR], export=xlsx(LP_HEADER, [("EURUSD.x", "EURUSD", 0, None, None, None)]))
    with pytest.raises(RuntimeError, match="disagree on EURUSD.x"):
        run_raw(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}])
    assert ("POST", LP_IMPORT) not in paths(cloud)


def test_update_without_an_answer_still_reports_what_the_lp_holds(cloud, run_tool, no_answer):
    lp_reads(cloud, [EUR], [("EURUSD.x", "EUR/USD", 7, None, None, None)])
    calls = no_answer("_post_file")
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 7}])
    assert calls[0][1] == {"timeout": 120.0}
    assert result["import"]["httpStatus"] is None
    assert "may still have been applied" in result["import"]["error"]
    assert [u["name"] for u in result["updated"]] == ["EURUSD.x"]


def test_update_names_changes_it_did_not_make(cloud, run_tool):
    lp_reads(cloud, [EUR, GBP, OIL], [("EURUSD.x", "EUR/USD", 1, None, None, None),
                                      ("GBPUSD.x", "GBP/USD", 9, 0.5, None, 3),
                                      ("NEW.x", "NEW", 0, None, None, None)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}])
    assert result["catalogue"] == {"before": 3, "after": 3, "otherChanges": {
        "appeared": ["NEW.x"], "disappeared": ["OIL.x"], "changed": ["GBPUSD.x"]}}


def test_update_says_so_when_the_lp_cannot_be_read_back(cloud, run_tool):
    cloud.on("POST", LP_SYMBOLS, json_body=lp_json([EUR]))
    cloud.on("POST", LP_SYMBOLS, status=404, json_body={"detail": "Unable to get symbols"})
    cloud.on("POST", LP_EXPORT, json_body=SYMBOLS_LINK)
    cloud.on("GET", SYMBOLS_PATH, content=xlsx(LP_HEADER, [EUR]))
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}])
    assert result["ok"] is False and "could not be read back" in result["readBack"]
    assert ("POST", LP_IMPORT) in paths(cloud)


def test_update_waits_longer_for_the_upload_than_for_a_read(cloud, run_tool, timeouts):
    lp_reads(cloud, [EUR], [("EURUSD.x", "EUR/USD", 1, None, None, None)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    run_tool(server.update_lp_symbols, LP, [{"name": "EURUSD.x", "markup": 1}])
    assert timeouts == [30.0, 30.0, 60.0, 120.0, 30.0, 30.0, 60.0]


def test_the_recipe_reads_the_answer_of_update_lp_symbols_as_the_tool_gives_it(cloud, run_tool):
    # step 2 of mt5_symbol_quotes: "`updated` lists the symbol and the same read shows ..."
    lp_reads(cloud, [EUR], [("EURUSD.x", "EURUSD", 0, None, None, None)])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x"))
    result = run_tool(server.update_lp_symbols, LP,
                      [{"name": "EURUSD.x", "connectorSymbolName": "EURUSD"}])
    assert [u["name"] for u in result["updated"]] == ["EURUSD.x"]
    step = next(step for step in server._RECIPES["mt5_symbol_quotes"]["steps"]
                if "update_lp_symbols" in step.get("tools", []))
    assert "`updated` lists the symbol" in step["success"]
    assert "connectorSymbolName" in step["success"]


# --- import_lp_symbols ------------------------------------------------------------------

def edited(tmp_path, rows, header=LP_HEADER):
    target = tmp_path / "lp-edited.xlsx"
    target.write_bytes(xlsx(header, rows))
    return str(target)


def test_import_uploads_only_the_rows_that_change(cloud, run_tool, tmp_path):
    lp_reads(cloud, [EUR, GBP, OIL], [("EURUSD.x", "EURUSD", 0, None, None, None),
                                      ("GBPUSD.x", "GBP/USD", 2, None, None, None), OIL])
    cloud.on("POST", LP_IMPORT, json_body=ok_rows("EURUSD.x", "GBPUSD.x"))
    path = edited(tmp_path, [("EURUSD.x", "EURUSD", 0, None, None, None),
                             ("GBPUSD.x", "GBP/USD", 2, None, None, None),   # filter cleared
                             OIL])                                            # untouched
    result = run_tool(server.import_lp_symbols, LP, path)
    assert upload(cloud, LP_IMPORT)[0] == [LP_HEADER, ["EURUSD.x", "EURUSD", 0, None, None, None],
                                           ["GBPUSD.x", "GBP/USD", 2, None, None, None]]
    assert [u["name"] for u in result["updated"]] == ["EURUSD.x", "GBPUSD.x"]
    # a whole export comes back: the untouched rows are counted, not listed
    assert result["unchanged"] == 1 and result["ok"] is True


def test_import_dry_run_shows_that_empty_filter_cells_remove_the_filter(cloud, run_tool, tmp_path):
    lp_reads(cloud, [GBP])
    path = edited(tmp_path, [("gbpusd.x", "GBP/USD", 2, None, None, None)])
    result = run_tool(server.import_lp_symbols, LP, path, dry_run=True)
    assert result["plan"] == [{"name": "GBPUSD.x", "changed": {
        "priceFilter": [{"percentage": 0.5, "tickCount": 3}, None]}}]
    assert ("POST", LP_IMPORT) not in paths(cloud)


@pytest.mark.parametrize("row, words", [
    ((None, "GBP/USD", 0, None, None, None), "Core symbol is not filled"),
    (("GBPUSD.x", None, 0, None, None, None), "connectorSymbolName is empty"),
    (("GBPUSD.x", "GBP/USD", None, None, None, None), "Markup is not filled"),
    (("GBPUSD.x", "GBP/USD", 1.5, None, None, None), "is not a whole number"),
    (("GBPUSD.x", "GBP/USD", 0, 0.5, None, None), "needs a tickCount"),
    (("GBPUSD.x", "GBP/USD", 0, None, None, 3), "needs a price spike"),
    (("GBPUSD.x", "GBP/USD", 0, 0.5, 10, 3), "not both"),
])
def test_import_refuses_an_invalid_row_before_any_request(cloud, run_tool, tmp_path, row, words):
    result = run_tool(server.import_lp_symbols, LP, edited(tmp_path, [EUR, row]))
    assert result["invalidRows"][0]["row"] == 3 and words in result["invalidRows"][0]["problem"]
    assert "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_import_refuses_a_symbol_listed_twice(cloud, run_tool, tmp_path):
    result = run_tool(server.import_lp_symbols, LP, edited(tmp_path, [EUR, ("eurusd.x",) + EUR[1:]]))
    assert result["invalidRows"] == [{"row": 3, "name": "eurusd.x",
                                      "problem": "the symbol is in row 2 as well"}]
    assert cloud.requests == []


@pytest.mark.parametrize("header, rows, words", [
    (LP_HEADER[:5], [EUR[:5]], "is not a symbol sheet of an LP"),
    (list(reversed(LP_HEADER)), [EUR], "is not a symbol sheet of an LP"),
    (LP_HEADER, [EUR + ("extra",)], "row 2 has a value beyond column F"),
])
def test_import_refuses_a_sheet_that_is_not_the_export(cloud, run_tool, tmp_path, header, rows,
                                                         words):
    result = run_tool(server.import_lp_symbols, LP, edited(tmp_path, rows, header=header))
    assert words in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_import_refuses_a_missing_file_and_an_empty_sheet(cloud, run_tool, tmp_path):
    assert "no such file" in run_tool(server.import_lp_symbols, LP, str(tmp_path / "x.xlsx"))["error"]
    assert "holds no symbol rows" in run_tool(server.import_lp_symbols, LP,
                                              edited(tmp_path, []))["error"]
    assert cloud.requests == []


def test_import_refuses_a_row_of_a_symbol_the_lp_does_not_have(cloud, run_tool, tmp_path):
    lp_reads(cloud, [EUR])
    result = run_tool(server.import_lp_symbols, LP,
                      edited(tmp_path, [EUR, ("AUDCAD", "AUD/CAD", 0, None, None, None)]))
    assert result["notFound"] == ["AUDCAD"]
    assert ("POST", LP_IMPORT) not in paths(cloud)


# --- the LP's FIX sessions (the check that an LP is the client's) -------------------------

def makers(*sessions, lp=LP):
    """fix-session/maker's answer: (session name, type) per session of the LP."""
    return {"items": [{"makerId": lp, "fixSessionType": kind, "fixSessionName": name,
                       "connectorType": "YourBourse"} for name, kind in sessions],
            "metaData": {"total": len(sessions), "hasMore": False},
            "refs": {"makers": [{"componentId": str(lp), "name": "LP", "isDeleted": False}]}}


SESSIONS = [("ACME-QUOTES", "QuoteSession"), ("ACME-TRADES", "TradeSession")]


# --- get_lp_execution_timeouts ---------------------------------------------------------

def timeouts_all(default, **symbols):
    items = [{"coreSymbol": name, "executionTimeout": value} for name, value in symbols.items()]
    items.append({"coreSymbol": None, "executionTimeout": default})
    return {"items": items, "refs": {"session": {"liquidityProviderId": LP, "name": "ACME-TRADES"},
                                     "liquidityProvider": {"liquidityProviderId": LP, "name": "LP"}}}


def test_get_timeouts_checks_the_lp_first_and_shows_the_overrides(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", TIMEOUTS_ALL, json_body=timeouts_all(13000, EURUSD_x=13000, GBPUSD_x=20000))
    result = run_tool(server.get_lp_execution_timeouts, LP)
    assert cloud.calls == [
        ("POST", MAKERS, {"skip": 0, "take": 1000, "includeDeleted": False, "makers": [LP]}),
        ("POST", TIMEOUTS_ALL, {"liquidityProviderId": LP})]
    assert result == {"lpId": LP, "tradeSession": "ACME-TRADES", "default": 13000,
                      "overrides": [{"coreSymbol": "GBPUSD_x", "executionTimeout": 20000}],
                      "symbolCount": 2}


def test_get_timeouts_lists_every_symbol_on_request(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", TIMEOUTS_ALL, json_body=timeouts_all(13000, EURUSD_x=13000))
    result = run_tool(server.get_lp_execution_timeouts, LP, include_all=True)
    assert result["items"] == [{"coreSymbol": "EURUSD_x", "executionTimeout": 13000}]


def test_get_timeouts_refuses_an_lp_that_is_not_the_clients(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body={"items": [], "metaData": {"total": 0}, "refs": {"makers": []}})
    result = run_tool(server.get_lp_execution_timeouts, 999999)
    assert "is not a liquidity provider of this client" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


def test_get_timeouts_ignores_sessions_of_another_lp_in_the_answer(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS, lp=7))
    result = run_tool(server.get_lp_execution_timeouts, LP)
    assert "is not a liquidity provider of this client" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


def test_get_timeouts_refuses_an_lp_without_a_trade_session(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(("ACME-QUOTES", "QuoteSession")))
    result = run_tool(server.get_lp_execution_timeouts, LP)
    assert "has no trade session" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


# --- set_lp_execution_timeouts ---------------------------------------------------------

def put_answer(*items):
    """The PUT's 202 answer: a (symbol, status, message) per item."""
    return {"items": [{"resource": {"coreSymbol": name, "executionTimeout": 1},
                       "status": status, "message": message} for name, status, message in items],
            "metaData": {"total": len(items)}}


def timeout_reads(cloud, *states):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    for default, symbols in states:
        cloud.on("POST", TIMEOUTS_ALL, json_body=timeouts_all(default, **symbols))


def test_set_timeout_puts_the_stored_name_and_reads_it_back(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 20000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(("EURUSD_x", "Success", None)))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "eurusd_X", "executionTimeout": 20000}])
    assert paths(cloud) == [("POST", MAKERS), ("POST", TIMEOUTS_ALL), ("PUT", TIMEOUTS),
                            ("POST", TIMEOUTS_ALL)]
    assert body(cloud, 2) == {"liquidityProviderId": LP,
                              "items": [{"coreSymbol": "EURUSD_x", "executionTimeout": 20000}]}
    assert result == {"ok": True,
                      "updated": [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 20000}],
                      "unchanged": [], "failed": [], "put": {"httpStatus": 202, "itemsSent": 1}}


def test_set_timeout_refuses_a_symbol_the_lp_does_not_serve(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "AUDCAD", "executionTimeout": 20000}])
    assert result["notFound"] == ["AUDCAD"] and "Nothing was sent" in result["error"]
    assert ("PUT", TIMEOUTS) not in paths(cloud)


def test_set_timeout_changes_the_default_only_with_the_flag(cloud, run_tool):
    refused = run_tool(server.set_lp_execution_timeouts, LP,
                       [{"coreSymbol": None, "executionTimeout": 15000}])
    assert "changes the default" in refused["error"] and "allow_default=True" in refused["fix"]
    assert cloud.requests == []
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (15000, {"EURUSD_x": 15000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer((None, "Success", None)))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": None, "executionTimeout": 15000}], allow_default=True)
    assert [c for c in cloud.calls if c[0] == "PUT"][0][2] == {
        "liquidityProviderId": LP, "items": [{"coreSymbol": None, "executionTimeout": 15000}]}
    assert result["updated"] == [{"coreSymbol": None, "from": 13000, "to": 15000}]


def test_set_timeout_sends_only_the_values_that_change(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000, "GBPUSD_x": 20000}),
                  (13000, {"EURUSD_x": 13000, "GBPUSD_x": 13000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(("GBPUSD_x", "Success", None)))
    result = run_tool(server.set_lp_execution_timeouts, LP, [
        {"coreSymbol": "EURUSD_x", "executionTimeout": 13000},
        {"coreSymbol": "GBPUSD_x", "executionTimeout": 13000}])
    assert [c for c in cloud.calls if c[0] == "PUT"][0][2]["items"] == [
        {"coreSymbol": "GBPUSD_x", "executionTimeout": 13000}]
    assert result["unchanged"] == ["EURUSD_x"] and result["ok"] is True


def test_set_timeout_sends_nothing_when_nothing_changes(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 13000}])
    assert result["updated"] == [] and result["unchanged"] == ["EURUSD_x"]
    assert ("PUT", TIMEOUTS) not in paths(cloud)


def test_set_timeout_dry_run_reads_and_sends_nothing(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}], dry_run=True)
    assert result["plan"] == [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}]
    assert ("PUT", TIMEOUTS) not in paths(cloud)


@pytest.mark.parametrize("timeouts_arg, words", [
    ([], "timeouts is empty"),
    ([{"coreSymbol": "EURUSD_x"}], "an item is {coreSymbol, executionTimeout}"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": 1, "x": 1}], "an item is"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": 0}], "1 ms or more"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": -5}], "1 ms or more"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": 1.5}], "is not a whole number"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": True}], "is not a whole number"),
    ([{"coreSymbol": 5, "executionTimeout": 100}], "coreSymbol is a symbol name"),
    ([{"coreSymbol": "EURUSD_x", "executionTimeout": 100},
      {"coreSymbol": "eurusd_x", "executionTimeout": 200}], "more than once"),
    ([{"coreSymbol": f"S{i}", "executionTimeout": 100} for i in range(51)], "the limit is 50"),
])
def test_set_timeout_refuses_a_bad_item_before_any_request(cloud, run_tool, timeouts_arg, words):
    result = run_tool(server.set_lp_execution_timeouts, LP, timeouts_arg)
    assert words in result["error"]
    assert cloud.requests == []


def test_set_timeout_checks_the_lp_before_it_reads_or_writes(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body={"items": [], "metaData": {"total": 0}})
    result = run_tool(server.set_lp_execution_timeouts, 999999,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 100}])
    assert "is not a liquidity provider of this client" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


def test_set_timeout_refuses_a_name_the_write_cannot_take(cloud, run_tool):
    timeout_reads(cloud, (13000, {"A_VERY_LONG_NAME_X": 13000}))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "A_VERY_LONG_NAME_X", "executionTimeout": 100}])
    assert "longer than 15 characters" in result["error"]
    assert ("PUT", TIMEOUTS) not in paths(cloud)


def test_set_timeout_passes_on_a_failed_item(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 13000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(
        ("EURUSD_x", "Failed", "Value cannot be null. (Parameter 'tradeSession')")))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}])
    assert result["ok"] is False
    assert result["failed"] == [{"coreSymbol": "EURUSD_x", "holds": 13000,
                                 "message": "Value cannot be null. (Parameter 'tradeSession')"}]


def test_a_failed_13000_says_why_and_another_value_does_not(cloud, run_tool):
    # 13 000 ms + 2 s is the bridges' default: the Cloud reads each bridge's configuration
    # to remove the parameter, and an Offline one fails the item.
    timeout_reads(cloud, (14000, {"EURUSD_x": 9000, "GBPUSD_x": 9000}),
                  (14000, {"EURUSD_x": 9000, "GBPUSD_x": 9000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(
        ("EURUSD_x", "Failed", "Unable to get gateway configuration"),
        ("GBPUSD_x", "Failed", "Unable to get gateway configuration")))
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 13000},
                       {"coreSymbol": "GBPUSD_x", "executionTimeout": 16000}])
    by_symbol = {item["coreSymbol"]: item for item in result["failed"]}
    assert "Offline (get_bridge_statuses)" in by_symbol["EURUSD_x"]["hint"]
    assert "hint" not in by_symbol["GBPUSD_x"]


def test_set_timeout_reports_a_refused_request(cloud, run_tool):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 13000}))
    cloud.on("PUT", TIMEOUTS, status=400, json_body={"title": "One or more validation errors"})
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}])
    assert result["put"]["error"] == "HTTP 400: One or more validation errors"
    assert result["failed"][0]["message"] == "HTTP 400: One or more validation errors"


def test_set_timeout_without_an_answer_says_not_to_repeat(cloud, run_tool, no_answer):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 9000}))
    calls = no_answer("_put_status")
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}])
    assert calls[0][1] == {"timeout": 300.0}   # every item visits the pools and bridges too
    assert result["put"]["httpStatus"] is None and "do NOT repeat" in result["put"]["error"]
    assert result["updated"] == [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}]


# --- update_lp_session_parameters ------------------------------------------------------

QUOTES = [("MarketDepth", "Integer", "3"), ("ResetSequenceNumber", "Boolean", "True"),
          ("SenderCompID", "String", "acme_q1"), ("TargetCompID", "String", "BROKER"),
          ("UserPassword", "Password", None)]


def session_reads(cloud, *states, sessions=SESSIONS):
    """Queue fix-session/maker, then an export of the session per state."""
    cloud.on("POST", MAKERS, json_body=makers(*sessions))
    for state in states:
        cloud.on("POST", SESSION_EXPORT, json_body=SESSION_LINK)
        cloud.on("GET", SESSION_PATH, content=xlsx(SESSION_HEADER, state))


def with_value(state, name, value):
    return [(n, t, value if n == name else v) for n, t, v in state]


def session_answer(*rows, errors=()):
    """The session import's answer: a (name, type, value, status, message) per row."""
    items = [{"resource": {"name": n, "type": t, "value": v}, "status": s, "message": m}
             for n, t, v, s, m in rows]
    items += [{"resource": None, "status": "Failed", "message": text} for text in errors]
    return {"items": items, "metaData": {"total": len(items)}}


def test_session_update_uploads_the_changed_parameter_only(cloud, run_tool):
    session_reads(cloud, QUOTES, with_value(QUOTES, "MarketDepth", "5"))
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("MarketDepth", "Integer", "5", "Success", None)))
    result = run_tool(server.update_lp_session_parameters, LP, "acme-quotes", [
        {"name": "marketdepth", "value": 5}, {"name": "ResetSequenceNumber", "value": True}])
    assert paths(cloud) == [("POST", MAKERS), ("POST", SESSION_EXPORT), ("GET", SESSION_PATH),
                            ("POST", SESSION_IMPORT), ("POST", SESSION_EXPORT),
                            ("GET", SESSION_PATH)]
    assert body(cloud, 1) == {"liquidityProviderId": LP, "sessionName": "ACME-QUOTES"}
    rows, dims, fields = upload(cloud, SESSION_IMPORT)
    assert rows == [SESSION_HEADER, ["MarketDepth", "Integer", "5"]]
    assert dims == (1, "A1:C2")
    assert fields == {"liquidityProviderId": str(LP), "sessionName": "ACME-QUOTES"}
    assert result["ok"] is True and result["session"] == "ACME-QUOTES"
    assert result["updated"] == [{"name": "MarketDepth", "changed": ["3", "5"]}]
    assert result["unchanged"] == ["ResetSequenceNumber"]
    assert "next start" in result["note"] and "did not restart" in result["note"]


def test_session_update_refuses_a_session_the_lp_does_not_have(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTE",
                      [{"name": "MarketDepth", "value": 5}])
    assert "would create one under that name" in result["error"]
    assert result["sessions"] == ["ACME-QUOTES", "ACME-TRADES"]
    assert paths(cloud) == [("POST", MAKERS)]


def test_session_update_refuses_an_lp_that_is_not_the_clients(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body={"items": [], "metaData": {"total": 0}})
    result = run_tool(server.update_lp_session_parameters, 999999, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert "is not a liquidity provider of this client" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


@pytest.mark.parametrize("parameters, words", [
    ([], "parameters is empty"),
    ([{"value": 5}], "name is missing"),
    ([{"name": "MarketDepth"}], "value is missing"),
    ([{"name": "MarketDepth", "value": 5, "kind": "Integer"}], "unknown key(s) ['kind']"),
    ([{"name": "UserPassword", "value": "s3cret"}], "does not change passwords"),
    ([{"name": "Login", "value": "s3cret", "type": "password"}], "does not change passwords"),
    ([{"name": "STALE_ORDER_TIMEOUT", "value": 9000}], "set_lp_execution_timeouts"),
    ([{"name": "EURUSD_STALE_ORDER_TIMEOUT", "value": 9000}], "set_lp_execution_timeouts"),
    ([{"name": "MarketDepth", "value": 5}, {"name": "marketDepth", "value": 6}], "more than once"),
])
def test_session_update_refuses_before_any_request(cloud, run_tool, parameters, words):
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES", parameters)
    assert words in result["error"]
    assert cloud.requests == []


def test_session_update_never_touches_a_password_parameter(cloud, run_tool):
    # a parameter of type Password under any name: refused once the export shows its type
    session_reads(cloud, QUOTES + [("Secret", "Password", None)])
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "Secret", "value": "s3cret"}])
    assert "does not change passwords" in result["error"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)
    assert "s3cret" not in json.dumps(result)


@pytest.mark.parametrize("parameter, words", [
    ({"name": "ResetSequenceNumber", "value": "yes"}, "is not True or False"),
    ({"name": "MarketDepth", "value": "1.5"}, "is not a whole number"),
    ({"name": "MarketDepth", "value": 2 ** 63}, "out of the range"),
    ({"name": "SenderCompID", "value": "  "}, "the value is empty"),
    ({"name": "SenderCompID", "value": "a\tb"}, "line break or a tab"),
    ({"name": "SenderCompID", "value": "x" * 65}, "longer than 64 characters"),
    ({"name": "SenderCompID", "value": True}, "is not a String"),
    ({"name": "MarketDepth", "value": 5, "type": "String"}, "does not change a parameter's type"),
])
def test_session_update_refuses_a_value_the_import_would_refuse(cloud, run_tool, parameter, words):
    session_reads(cloud, QUOTES)
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES", [parameter])
    assert words in result["error"] and "Nothing was sent" in result["error"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)


def test_session_update_adds_a_parameter_only_with_the_flag_and_a_type(cloud, run_tool):
    # three calls read the session first; the third reads it once more after its upload
    session_reads(cloud, QUOTES, QUOTES, QUOTES, QUOTES + [("SessionQualifier", "String", "Q1")])
    refused = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                       [{"name": "SessionQualifier", "value": "Q1"}])
    assert refused["notInSession"] == ["SessionQualifier"]
    assert "cannot be removed" in refused["error"]
    no_type = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                       [{"name": "SessionQualifier", "value": "Q1"}], allow_new=True)
    assert "needs a type" in no_type["error"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("SessionQualifier", "String", "Q1", "Success", None)))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "SessionQualifier", "value": "Q1", "type": "string"}],
                      allow_new=True)
    assert upload(cloud, SESSION_IMPORT)[0][1] == ["SessionQualifier", "String", "Q1"]
    assert result["updated"] == [{"name": "SessionQualifier", "changed": [None, "Q1"]}]


def test_session_update_writes_the_value_as_the_import_reads_it(cloud, run_tool):
    session_reads(cloud, QUOTES)
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES", [
        {"name": "ResetSequenceNumber", "value": False}, {"name": "MarketDepth", "value": "7"},
        {"name": "TargetCompID", "value": " BROKER2 "}], dry_run=True)
    assert result["plan"] == [
        {"name": "ResetSequenceNumber", "type": "Boolean", "changed": ["True", "False"]},
        {"name": "MarketDepth", "type": "Integer", "changed": ["3", "7"]},
        {"name": "TargetCompID", "type": "String", "changed": ["BROKER", "BROKER2"]}]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)


def test_session_update_reads_true_and_3_as_the_values_held(cloud, run_tool):
    session_reads(cloud, QUOTES)
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES", [
        {"name": "ResetSequenceNumber", "value": "true"}, {"name": "MarketDepth", "value": 3}])
    assert result["updated"] == [] and result["unchanged"] == ["ResetSequenceNumber", "MarketDepth"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)


def test_session_update_refuses_when_the_export_is_empty(cloud, run_tool):
    session_reads(cloud, [])
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert "holds no parameter" in result["error"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)


def test_session_update_lists_a_row_the_lp_did_not_take(cloud, run_tool):
    session_reads(cloud, QUOTES, QUOTES)
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("MarketDepth", "Integer", "5", "Success", None)))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert result["ok"] is False and result["updated"] == []
    assert "row was not taken" in result["failed"][0]["message"]


def test_session_update_passes_on_the_cloud_messages_without_the_values(cloud, run_tool):
    session_reads(cloud, QUOTES, QUOTES)
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("SenderCompID", "String", "ECHOED-VALUE", "Failed", "The value must not exceed 64"),
        errors=["Unable to update session parameters. Error: timeout"]))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "SenderCompID", "value": "acme_q2"}])
    assert result["failed"] == [{"name": "SenderCompID", "message": "The value must not exceed 64"}]
    assert result["import"]["error"] == "Unable to update session parameters. Error: timeout"
    assert "ECHOED-VALUE" not in json.dumps(result)


def test_session_update_names_changes_it_did_not_make(cloud, run_tool):
    after = with_value(with_value(QUOTES, "MarketDepth", "5"), "TargetCompID", "OTHER")
    session_reads(cloud, QUOTES, after)
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("MarketDepth", "Integer", "5", "Success", None)))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert result["otherChanges"] == ["TargetCompID"]


def test_session_update_without_an_answer_reads_the_session_again(cloud, run_tool, no_answer):
    session_reads(cloud, QUOTES, with_value(QUOTES, "MarketDepth", "5"))
    calls = no_answer("_post_file")
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert calls[0][1] == {"timeout": 60.0}
    assert result["import"]["httpStatus"] is None
    assert result["updated"] == [{"name": "MarketDepth", "changed": ["3", "5"]}]


def test_session_update_compares_values_as_the_type_reads_them(cloud, run_tool):
    # the liquidity manager keeps every value as text: "true" is True, "0.50" is 0.5, "05" is 5
    held = QUOTES + [("Lowercase", "Boolean", "true"), ("Tolerance", "Double", "0.50"),
                     ("Retries", "Integer", "05")]
    session_reads(cloud, held)
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES", [
        {"name": "Lowercase", "value": True}, {"name": "Tolerance", "value": 0.5},
        {"name": "Retries", "value": 5}])
    assert result["unchanged"] == ["Lowercase", "Tolerance", "Retries"]
    assert ("POST", SESSION_IMPORT) not in paths(cloud)


def test_session_update_says_so_when_the_session_cannot_be_read_back(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", SESSION_EXPORT, json_body=SESSION_LINK)
    cloud.on("POST", SESSION_EXPORT, status=403, json_body={"detail": "No access"})
    cloud.on("GET", SESSION_PATH, content=xlsx(SESSION_HEADER, QUOTES))
    cloud.on("POST", SESSION_IMPORT, json_body=session_answer(
        ("MarketDepth", "Integer", "5", "Success", None)))
    result = run_tool(server.update_lp_session_parameters, LP, "ACME-QUOTES",
                      [{"name": "MarketDepth", "value": 5}])
    assert result["ok"] is False and "could not be read back" in result["readBack"]
    assert "next start" in result["note"]
    assert ("POST", SESSION_IMPORT) in paths(cloud)


def test_set_timeout_waits_longer_for_the_write_than_for_a_read(cloud, run_tool, timeouts):
    timeout_reads(cloud, (13000, {"EURUSD_x": 13000}), (13000, {"EURUSD_x": 9000}))
    cloud.on("PUT", TIMEOUTS, status=202, json_body=put_answer(("EURUSD_x", "Success", None)))
    run_tool(server.set_lp_execution_timeouts, LP,
             [{"coreSymbol": "EURUSD_x", "executionTimeout": 9000}])
    assert timeouts == [30.0, 30.0, 300.0, 30.0]
