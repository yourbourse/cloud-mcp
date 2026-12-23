"""The Excel pair of an LP's execution timeouts: export_lp_execution_timeouts and
import_lp_execution_timeouts.

The export answers a link to a sheet "Execution timeouts" of two columns with the default in
the row "[default]"; the import reads the first sheet by position. So the import tool checks
the rows itself, reads what the LP holds, uploads a sheet it builds with only the rows that
change a value, and reads again.
"""

import asyncio

import pytest

import server
from test_lp_connectors import (
    LP,
    MAKERS,
    SESSIONS,
    TIMEOUTS,
    TIMEOUTS_ALL,
    makers,
    paths,
    timeout_reads,
    upload,
    xlsx,
)

EXPORT = TIMEOUTS + "/export"
IMPORT = TIMEOUTS + "/import"
FILE_PATH = "/bucket/lp-timeouts.xlsx"
LINK = {"originalFileName": "SymbolExecutionTimeouts_20261207101500.xlsx", "contentType": "XLSX",
        "signedUrl": "https://storage.example.test" + FILE_PATH + "?X-Goog-Signature=c"}
HEADER = ["Core symbol", "Execution timeout (in milliseconds)"]
MAIN, ROLE = "Bearer test-pat", "Bearer lp-pat"
NO_GRANT = {"status": 403, "title": "Forbidden", "detail": "No access"}
NOT_AN_LP = {"items": [], "metaData": {"total": 0, "hasMore": False}, "refs": {"makers": []}}

HELD = (13000, {"EURUSD_x": 13000, "GBPUSD_x": 20000})


@pytest.fixture
def lp_pat(monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "lp", "lp-pat")


def sheet(tmp_path, rows, header=HEADER):
    target = tmp_path / "timeouts-edited.xlsx"
    target.write_bytes(xlsx(header, rows))
    return str(target)


def answer(*rows, errors=()):
    """The import's answer: a (symbol, status, message) per row it handed on, then the items
    without `resource` - a row it refused itself, or the whole file."""
    items = [{"resource": {"coreSymbol": name, "executionTimeout": 1}, "status": status,
              "message": message} for name, status, message in rows]
    items += [{"resource": None, "status": "Failed", "message": text} for text in errors]
    failed = sum(1 for item in items if item["status"] == "Failed")
    return {"items": items,
            "metaData": {"total": len(items), "success": len(items) - failed, "failed": failed}}


def pats(cloud):
    return [r.headers.get("authorization") for r in cloud.requests]


# --- export_lp_execution_timeouts ------------------------------------------------------------

def test_export_checks_the_lp_first_and_returns_the_link(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", EXPORT, json_body=LINK)
    assert run_tool(server.export_lp_execution_timeouts, LP) == LINK
    assert cloud.calls[1] == ("POST", EXPORT, {"liquidityProviderId": LP})
    assert paths(cloud) == [("POST", MAKERS), ("POST", EXPORT)]


def test_export_saves_the_file_and_counts_its_rows(cloud, run_tool, tmp_path):
    content = xlsx(HEADER, [("[default]", 13000), ("EURUSD_x", 13000), ("GBPUSD_x", 20000)])
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", FILE_PATH, content=content)
    target = tmp_path / "timeouts.xlsx"
    result = run_tool(server.export_lp_execution_timeouts, LP, save_to=str(target))
    assert target.read_bytes() == content
    assert (result["savedTo"], result["rowCount"]) == (str(target), 3)
    assert "warning" not in result
    assert "authorization" not in cloud.requests[-1].headers   # the signed link needs no PAT


def test_export_warns_on_a_header_only_sheet(cloud, run_tool, tmp_path):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", EXPORT, json_body=LINK)
    cloud.on("GET", FILE_PATH, content=xlsx(HEADER, []))
    result = run_tool(server.export_lp_execution_timeouts, LP,
                      save_to=str(tmp_path / "timeouts.xlsx"))
    assert result["rowCount"] == 0 and "could not read" in result["warning"]


@pytest.mark.parametrize("sessions, words", [
    (NOT_AN_LP, "is not a liquidity provider of this client"),
    (makers(("ACME-QUOTES", "QuoteSession")), "has no trade session"),
])
def test_export_sends_nothing_for_an_lp_that_is_not_the_clients(cloud, run_tool, sessions, words):
    cloud.on("POST", MAKERS, json_body=sessions)
    result = run_tool(server.export_lp_execution_timeouts, LP)
    assert words in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


def test_export_as_role_checks_with_the_main_pat_and_returns_the_refusal(cloud, run_tool,
                                                                        lp_pat):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", EXPORT, status=403, json_body=NO_GRANT)
    result = run_tool(server.export_lp_execution_timeouts, LP, as_role="lp")
    assert pats(cloud) == [MAIN, ROLE]
    assert (result["lpId"], result["httpStatus"], result["ok"]) == (LP, 403, False)
    assert (result["body"], result["asRole"]) == (NO_GRANT, "lp")


def test_an_export_a_role_may_make_names_the_role(cloud, run_tool, lp_pat):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", EXPORT, json_body=LINK)
    assert run_tool(server.export_lp_execution_timeouts, LP, as_role="lp") == {
        **LINK, "asRole": "lp"}


# --- import_lp_execution_timeouts: what goes out ---------------------------------------------

def test_import_uploads_only_the_rows_that_change(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD, (13000, {"EURUSD_x": 9000, "GBPUSD_x": 20000}))
    cloud.on("POST", IMPORT, json_body=answer(("EURUSD_x", "Success", None)))
    path = sheet(tmp_path, [("[default]", 13000), ("EURUSD_x", 9000), ("GBPUSD_x", 20000)])
    result = run_tool(server.import_lp_execution_timeouts, LP, path)
    assert paths(cloud) == [("POST", MAKERS), ("POST", TIMEOUTS_ALL), ("POST", IMPORT),
                            ("POST", TIMEOUTS_ALL)]
    rows, dims, fields = upload(cloud, IMPORT)
    assert rows == [HEADER, ["EURUSD_x", 9000]]
    # the import reads the first sheet and wants it 2 columns wide
    assert dims == (1, "A1:B2")
    assert fields == {"liquidityProviderId": str(LP)}
    # a whole export comes back: the rows it leaves as they are are counted, not listed
    assert result == {"ok": True,
                      "updated": [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}],
                      "unchanged": 2, "failed": [],
                      "import": {"httpStatus": 200, "rowsSent": 1}}


def test_import_finds_a_symbol_whatever_its_case_and_sends_the_stored_name(cloud, run_tool,
                                                                          tmp_path):
    timeout_reads(cloud, HELD, (13000, {"EURUSD_x": 9000, "GBPUSD_x": 20000}))
    cloud.on("POST", IMPORT, json_body=answer(("EURUSD_x", "Success", None)))
    run_tool(server.import_lp_execution_timeouts, LP, sheet(tmp_path, [("eurusd_X", "9000")]))
    assert upload(cloud, IMPORT)[0] == [HEADER, ["EURUSD_x", 9000]]


def test_import_changes_the_default_only_with_the_flag(cloud, run_tool, tmp_path):
    path = sheet(tmp_path, [("[Default]", 15000), ("EURUSD_x", 15000)])
    timeout_reads(cloud, HELD)
    refused = run_tool(server.import_lp_execution_timeouts, LP, path)
    assert "changes the default" in refused["error"] and "allow_default=True" in refused["fix"]
    assert refused["plan"][0] == {"coreSymbol": None, "from": 13000, "to": 15000}
    assert ("POST", IMPORT) not in paths(cloud)

    cloud.on("POST", TIMEOUTS_ALL, json_body={"items": [
        {"coreSymbol": "EURUSD_x", "executionTimeout": 15000},
        {"coreSymbol": "GBPUSD_x", "executionTimeout": 20000},
        {"coreSymbol": None, "executionTimeout": 15000}]})
    cloud.on("POST", IMPORT, json_body=answer((None, "Success", None),
                                              ("EURUSD_x", "Success", None)))
    result = run_tool(server.import_lp_execution_timeouts, LP, path, allow_default=True)
    assert upload(cloud, IMPORT)[0] == [HEADER, ["[default]", 15000], ["EURUSD_x", 15000]]
    assert [u["coreSymbol"] for u in result["updated"]] == [None, "EURUSD_x"]


def test_import_dry_run_reads_and_sends_nothing(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD)
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000), ("GBPUSD_x", 20000)]), dry_run=True)
    assert result == {"dryRun": True, "unchanged": 1, "note": "nothing was sent",
                      "plan": [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}]}
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_sends_nothing_when_the_lp_holds_the_values(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD)
    result = run_tool(server.import_lp_execution_timeouts, LP, sheet(
        tmp_path, [("[default]", 13000), ("EURUSD_x", 13000), ("GBPUSD_x", 20000)]))
    assert result == {"ok": True, "updated": [], "unchanged": 3,
                      "note": "the LP already holds these values - nothing was sent"}
    assert ("POST", IMPORT) not in paths(cloud)


# --- import_lp_execution_timeouts: what it refuses itself ------------------------------------

@pytest.mark.parametrize("rows, words", [
    ([(None, 9000)], "Core symbol is not filled"),
    ([("EURUSD_x", 0)], "1 ms or more"),
    ([("EURUSD_x", -5)], "1 ms or more"),
    ([("EURUSD_x", 1.5)], "is not a whole number"),
    ([("EURUSD_x", "soon")], "is not a whole number"),
    ([("EURUSD_x", None)], "is not a whole number"),
    ([("EURUSD_x", 9000), ("eurusd_X", 8000)], "is in row 2 as well"),
    ([("[default]", 9000), ("[DEFAULT]", 8000)], "is in row 2 as well"),
])
def test_import_refuses_an_invalid_row_before_any_request(cloud, run_tool, tmp_path, rows, words):
    result = run_tool(server.import_lp_execution_timeouts, LP, sheet(tmp_path, rows))
    assert "Nothing was sent" in result["error"]
    assert words in result["invalidRows"][-1]["problem"]
    assert cloud.requests == []


@pytest.mark.parametrize("header, rows, words", [
    (["Core symbol", "Timeout"], [("EURUSD_x", 9000)], "is not a sheet of an LP's execution timeouts"),
    (["Execution timeout (in milliseconds)", "Core symbol"], [(9000, "EURUSD_x")],
     "in this order"),
    (HEADER, [("EURUSD_x", 9000, "note")], "not 2 columns wide"),
    (HEADER, [], "holds no timeout rows"),
])
def test_import_refuses_a_sheet_that_is_not_the_export(cloud, run_tool, tmp_path, header, rows,
                                                       words):
    result = run_tool(server.import_lp_execution_timeouts, LP, sheet(tmp_path, rows, header))
    assert words in result["error"]
    assert cloud.requests == []


def test_import_refuses_a_missing_file(cloud, run_tool, tmp_path):
    result = run_tool(server.import_lp_execution_timeouts, LP, str(tmp_path / "none.xlsx"))
    assert "no such file" in result["error"] and cloud.requests == []


def test_import_refuses_a_row_of_a_symbol_the_lp_does_not_serve(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD)
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000), ("AUDCAD", 9000)]))
    assert result["notFound"] == ["AUDCAD"] and "Nothing was sent" in result["error"]
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_checks_the_lp_before_it_reads_or_writes(cloud, run_tool, tmp_path):
    cloud.on("POST", MAKERS, json_body=NOT_AN_LP)
    result = run_tool(server.import_lp_execution_timeouts, 999999,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert "is not a liquidity provider of this client" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]


# --- import_lp_execution_timeouts: what the Cloud answers ------------------------------------

def test_import_passes_on_the_message_of_a_row_the_lp_did_not_take(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD, HELD)
    cloud.on("POST", IMPORT, json_body=answer(
        ("EURUSD_x", "Failed", "Symbol EURUSD_x is not held by the liquidity provider")))
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert result["ok"] is False and result["updated"] == []
    assert result["failed"] == [{
        "coreSymbol": "EURUSD_x", "holds": 13000,
        "message": "Symbol EURUSD_x is not held by the liquidity provider"}]


def test_import_lists_a_row_the_lp_did_not_take_although_the_answer_says_success(cloud, run_tool,
                                                                               tmp_path):
    timeout_reads(cloud, HELD, HELD)
    cloud.on("POST", IMPORT, json_body=answer(("EURUSD_x", "Success", None)))
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert result["ok"] is False
    assert result["failed"][0]["message"] == "the LP holds another value than was sent"


def test_import_reports_the_refusal_of_the_whole_file(cloud, run_tool, tmp_path):
    # the Cloud answers 200 for a file it refused: the reason is an item without a resource
    timeout_reads(cloud, HELD, HELD)
    cloud.on("POST", IMPORT, json_body=answer(errors=["File format is incorrect."]))
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert result["import"] == {"httpStatus": 200, "rowsSent": 1,
                                "error": "File format is incorrect."}
    assert result["failed"][0]["message"] == "File format is incorrect."


def test_import_reports_a_refused_request(cloud, run_tool, tmp_path):
    timeout_reads(cloud, HELD, HELD)
    cloud.on("POST", IMPORT, status=400, json_body={"title": "One or more validation errors"})
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert result["import"]["error"] == "HTTP 400: One or more validation errors"
    assert "body" not in result["import"]   # the Cloud's own body is for a permission test


def test_import_without_an_answer_says_not_to_repeat(cloud, run_tool, tmp_path, monkeypatch):
    seen = []

    async def lost(*args, **kwargs):
        seen.append(kwargs)
        raise server.httpx.ReadTimeout("timed out")

    monkeypatch.setattr(server, "_post_file", lost)
    timeout_reads(cloud, HELD, (13000, {"EURUSD_x": 9000, "GBPUSD_x": 20000}))
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert seen == [{"timeout": 300.0}]   # every row visits the pools and bridges too
    assert result["import"]["httpStatus"] is None
    assert "do NOT repeat" in result["import"]["error"]
    assert result["updated"] == [{"coreSymbol": "EURUSD_x", "from": 13000, "to": 9000}]


def test_import_says_so_when_the_lp_cannot_be_read_back(cloud, run_tool, tmp_path):
    cloud.on("POST", MAKERS, json_body=makers(*SESSIONS))
    cloud.on("POST", TIMEOUTS_ALL, json_body={"items": [
        {"coreSymbol": "EURUSD_x", "executionTimeout": 13000},
        {"coreSymbol": None, "executionTimeout": 13000}]})
    cloud.on("POST", TIMEOUTS_ALL, status=503, json_body={"status": 503, "title": "Unavailable"})
    cloud.on("POST", IMPORT, json_body=answer(("EURUSD_x", "Success", None)))
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]))
    assert result["ok"] is False and "could not be read back" in result["readBack"]
    assert result["import"]["httpStatus"] == 200


# --- import_lp_execution_timeouts: as_role ---------------------------------------------------

def test_import_as_role_uploads_with_that_pat_and_returns_the_refusal(cloud, run_tool, lp_pat,
                                                                     tmp_path):
    timeout_reads(cloud, HELD, HELD)
    cloud.on("POST", IMPORT, status=403, json_body=NO_GRANT)
    result = run_tool(server.import_lp_execution_timeouts, LP,
                      sheet(tmp_path, [("EURUSD_x", 9000)]), as_role="lp")
    assert pats(cloud) == [MAIN, MAIN, ROLE, MAIN]
    assert (result["ok"], result["asRole"], result["updated"]) == (False, "lp", [])
    assert (result["import"]["httpStatus"], result["import"]["body"]) == (403, NO_GRANT)


@pytest.mark.parametrize("role, words", [("admin", "Unknown as_role 'admin'"),
                                         ("lp", "YB_CLOUD_PAT_TOKEN_LP")])
def test_a_role_the_server_cannot_send_stops_both_tools(cloud, tmp_path, role, words):
    path = sheet(tmp_path, [("EURUSD_x", 9000)])
    for call in (server.export_lp_execution_timeouts(LP, as_role=role),
                 server.import_lp_execution_timeouts(LP, path, as_role=role)):
        with pytest.raises(RuntimeError, match=words):
            asyncio.run(call)
    assert cloud.requests == []
