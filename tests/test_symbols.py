"""Core symbols through the Excel round trip: export_symbols, create_symbols,
update_symbols, delete_symbols, import_symbols.

The import acts on the rows of the file only, overwrites every field of an existing symbol and
answers 200 whatever happened, so a write tool reads the catalogue (symbol/search), uploads a
sheet it builds itself (symbol/import) and reads the catalogue again. A test queues the
catalogue before and after, and looks at the sheet that went out.
"""

import asyncio
import io
import json
import warnings

import httpx
import openpyxl
import pytest

import server

CFG = "/api/v1/config/"
SEARCH = CFG + "symbol/search"
USAGE = CFG + "symbol/usage"
EXPORT = CFG + "symbol/export"
IMPORT = CFG + "symbol/import"
SIGNED = "https://storage.example.test/bucket/symbols.xlsx?X-Goog-Signature=abc"
SIGNED_PATH = "/bucket/symbols.xlsx"
LINK = {"originalFileName": "Client_SymbolSettings_Export.xlsx", "contentType": "XLSX",
        "signedUrl": SIGNED}
HEADER = ["Type", "Name", "Margin currency", "Profit currency", "Decimal places",
          "Contract size", "Initial margin", "Tick size", "Tick value", "Description",
          "Mark as deleted"]


def sym(name, symbol_id=1, **fields):
    """A catalogue row as symbol/search returns it."""
    row = {"symbolId": symbol_id, "name": name, "type": "Forex", "marginCurrency": "EUR",
           "profitCurrency": "USD", "decimalPlaces": 5, "contractSize": 100000,
           "initialMargin": 0, "tickSize": 0, "tickValue": 0, "description": None}
    row.update(fields)
    return row


EURUSD = sym("EURUSD", 11, description="Euro")
GBPUSD = sym("GBPUSD", 12, marginCurrency="GBP")
OIL = sym("OIL", 13, type="CommodityCfd", marginCurrency="USD", decimalPlaces=2,
          contractSize=1000, initialMargin=10, tickSize=0.01, tickValue=10)
NEW_FX = {"name": "NEWFX", "type": "Forex", "marginCurrency": "AUD", "profitCurrency": "NZD",
          "decimalPlaces": 5, "contractSize": 100000}
NEW_CMD = {"name": "NEWCMD", "type": "CommodityCfd", "marginCurrency": "USD",
           "profitCurrency": "USD", "decimalPlaces": 2, "contractSize": 1000,
           "initialMargin": 10, "tickSize": 0.01, "tickValue": 10, "description": "Test oil"}


def stored(new, symbol_id=99):
    """The catalogue row a create row turns into."""
    return sym(new["name"], symbol_id, **{k: v for k, v in new.items() if k != "name"})


def catalogue(cloud, *states):
    """Queue the catalogue reads: one answer per state, the last one repeats."""
    for rows in states:
        cloud.on("POST", SEARCH, json_body={"items": list(rows),
                                            "metaData": {"total": len(rows), "hasMore": False}})


def answer(*rows, errors=()):
    """The import's answer: a (name, status, message) per sheet row, then the items
    without `resource` - the refusal of the whole file or a failed save."""
    items = [{"resource": {"importedRowId": i + 2, "displayMessages": [], "coreSymbol": name},
              "status": status, "message": message}
             for i, (name, status, message) in enumerate(rows)]
    items += [{"resource": None, "status": "Failed", "message": text} for text in errors]
    failed = sum(1 for item in items if item["status"] == "Failed")
    return {"items": items,
            "metaData": {"total": len(items), "success": len(items) - failed, "failed": failed}}


def ok(*names, verb="Created"):
    return answer(*[(name, "Success", f"{verb} the symbol '{name}'.") for name in names])


def used(*rows):
    return {"items": [{"type": kind, "componentName": component, "symbolName": name}
                      for name, component, kind in rows]}


def paths(cloud):
    return [(r.method, r.url.path) for r in cloud.requests]


def body(cloud, index):
    """The JSON body of request number `index` (cloud.calls cannot parse an upload)."""
    return json.loads(cloud.requests[index].content)


def imports(cloud):
    return [r for r in cloud.requests if r.url.path == IMPORT]


def sheet_sent(cloud):
    """The rows of the workbook in the last import request, and the workbook itself."""
    request = imports(cloud)[-1]
    boundary = request.headers["content-type"].split("boundary=")[1].encode()
    part = next(p for p in request.content.split(b"--" + boundary) if b'name="file"' in p)
    workbook = openpyxl.load_workbook(io.BytesIO(part.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")))
    return [list(r) for r in workbook.worksheets[0].iter_rows(values_only=True)], workbook


def xlsx(rows, header=HEADER, first_row=1, hidden_sheet=False):
    """An .xlsx with a header and rows, as bytes. hidden_sheet adds the second sheet an
    export carries (the list behind the Type column)."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Symbols"
    if hidden_sheet:
        workbook.create_sheet("Hidden_1").append(["Forex", None, 0])
    for _ in range(first_row - 1):
        sheet.append([])
    if header is not None:
        sheet.append(header)
    for row in rows:
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def cells(row, deleted=False):
    """A catalogue row as the export writes it."""
    return [server._SYMBOL_TYPES[row["type"]], row["name"], row["marginCurrency"],
            row["profitCurrency"], row["decimalPlaces"], row["contractSize"],
            row["initialMargin"], row["tickSize"], row["tickValue"], row["description"], deleted]


def write(tmp_path, rows, **kwargs):
    target = tmp_path / "edited.xlsx"
    target.write_bytes(xlsx(rows, **kwargs))
    return str(target)


# --- export_symbols ---------------------------------------------------------------------

def test_export_sends_no_filter_and_no_paging_by_default(cloud, run_tool):
    cloud.on("POST", EXPORT, json_body=LINK)
    assert run_tool(server.export_symbols) == LINK
    # take / skip are not in the query's contract: the export is always the whole match
    assert cloud.calls == [("POST", EXPORT, {})]


def test_export_sends_the_filters_under_the_contract_names(cloud, run_tool):
    cloud.on("POST", EXPORT, json_body=LINK)
    run_tool(server.export_symbols, search_term="EUR", types=["precious metals", "CommodityCfd"])
    run_tool(server.export_symbols, search_term="EUR", name_only=True)
    assert [c[2] for c in cloud.calls] == [
        {"searchTerm": "EUR", "types": ["Metals", "CommodityCfd"]}, {"nameFilter": "EUR"}]


def test_export_refuses_an_unknown_type_before_sending(cloud, run_tool):
    result = run_tool(server.export_symbols, types=["Futures"])
    assert "Futures" in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_export_saves_the_file_and_counts_the_symbols(cloud, run_tool, tmp_path):
    content = xlsx([cells(EURUSD), cells(OIL)])
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, content=content)
    target = tmp_path / "symbols.xlsx"
    result = run_tool(server.export_symbols, save_to=str(target))
    assert target.read_bytes() == content
    assert result["savedTo"] == str(target) and result["savedBytes"] == len(content)
    assert result["symbolCount"] == 2 and "warning" not in result
    # the PAT does not travel with the signed link
    assert "authorization" not in cloud.requests[-1].headers


def test_export_warns_when_the_sheet_holds_the_header_only(cloud, run_tool, tmp_path):
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, content=xlsx([]))
    result = run_tool(server.export_symbols, save_to=str(tmp_path / "s.xlsx"), search_term="ZZZ")
    assert result["symbolCount"] == 0
    assert "failed to read the catalogue" in result["warning"]


# --- create_symbols ---------------------------------------------------------------------

def test_create_uploads_only_the_new_symbols_and_reads_them_back(cloud, run_tool):
    catalogue(cloud, [EURUSD], [EURUSD, stored(NEW_FX), stored(NEW_CMD)])
    cloud.on("POST", IMPORT, json_body=ok("NEWFX", "NEWCMD"))
    result = run_tool(server.create_symbols, [NEW_FX, NEW_CMD])
    assert paths(cloud) == [("POST", SEARCH), ("POST", IMPORT), ("POST", SEARCH)]
    rows, workbook = sheet_sent(cloud)
    assert rows == [
        HEADER,
        ["Forex", "NEWFX", "AUD", "NZD", 5, 100000, None, None, None, None, False],
        ["Commodity CFD", "NEWCMD", "USD", "USD", 2, 1000, 10, 0.01, 10, "Test oil", False],
    ]
    # the import reads the first sheet and counts its rows from the used range
    assert len(workbook.worksheets) == 1 and workbook.worksheets[0].dimensions == "A1:K3"
    assert result == {
        "ok": True, "created": ["NEWFX", "NEWCMD"], "failed": [],
        "catalogue": {"before": 1, "after": 3},
        "import": {"httpStatus": 200, "rowsSent": 2, "rowsAnswered": 2},
    }


def test_create_reads_the_whole_catalogue_page_by_page(cloud, run_tool):
    page = [sym(f"S{i}", i) for i in range(1000)]
    cloud.on("POST", SEARCH, json_body={"items": page, "metaData": {}})
    cloud.on("POST", SEARCH, json_body={"items": [EURUSD], "metaData": {}})
    result = run_tool(server.create_symbols, [dict(NEW_FX, name="eurusd")])
    # the existing name sat on the second page
    assert result["alreadyExist"] == ["EURUSD"]
    assert [c[2] for c in cloud.calls] == [{"skip": 0, "take": 1000}, {"skip": 1000, "take": 1000}]


def test_a_catalogue_the_search_cannot_page_stops_the_write(cloud):
    cloud.on("POST", SEARCH, json_body={"items": [sym(f"S{i}", i) for i in range(1000)],
                                        "metaData": {}})
    with pytest.raises(RuntimeError, match="cannot be read in full"):
        asyncio.run(server.create_symbols([NEW_FX]))
    assert len(cloud.requests) == 10 and imports(cloud) == []


def test_create_refuses_a_name_that_exists_in_any_letter_case(cloud, run_tool):
    catalogue(cloud, [EURUSD, GBPUSD])
    result = run_tool(server.create_symbols, [NEW_FX, dict(NEW_FX, name="EurUsd")])
    # the Cloud finds the row's symbol without regard to case and would overwrite it
    assert result["alreadyExist"] == ["EURUSD"] and "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", SEARCH)]


@pytest.mark.parametrize("change, said", [
    ({"symbolId": 5}, "unknown key(s) ['symbolId']"),
    ({"markAsDeleted": True}, "unknown key(s) ['markAsDeleted']"),
    ({"type": "Futures"}, "type 'Futures' is not one of"),
    ({"type": None}, "type None is not one of"),
    ({"name": "SIXTEEN_CHARS_AB"}, "longer than 15 characters"),
    ({"name": " NEWFX"}, "has spaces around it"),
    ({"name": ""}, "is empty"),
    ({"marginCurrency": "USDT"}, "marginCurrency 'USDT' must be 3 characters"),
    ({"profitCurrency": None}, "profitCurrency None must be 3 characters"),
    ({"decimalPlaces": 13}, "decimalPlaces 13 must be a whole number from 0 to 12"),
    ({"decimalPlaces": 2.5}, "decimalPlaces 2.5 must be"),
    ({"decimalPlaces": True}, "decimalPlaces True must be"),
    ({"decimalPlaces": None}, "decimalPlaces None must be"),
    ({"contractSize": 0}, "contractSize must be greater than 0"),
    ({"contractSize": None}, "contractSize must be greater than 0"),
    ({"contractSize": -1}, "contractSize -1 must be 0 or more"),
    ({"contractSize": "lots"}, "contractSize 'lots' is not a number"),
    ({"tickValue": True}, "tickValue True is not a number"),
    ({"initialMargin": 5}, "initialMargin cannot be set for type Forex"),
    ({"tickSize": 0.1, "tickValue": 1}, "tickSize and tickValue cannot be set for type Forex"),
    ({"type": "StockIndexCfd", "initialMargin": 5},
     "initialMargin cannot be set for type StockIndexCfd"),
    ({"description": "x" * 513}, "description is longer than 512 characters"),
])
def test_create_refuses_a_row_the_cloud_would_refuse_or_store_differently(cloud, run_tool,
                                                                         change, said):
    result = run_tool(server.create_symbols, [NEW_CMD, dict(NEW_FX, **change)])
    assert result["error"].startswith("symbols[1]: ") and said in result["error"]
    assert "Nothing was sent" in result["error"] and cloud.requests == []


def test_create_keeps_the_fields_a_type_does_keep(cloud, run_tool):
    index = dict(NEW_FX, name="NEWIDX", type="Stock index CFD", tickSize="0,01", tickValue=0.5)
    catalogue(cloud, [], [stored(dict(index, type="StockIndexCfd", tickSize=0.01))])
    cloud.on("POST", IMPORT, json_body=ok("NEWIDX"))
    assert run_tool(server.create_symbols, [index])["created"] == ["NEWIDX"]
    # the label goes out whatever spelling came in; a decimal comma is a number
    assert sheet_sent(cloud)[0][1] == ["Stock index CFD", "NEWIDX", "AUD", "NZD", 5, 100000,
                                       None, 0.01, 0.5, None, False]


def test_create_refuses_a_name_listed_twice_and_an_empty_or_oversized_list(cloud, run_tool):
    twice = run_tool(server.create_symbols, [NEW_FX, dict(NEW_FX, name="NewFx")])
    assert "['NewFx'] listed more than once" in twice["error"]
    assert "empty" in run_tool(server.create_symbols, [])["error"]
    many = run_tool(server.create_symbols, [dict(NEW_FX, name=f"N{i}") for i in range(1001)])
    assert "1001 symbols in one call; the limit is 1000" in many["error"]
    assert cloud.requests == []


def test_create_reports_the_row_the_cloud_refused(cloud, run_tool):
    catalogue(cloud, [EURUSD], [EURUSD, stored(NEW_FX)])
    cloud.on("POST", IMPORT, json_body=answer(
        ("NEWFX", "Success", "Created the symbol 'NEWFX'."),
        ("NEWCMD", "Failed", "Tick size must be greater than 0.")))
    result = run_tool(server.create_symbols, [NEW_FX, NEW_CMD])
    assert result["ok"] is False and result["created"] == ["NEWFX"]
    assert result["failed"] == [{"name": "NEWCMD", "action": "create",
                                 "message": "Tick size must be greater than 0."}]


def test_create_reports_a_file_the_cloud_refused_as_a_whole(cloud, run_tool):
    catalogue(cloud, [EURUSD], [EURUSD])
    refusal = "The following matching engines are not active: Main"
    cloud.on("POST", IMPORT, json_body=answer(errors=[refusal]))
    result = run_tool(server.create_symbols, [NEW_FX])
    assert result["ok"] is False and result["created"] == []
    assert result["failed"] == [{"name": "NEWFX", "action": "create", "message": refusal}]
    assert result["import"] == {"httpStatus": 200, "rowsSent": 1, "rowsAnswered": 0,
                                "error": refusal}


def test_create_does_not_take_success_for_done_when_the_save_failed(cloud, run_tool):
    # every row is marked Success before the one save; when it fails the rows stay so
    catalogue(cloud, [EURUSD], [EURUSD])
    save = "Unable to update symbol settings. Error: value too long"
    cloud.on("POST", IMPORT, json_body=answer(
        ("NEWFX", "Success", "Created the symbol 'NEWFX'."), errors=[save]))
    result = run_tool(server.create_symbols, [NEW_FX])
    assert result["ok"] is False and result["created"] == []
    assert result["failed"] == [{"name": "NEWFX", "action": "create", "message": save}]


def test_create_notices_a_row_the_import_passed_over(cloud, run_tool):
    # no item for the second row and no error: the symbol is simply not there
    catalogue(cloud, [], [stored(NEW_FX)])
    cloud.on("POST", IMPORT, json_body=ok("NEWFX"))
    result = run_tool(server.create_symbols, [NEW_FX, NEW_CMD])
    assert result["created"] == ["NEWFX"] and result["ok"] is False
    assert result["failed"] == [{"name": "NEWCMD", "action": "create",
                                 "message": "not in the catalogue after the import"}]
    assert result["import"]["rowsSent"] == 2 and result["import"]["rowsAnswered"] == 1


def test_create_compares_what_is_stored_with_what_was_sent(cloud, run_tool):
    catalogue(cloud, [], [stored(dict(NEW_CMD, tickValue=1))])
    cloud.on("POST", IMPORT, json_body=ok("NEWCMD"))
    result = run_tool(server.create_symbols, [NEW_CMD])
    assert result["ok"] is False and result["created"] == []
    assert result["failed"] == [{
        "name": "NEWCMD", "action": "create",
        "message": "the catalogue holds other values than were sent",
        "differs": {"tickValue": [1, 10.0]}}]


def test_create_reads_the_catalogue_even_when_the_import_does_not_answer(cloud, run_tool,
                                                                       monkeypatch):
    catalogue(cloud, [], [stored(NEW_FX)])

    async def no_answer(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_post_file", no_answer)
    result = run_tool(server.create_symbols, [NEW_FX])
    assert result["created"] == ["NEWFX"] and result["ok"] is True
    assert result["import"]["httpStatus"] is None
    assert "no answer from the Cloud (ReadTimeout)" in result["import"]["error"]


def test_create_returns_an_http_error_of_the_import(cloud, run_tool):
    catalogue(cloud, [], [])
    cloud.on("POST", IMPORT, status=403, json_body={
        "title": "Access denied", "status": 403,
        "detail": "User doesn't have required permission 'SymbolEdit'"})
    result = run_tool(server.create_symbols, [NEW_FX])
    assert result["ok"] is False and result["import"]["httpStatus"] == 403
    assert "HTTP 403: User doesn't have required permission 'SymbolEdit'" in result["import"]["error"]
    assert result["failed"][0]["message"] == result["import"]["error"]


def test_the_import_is_given_three_minutes(cloud, run_tool, monkeypatch):
    catalogue(cloud, [], [stored(NEW_FX)])
    cloud.on("POST", IMPORT, json_body=ok("NEWFX"))
    patched, timeouts = server.httpx.AsyncClient, []

    def client(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return patched(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    run_tool(server.create_symbols, [NEW_FX])
    assert timeouts == [30.0, 180.0, 30.0]


def test_changes_this_call_did_not_make_are_reported(cloud, run_tool):
    catalogue(cloud, [EURUSD, GBPUSD, OIL],
              [dict(EURUSD, contractSize=1), stored(NEW_FX), sym("ALIEN", 70)])
    cloud.on("POST", IMPORT, json_body=ok("NEWFX"))
    result = run_tool(server.create_symbols, [NEW_FX])
    assert result["created"] == ["NEWFX"]
    assert result["catalogue"] == {"before": 3, "after": 3, "otherChanges": {
        "appeared": ["ALIEN"], "disappeared": ["GBPUSD", "OIL"], "changed": ["EURUSD"]}}


# --- update_symbols ---------------------------------------------------------------------

def test_update_sends_the_whole_row_with_only_the_named_fields_changed(cloud, run_tool):
    after = dict(OIL, tickSize=0.05, description="Crude")
    catalogue(cloud, [EURUSD, OIL], [EURUSD, after])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok("OIL", verb="Updated"))
    result = run_tool(server.update_symbols,
                      [{"name": "oil", "symbolId": 13, "tickSize": 0.05, "description": "Crude"}])
    assert paths(cloud) == [("POST", SEARCH), ("POST", USAGE), ("POST", IMPORT), ("POST", SEARCH)]
    # every field of the row is what the symbol holds, but for the two that were named;
    # the name is the stored spelling, and no other symbol is in the sheet
    assert sheet_sent(cloud)[0] == [
        HEADER, ["Commodity CFD", "OIL", "USD", "USD", 2, 1000, 10, 0.05, 10, "Crude", False]]
    assert result["ok"] is True and result["unchanged"] == [] and result["failed"] == []
    assert result["updated"] == [{"name": "OIL", "changed": {"tickSize": [0.01, 0.05],
                                                            "description": [None, "Crude"]}}]
    assert "created" not in result and "deleted" not in result


def test_update_refuses_a_name_that_does_not_exist(cloud, run_tool):
    catalogue(cloud, [EURUSD])
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "description": "x"},
                                              {"name": "EURUSD.x", "description": "x"}])
    # an import row for a new name creates a symbol
    assert result["notFound"] == ["EURUSD.x"] and "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", SEARCH)]


def test_update_sends_nothing_when_the_symbol_already_holds_the_values(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL])
    result = run_tool(server.update_symbols, [
        {"name": "EURUSD", "description": "Euro", "contractSize": 100000.0},
        {"name": "OIL", "tickValue": "10"}])
    assert result == {"ok": True, "updated": [], "unchanged": ["EURUSD", "OIL"],
                      "note": "every symbol already holds these values - nothing was sent"}
    # an untouched row would still be rewritten by the Cloud and logged as updated
    assert paths(cloud) == [("POST", SEARCH)]


def test_update_leaves_out_the_symbols_that_do_not_change(cloud, run_tool):
    catalogue(cloud, [EURUSD, GBPUSD], [EURUSD, dict(GBPUSD, description="Cable")])
    cloud.on("POST", IMPORT, json_body=ok("GBPUSD", verb="Updated"))
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "description": "Euro"},
                                              {"name": "GBPUSD", "description": "Cable"}])
    assert [row[1] for row in sheet_sent(cloud)[0][1:]] == ["GBPUSD"]
    assert result["unchanged"] == ["EURUSD"] and result["updated"][0]["name"] == "GBPUSD"


def test_update_refuses_a_symbol_in_use_unless_told(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL], [EURUSD, OIL], [dict(EURUSD, contractSize=10000), OIL])
    cloud.on("POST", USAGE, json_body=used(("EURUSD", "1000 (Main)", "MatchingEngine"),
                                           ("eurusd", "MT5_Live", "MTBridge")))
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Updated"))
    change = [{"name": "EURUSD", "contractSize": 10000}]
    refused = run_tool(server.update_symbols, change)
    assert refused["usedBy"] == {"EURUSD": ["1000 (Main) (MatchingEngine)", "MT5_Live (MTBridge)"]}
    assert "keep the copy" in refused["error"] and "Nothing was sent" in refused["error"]
    assert "allow_in_use=True" in refused["fix"]
    assert body(cloud, 1) == {"symbols": ["EURUSD"]} and imports(cloud) == []

    sent = run_tool(server.update_symbols, change, allow_in_use=True)
    assert sent["updated"] == [{"name": "EURUSD", "changed": {"contractSize": [100000, 10000.0]}}]
    assert len(imports(cloud)) == 1


def test_update_of_the_description_alone_asks_about_no_usage(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL], [dict(EURUSD, description="Euro vs dollar"), OIL])
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Updated"))
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "description": "Euro vs dollar"}])
    assert result["ok"] is True and USAGE not in [p for _, p in paths(cloud)]


def test_update_asks_usage_only_for_the_symbols_it_matters_to(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL], [dict(EURUSD, description="x"), dict(OIL, tickSize=0.5)])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", "OIL", verb="Updated"))
    run_tool(server.update_symbols, [{"name": "EURUSD", "description": "x"},
                                     {"name": "OIL", "tickSize": 0.5}])
    assert paths(cloud)[1] == ("POST", USAGE) and body(cloud, 1) == {"symbols": ["OIL"]}


def test_update_refuses_a_reset_it_was_not_asked_for(cloud, run_tool):
    # stored through the portal's form: a Forex symbol with an initial margin. Any
    # import of the symbol resets it, because the import keeps it for a Commodity CFD only
    odd = sym("ODDFX", 20, initialMargin=5)
    catalogue(cloud, [odd], [odd], [dict(odd, initialMargin=0, description="x")])
    cloud.on("POST", IMPORT, json_body=ok("ODDFX", verb="Updated"))
    refused = run_tool(server.update_symbols, [{"name": "ODDFX", "description": "x"}])
    assert refused["wouldAlsoChange"] == {"initialMargin": [5, 0.0]}
    assert "would also reset initialMargin to 0" in refused["error"]
    assert paths(cloud) == [("POST", SEARCH)]

    cloud.on("POST", USAGE, json_body=used())
    named = run_tool(server.update_symbols,
                     [{"name": "ODDFX", "description": "x", "initialMargin": 0}])
    assert named["updated"] == [{"name": "ODDFX", "changed": {
        "initialMargin": [5, 0.0], "description": [None, "x"]}}]


def test_update_refuses_a_change_of_type_that_drops_values_unnamed(cloud, run_tool):
    catalogue(cloud, [OIL])
    refused = run_tool(server.update_symbols, [{"name": "OIL", "type": "Forex"}])
    assert sorted(refused["wouldAlsoChange"]) == ["initialMargin", "tickSize", "tickValue"]
    assert paths(cloud) == [("POST", SEARCH)]


@pytest.mark.parametrize("change, said", [
    ({"name": "EURUSD", "tickSize": 0.1}, "tickSize cannot be set for type Forex"),
    ({"name": "EURUSD", "symbolId": 12, "description": "x"},
     "symbolId 12 is not the id of this symbol (11)"),
    ({"name": "EURUSD", "contractSize": 0}, "contractSize must be greater than 0"),
    ({"name": "EURUSD", "decimalPlaces": 20}, "decimalPlaces 20 must be"),
    ({"name": "EURUSD", "marginCurrency": "EU"}, "marginCurrency 'EU' must be 3 characters"),
])
def test_update_refuses_a_change_it_cannot_make(cloud, run_tool, change, said):
    catalogue(cloud, [EURUSD])
    result = run_tool(server.update_symbols, [change])
    assert said in result["error"] and "(EURUSD)" in result["error"]
    assert "Nothing was sent" in result["error"] and paths(cloud) == [("POST", SEARCH)]


@pytest.mark.parametrize("changes, said", [
    ([{"name": "EURUSD", "markAsDeleted": True}], "unknown key(s) ['markAsDeleted']"),
    ([{"name": "EURUSD"}], "no field to change"),
    ([{"name": "EURUSD", "symbolId": 11}], "no field to change"),
    ([{"description": "x"}], "name is missing"),
    ([{"name": "EURUSD", "description": "a"}, {"name": "eurusd", "description": "b"}],
     "['eurusd'] listed more than once"),
    ([], "changes is empty"),
])
def test_update_refuses_a_malformed_call_before_reading(cloud, run_tool, changes, said):
    result = run_tool(server.update_symbols, changes)
    assert said in result["error"] and cloud.requests == []


def test_update_cannot_change_a_symbol_whose_name_the_import_does_not_take(cloud, run_tool):
    long_name = sym("A_NAME_OF_TWENTY_CHR", 30)
    catalogue(cloud, [long_name])
    changed = run_tool(server.update_symbols, [{"name": long_name["name"], "description": "x"}])
    assert "longer than 15 characters" in changed["error"] and paths(cloud) == [("POST", SEARCH)]
    # nothing to send is still nothing to refuse
    same = run_tool(server.update_symbols, [{"name": long_name["name"], "contractSize": 100000}])
    assert same["unchanged"] == [long_name["name"]]


def test_update_reports_the_row_the_cloud_refused(cloud, run_tool):
    catalogue(cloud, [EURUSD], [EURUSD])
    cloud.on("POST", USAGE, json_body=used())
    refusal = ("Symbol 'EURUSD' is already used in the matching engines: Main and decimal "
               "places cannot be changed.")
    cloud.on("POST", IMPORT, json_body=answer(("EURUSD", "Failed", refusal)))
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "decimalPlaces": 4}])
    assert result["ok"] is False and result["updated"] == []
    assert result["failed"] == [{"name": "EURUSD", "action": "update", "message": refusal,
                                 "differs": {"decimalPlaces": [5, 4]}}]


def test_update_takes_the_backup_before_it_writes(cloud, run_tool, tmp_path):
    catalogue(cloud, [EURUSD, OIL], [dict(EURUSD, description="x"), OIL])
    backup = xlsx([cells(EURUSD), cells(OIL)])
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, content=backup)
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Updated"))
    target = tmp_path / "before.xlsx"
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "description": "x"}],
                      backup_to=str(target))
    assert paths(cloud) == [("POST", SEARCH), ("POST", EXPORT), ("GET", SIGNED_PATH),
                            ("POST", IMPORT), ("POST", SEARCH)]
    assert body(cloud, 1) == {} and target.read_bytes() == backup
    assert result["backup"] == {"savedTo": str(target), "savedBytes": len(backup), "symbolCount": 2}
    assert result["ok"] is True


def test_a_backup_that_is_not_the_catalogue_stops_the_write(cloud, run_tool, tmp_path):
    # the export answers a header-only sheet when its own read fails
    catalogue(cloud, [EURUSD, OIL])
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, content=xlsx([]))
    cloud.on("POST", USAGE, json_body=used())
    for tool, args in ((server.update_symbols, [[{"name": "EURUSD", "description": "x"}]]),
                       (server.delete_symbols, [["EURUSD"]])):
        result = run_tool(tool, *args, backup_to=str(tmp_path / f"b-{tool.__name__}.xlsx"))
        assert "the export holds 0 symbols, the catalogue 2" in result["error"]
        assert "Nothing was sent" in result["error"]
    assert imports(cloud) == []


def test_a_backup_that_cannot_be_downloaded_stops_the_write(cloud, run_tool, tmp_path):
    catalogue(cloud, [EURUSD])
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, status=403, text="expired")
    result = run_tool(server.update_symbols, [{"name": "EURUSD", "description": "x"}],
                      backup_to=str(tmp_path / "b.xlsx"))
    assert "download failed: HTTP 403" in result["error"] and imports(cloud) == []


# --- delete_symbols ---------------------------------------------------------------------

def test_delete_marks_the_rows_and_lists_what_is_gone(cloud, run_tool):
    catalogue(cloud, [EURUSD, GBPUSD, OIL], [GBPUSD])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", "OIL", verb="Deleted"))
    result = run_tool(server.delete_symbols, ["eurusd", "OIL", "EURUSD"])
    assert paths(cloud) == [("POST", SEARCH), ("POST", USAGE), ("POST", IMPORT), ("POST", SEARCH)]
    assert body(cloud, 1) == {"symbols": ["EURUSD", "OIL"]}
    assert sheet_sent(cloud)[0] == [
        HEADER,
        ["Forex", "EURUSD", "EUR", "USD", 5, 100000, None, None, None, "Euro", True],
        ["Commodity CFD", "OIL", "USD", "USD", 2, 1000, 10, 0.01, 10, None, True]]
    assert result == {"ok": True, "deleted": ["EURUSD", "OIL"], "failed": [],
                      "catalogue": {"before": 3, "after": 1},
                      "import": {"httpStatus": 200, "rowsSent": 2, "rowsAnswered": 2}}


def test_delete_sends_nothing_when_one_name_does_not_exist(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL])
    result = run_tool(server.delete_symbols, ["EURUSD", "EURSUD"])
    # all or nothing: a typo must not let the rest go through unnoticed
    assert result["notFound"] == ["EURSUD"] and "not for the other names either" in result["error"]
    assert paths(cloud) == [("POST", SEARCH)]


def test_delete_sends_nothing_when_a_symbol_is_in_use(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL])
    cloud.on("POST", USAGE, json_body=used(("OIL", "MT4_Live", "MTBridge")))
    result = run_tool(server.delete_symbols, ["EURUSD", "OIL"])
    assert result["usedBy"] == {"OIL": ["MT4_Live (MTBridge)"]}
    assert "does not delete a symbol in use" in result["error"]
    assert "remove_liquidity_pool_symbol_configuration" in result["fix"]
    assert imports(cloud) == []


def test_delete_lists_a_symbol_only_when_it_is_gone(cloud, run_tool):
    catalogue(cloud, [EURUSD, OIL], [OIL])
    cloud.on("POST", USAGE, json_body=used())
    stuck = "Symbol 'OIL' is already used in the matching engines: Main and cannot be deleted."
    cloud.on("POST", IMPORT, json_body=answer(
        ("EURUSD", "Success", "Deleted the symbol 'EURUSD'."), ("OIL", "Failed", stuck)))
    result = run_tool(server.delete_symbols, ["EURUSD", "OIL"])
    assert result["ok"] is False and result["deleted"] == ["EURUSD"]
    assert result["failed"] == [{"name": "OIL", "action": "delete", "message": stuck}]


def test_delete_does_not_take_success_for_gone(cloud, run_tool):
    catalogue(cloud, [EURUSD], [EURUSD])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Deleted"))
    result = run_tool(server.delete_symbols, "EURUSD")
    assert result["deleted"] == [] and result["failed"] == [{
        "name": "EURUSD", "action": "delete",
        "message": "still in the catalogue after the import"}]


def test_delete_takes_a_name_the_import_would_not_create(cloud, run_tool):
    long_name = sym("A_NAME_OF_TWENTY_CHR", 30)
    catalogue(cloud, [long_name], [])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok(long_name["name"], verb="Deleted"))
    assert run_tool(server.delete_symbols, [long_name["name"]])["deleted"] == [long_name["name"]]


def test_delete_refuses_an_empty_call(cloud, run_tool):
    assert "names is empty" in run_tool(server.delete_symbols, [])["error"]
    assert cloud.requests == []


# --- import_symbols ---------------------------------------------------------------------

def new_cells(new, deleted=False):
    return cells(stored(new), deleted)


def test_import_uploads_a_sheet_of_its_own_with_only_the_rows_that_change(cloud, run_tool,
                                                                         tmp_path):
    # the file: the whole export with one changed cell and one new row
    path = write(tmp_path, [cells(EURUSD), cells(dict(OIL, tickValue=20)), new_cells(NEW_FX)])
    catalogue(cloud, [EURUSD, OIL], [EURUSD, dict(OIL, tickValue=20), stored(NEW_FX)])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=answer(("OIL", "Success", "Updated the symbol 'OIL'."),
                                              ("NEWFX", "Success", "Created the symbol 'NEWFX'.")))
    result = run_tool(server.import_symbols, path, allow_updates=True)
    rows, workbook = sheet_sent(cloud)
    assert rows == [
        HEADER,
        ["Commodity CFD", "OIL", "USD", "USD", 2, 1000, 10, 0.01, 20, None, False],
        ["Forex", "NEWFX", "AUD", "NZD", 5, 100000, None, None, None, None, False]]
    assert workbook.worksheets[0].dimensions == "A1:K3"
    assert result == {
        "ok": True, "created": ["NEWFX"], "deleted": [], "failed": [], "unchanged": 1,
        "updated": [{"name": "OIL", "changed": {"tickValue": [10, 20.0]}}],
        "catalogue": {"before": 2, "after": 3},
        "import": {"httpStatus": 200, "rowsSent": 2, "rowsAnswered": 2}}


def test_import_of_an_untouched_export_sends_nothing(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(EURUSD), cells(GBPUSD), cells(OIL)])
    catalogue(cloud, [EURUSD, GBPUSD, OIL])
    result = run_tool(server.import_symbols, path)
    assert result == {"ok": True, "created": [], "updated": [], "deleted": [], "unchanged": 3,
                      "note": "the file changes nothing - nothing was sent"}
    assert paths(cloud) == [("POST", SEARCH)]


def test_import_creates_without_a_flag(cloud, run_tool, tmp_path):
    catalogue(cloud, [EURUSD], [EURUSD, stored(NEW_CMD)])
    cloud.on("POST", IMPORT, json_body=ok("NEWCMD"))
    # the file has the export's second sheet; the first one is the one that is read
    path = write(tmp_path, [cells(EURUSD), new_cells(NEW_CMD)], hidden_sheet=True)
    result = run_tool(server.import_symbols, path)
    assert result["created"] == ["NEWCMD"] and result["ok"] is True


def test_import_finds_a_symbol_without_regard_to_letter_case(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(dict(EURUSD, name="EurUsd", description="Euro vs dollar"))])
    catalogue(cloud, [EURUSD], [dict(EURUSD, description="Euro vs dollar")])
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Updated"))
    result = run_tool(server.import_symbols, path, allow_updates=True)
    # the row goes out under the stored spelling: the import never renames a symbol
    assert sheet_sent(cloud)[0][1][1] == "EURUSD"
    assert result["updated"] == [{"name": "EURUSD",
                                  "changed": {"description": ["Euro", "Euro vs dollar"]}}]


def test_import_refuses_to_change_a_symbol_without_the_flag(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(dict(EURUSD, description="Euro vs dollar")), new_cells(NEW_FX)])
    catalogue(cloud, [EURUSD, OIL])
    result = run_tool(server.import_symbols, path)
    assert "changes 1 existing symbol(s)" in result["error"] and "Nothing was sent" in result["error"]
    assert "allow_updates=True" in result["fix"]
    assert result["plan"] == {
        "create": ["NEWFX"], "delete": [], "unchanged": 0,
        "update": [{"name": "EURUSD", "changed": {"description": ["Euro", "Euro vs dollar"]}}]}
    assert imports(cloud) == []


def test_import_refuses_to_delete_without_the_flag(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(EURUSD), cells(OIL, deleted=True)])
    catalogue(cloud, [EURUSD, OIL], [EURUSD, OIL], [EURUSD])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=ok("OIL", verb="Deleted"))
    refused = run_tool(server.import_symbols, path, allow_updates=True)
    assert "deletes 1 symbol(s)" in refused["error"] and "There is no undo" in refused["error"]
    assert refused["plan"]["delete"] == ["OIL"] and imports(cloud) == []

    done = run_tool(server.import_symbols, path, allow_deletes=True)
    assert done["deleted"] == ["OIL"] and done["unchanged"] == 1
    assert sheet_sent(cloud)[0][1:] == [
        ["Commodity CFD", "OIL", "USD", "USD", 2, 1000, 10, 0.01, 10, None, True]]


def test_import_refuses_a_delete_of_a_symbol_that_does_not_exist(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(EURUSD), new_cells(NEW_FX, deleted=True)])
    catalogue(cloud, [EURUSD])
    result = run_tool(server.import_symbols, path, allow_deletes=True)
    assert result["notFound"] == ["NEWFX"] and "Nothing was sent" in result["error"]
    assert imports(cloud) == []


def test_import_refuses_to_touch_a_symbol_in_use(cloud, run_tool, tmp_path):
    change = write(tmp_path, [cells(dict(EURUSD, contractSize=10000))])
    catalogue(cloud, [EURUSD, OIL], [EURUSD, OIL], [dict(EURUSD, contractSize=10000), OIL])
    cloud.on("POST", USAGE, json_body=used(("EURUSD", "1000 (Main)", "MatchingEngine")))
    cloud.on("POST", IMPORT, json_body=ok("EURUSD", verb="Updated"))
    refused = run_tool(server.import_symbols, change, allow_updates=True)
    assert refused["usedBy"] == {"EURUSD": ["1000 (Main) (MatchingEngine)"]}
    assert "keep the copy" in refused["error"] and imports(cloud) == []
    assert run_tool(server.import_symbols, change, allow_updates=True,
                    allow_in_use=True)["updated"][0]["name"] == "EURUSD"

    # a delete of a symbol in use is not sent under any flag: the Cloud refuses the row
    delete = write(tmp_path, [cells(EURUSD, deleted=True)])
    gone = run_tool(server.import_symbols, delete, allow_updates=True, allow_deletes=True,
                    allow_in_use=True)
    assert "does not delete a symbol in use" in gone["error"] and len(imports(cloud)) == 1


def test_import_dry_run_shows_the_plan_and_sends_nothing(cloud, run_tool, tmp_path):
    path = write(tmp_path, [cells(dict(EURUSD, contractSize=10000)), cells(OIL, deleted=True),
                            cells(GBPUSD), new_cells(NEW_FX)])
    catalogue(cloud, [EURUSD, GBPUSD, OIL])
    cloud.on("POST", USAGE, json_body=used(("EURUSD", "MT5_Live", "MTBridge")))
    result = run_tool(server.import_symbols, path, dry_run=True, allow_updates=True,
                      allow_deletes=True, allow_in_use=True)
    assert result == {
        "dryRun": True,
        "plan": {"create": ["NEWFX"], "delete": ["OIL"], "unchanged": 1,
                 "update": [{"name": "EURUSD", "changed": {"contractSize": [100000, 10000.0]}}]},
        "usedBy": {"EURUSD": ["MT5_Live (MTBridge)"]},
        "note": "nothing was sent"}
    assert cloud.calls == [("POST", SEARCH, {"skip": 0, "take": 1000}),
                           ("POST", USAGE, {"symbols": ["OIL", "EURUSD"]})]
    # without the flags the same run says what a real one would refuse
    bare = run_tool(server.import_symbols, path, dry_run=True)
    assert bare["wouldBeRefused"] == "the file changes 1 existing symbol(s) - see plan.update."
    assert imports(cloud) == []


def test_import_lists_every_invalid_row_and_sends_nothing(cloud, run_tool, tmp_path):
    path = write(tmp_path, [
        cells(EURUSD),                                                   # row 2: fine
        ["Futures", "BADTYPE", "USD", "USD", 2, 1, None, None, None, None, False],
        ["Forex", None, "USD", "USD", 2, 1, None, None, None, None, False],
        ["Forex", "eurusd", "EUR", "USD", 5, 100000, None, None, None, None, False],
        ["Forex", "NOFLAG", "EUR", "USD", 5, 100000, None, None, None, None, None],
        ["Forex", "BADFLAG", "EUR", "USD", 5, 100000, None, None, None, None, "yes"],
        ["Forex", "NOSIZE", "EUR", "USD", 5, None, None, None, None, None, False],
        ["Forex", "WITHTICK", "EUR", "USD", 5, 1, None, 0.1, None, None, False],
        cells(dict(OIL, contractSize=None)),                             # row 10: emptied
    ])
    catalogue(cloud, [EURUSD, OIL])
    result = run_tool(server.import_symbols, path, allow_updates=True, allow_deletes=True)
    assert result["error"] == "8 row(s) of the file are invalid. Nothing was sent."
    problems = {(r["row"], r["name"]): r["problem"] for r in result["invalidRows"]}
    assert "type 'Futures' is not one of" in problems[(3, "BADTYPE")]
    assert problems[(4, "")] == "Name is not filled"
    assert problems[(5, "eurusd")] == "the name is in row 2 as well"
    assert problems[(6, "NOFLAG")] == "Mark as deleted is not filled"
    assert problems[(7, "BADFLAG")] == "Mark as deleted 'yes' is not TRUE or FALSE"
    assert problems[(8, "NOSIZE")] == "contractSize must be greater than 0"
    assert "tickSize cannot be set for type Forex" in problems[(9, "WITHTICK")]
    assert problems[(10, "OIL")] == "contractSize must be greater than 0"
    assert paths(cloud) == [("POST", SEARCH)]


def test_import_reads_the_cells_the_way_the_cloud_does(cloud, run_tool, tmp_path):
    path = write(tmp_path, [
        ["commodity cfd", " NEWCMD\n", " USD ", "USD", "2", "1000", "10", "0,01", 10.0,
         "Test oil", "FALSE"],
        ["Forex", "oil", "x", "y", None, None, None, None, None, None, "true"],
        [None] * 11,
    ])
    catalogue(cloud, [OIL], [stored(NEW_CMD)])
    cloud.on("POST", USAGE, json_body=used())
    cloud.on("POST", IMPORT, json_body=answer(
        ("NEWCMD", "Success", "Created the symbol 'NEWCMD'."),
        ("OIL", "Success", "Deleted the symbol 'OIL'.")))
    result = run_tool(server.import_symbols, path, allow_deletes=True)
    # text is trimmed, a number may be text with a decimal comma, the flag may be text, a
    # row to delete needs its name only, an empty row is not a row
    assert result["created"] == ["NEWCMD"] and result["deleted"] == ["OIL"] and result["ok"] is True
    assert sheet_sent(cloud)[0][1:] == [
        ["Commodity CFD", "NEWCMD", "USD", "USD", 2, 1000, 10, 0.01, 10, "Test oil", False],
        ["Commodity CFD", "OIL", "USD", "USD", 2, 1000, 10, 0.01, 10, None, True]]


def test_import_shows_the_reset_the_cloud_would_make_in_an_untouched_row(cloud, run_tool, tmp_path):
    # a Forex symbol stored with an initial margin: its exported row, imported as it is,
    # loses the margin - the plan must say so, and the flag must be asked for
    odd = sym("ODDFX", 20, initialMargin=5)
    catalogue(cloud, [odd])
    cloud.on("POST", USAGE, json_body=used())
    result = run_tool(server.import_symbols, write(tmp_path, [cells(odd)]))
    assert result["plan"]["update"] == [{"name": "ODDFX", "changed": {"initialMargin": [5, 0.0]}}]
    assert "changes 1 existing symbol(s)" in result["error"] and imports(cloud) == []


def test_import_leaves_an_untouched_long_named_symbol_alone(cloud, run_tool, tmp_path):
    long_name = sym("A_NAME_OF_TWENTY_CHR", 30)
    catalogue(cloud, [long_name])
    same = run_tool(server.import_symbols, write(tmp_path, [cells(long_name)]))
    assert same["unchanged"] == 1 and "error" not in same
    changed = run_tool(server.import_symbols,
                       write(tmp_path, [cells(dict(long_name, description="x"))]),
                       allow_updates=True)
    assert "longer than 15 characters" in changed["invalidRows"][0]["problem"]
    assert imports(cloud) == []


@pytest.mark.parametrize("make, said", [
    (lambda p: str(p / "missing.xlsx"), "no such file"),
    (lambda p: _file(p, b"not a workbook"), "cannot be read as an .xlsx"),
    (lambda p: _file(p, xlsx([cells(EURUSD)], header=HEADER[:10])), "is not a symbol sheet"),
    (lambda p: _file(p, xlsx([cells(EURUSD)], header=[HEADER[1], HEADER[0], *HEADER[2:]])),
     "is not a symbol sheet"),
    (lambda p: _file(p, xlsx([cells(EURUSD)], header=None)), "is not a symbol sheet"),
    # a sheet that starts below row 1 is the one the Cloud's importer reads short
    (lambda p: _file(p, xlsx([cells(EURUSD)], first_row=3)), "row 1 must hold the columns"),
    (lambda p: _file(p, xlsx([cells(EURUSD) + ["extra"]])), "row 2 has a value beyond column K"),
    (lambda p: _file(p, xlsx([])), "holds no symbol rows"),
])
def test_import_refuses_a_file_that_is_not_a_symbol_sheet(cloud, run_tool, tmp_path, make, said):
    result = run_tool(server.import_symbols, make(tmp_path), allow_updates=True)
    assert said in result["error"] and cloud.requests == []


def _file(folder, content):
    target = folder / "file.xlsx"
    target.write_bytes(content)
    return str(target)


def test_import_takes_the_backup_before_it_writes(cloud, run_tool, tmp_path):
    catalogue(cloud, [EURUSD], [EURUSD, stored(NEW_FX)])
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", SIGNED_PATH, content=xlsx([cells(EURUSD)]))
    cloud.on("POST", IMPORT, json_body=ok("NEWFX"))
    target = tmp_path / "before.xlsx"
    result = run_tool(server.import_symbols, write(tmp_path, [new_cells(NEW_FX)]),
                      backup_to=str(target))
    assert paths(cloud) == [("POST", SEARCH), ("POST", EXPORT), ("GET", SIGNED_PATH),
                            ("POST", IMPORT), ("POST", SEARCH)]
    assert result["backup"]["symbolCount"] == 1 and target.exists()


def test_the_sheet_the_tools_build_is_read_by_the_export_reader(tmp_path):
    # what goes out is what a symbol sheet is: the first sheet, the export's header in
    # row 1, nothing but the rows - so the importer's row count cannot fall short
    target = tmp_path / "built.xlsx"
    server._write_symbol_sheet([
        {"action": "create", "row": server._symbol_row(NEW_CMD, new=True)},
        {"action": "delete", "row": EURUSD}], str(target))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        sheet = openpyxl.load_workbook(target).worksheets[0]
    assert sheet.title == "Symbols" and sheet.min_row == 1 and sheet.min_column == 1
    assert sheet.max_column == 11 and sheet.max_row == 3
    rows, problem = server._read_symbol_sheet(str(target))
    assert problem == "" and [r["row"] for r in rows] == [2, 3]
    assert rows[1]["cells"][1] == "EURUSD" and rows[1]["cells"][10] is True
