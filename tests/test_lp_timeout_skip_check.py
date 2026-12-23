"""skip_local_check on the four execution-timeout tools.

Each tool checks, before it sends anything, that the LP is one of this client's with a
trade session, and the writes also that the LP serves every symbol. Those checks keep a
mistaken call off the Cloud, but they also keep a refusal test from reaching the Cloud's
own refusal: an LP outside the role, an unknown id, a symbol the LP does not hold, a file in
the wrong format. skip_local_check=True sends the request as given and returns the
Cloud's answer as it came.
"""

import json

import pytest

import server
from test_lp_connectors import LP, MAKERS, TIMEOUTS, TIMEOUTS_ALL, paths, xlsx

EXPORT = TIMEOUTS + "/export"
IMPORT = TIMEOUTS + "/import"
NO_ACCESS = {"status": 403, "title": "Forbidden", "detail": "No access"}
UNKNOWN = {"status": 400, "title": "Bad Request", "detail": "Liquidity provider not found"}
LINK = {"originalFileName": "SymbolExecutionTimeouts.xlsx", "contentType": "XLSX",
        "signedUrl": "https://storage.example.test/bucket/t.xlsx?X-Goog-Signature=c"}
LISTED = {"items": [{"coreSymbol": None, "executionTimeout": 13000},
                    {"coreSymbol": "EURUSD_x", "executionTimeout": 13000},
                    {"coreSymbol": "GBPUSD_x", "executionTimeout": 20000}],
          "refs": {"session": {"name": "TRADES"}}}


@pytest.fixture
def lp_pat(monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "lp", "lp-pat")


def test_read_sends_no_session_check_and_returns_the_refusal(cloud, run_tool):
    cloud.on("POST", TIMEOUTS_ALL, status=403, json_body=NO_ACCESS)
    result = run_tool(server.get_lp_execution_timeouts, LP, skip_local_check=True)
    assert paths(cloud) == [("POST", TIMEOUTS_ALL)]
    assert (result["lpId"], result["httpStatus"], result["ok"]) == (LP, 403, False)
    assert result["body"] == NO_ACCESS
    assert result["localCheck"].startswith("skipped")


def test_read_of_an_unknown_id_returns_the_400(cloud, run_tool):
    cloud.on("POST", TIMEOUTS_ALL, status=400, json_body=UNKNOWN)
    result = run_tool(server.get_lp_execution_timeouts, 2147483000, skip_local_check=True)
    assert (result["httpStatus"], result["body"]) == (400, UNKNOWN)


def test_read_that_succeeds_has_the_usual_shape(cloud, run_tool):
    cloud.on("POST", TIMEOUTS_ALL, json_body=LISTED)
    result = run_tool(server.get_lp_execution_timeouts, LP, skip_local_check=True)
    assert (result["tradeSession"], result["default"], result["symbolCount"]) == (
        "TRADES", 13000, 2)
    assert result["overrides"] == [{"coreSymbol": "GBPUSD_x", "executionTimeout": 20000}]
    assert "localCheck" in result


def test_read_under_a_role_uses_that_pat_alone(cloud, run_tool, lp_pat):
    cloud.on("POST", TIMEOUTS_ALL, status=403, json_body=NO_ACCESS)
    result = run_tool(server.get_lp_execution_timeouts, LP, as_role="lp",
                      skip_local_check=True)
    assert [r.headers.get("authorization") for r in cloud.requests] == ["Bearer lp-pat"]
    assert (result["httpStatus"], result["asRole"]) == (403, "lp")


def test_export_sends_no_session_check_and_returns_the_refusal(cloud, run_tool):
    cloud.on("POST", EXPORT, status=403, json_body=NO_ACCESS)
    result = run_tool(server.export_lp_execution_timeouts, LP, skip_local_check=True)
    assert paths(cloud) == [("POST", EXPORT)]
    assert (result["httpStatus"], result["body"]) == (403, NO_ACCESS)


def test_export_that_succeeds_returns_the_link(cloud, run_tool):
    cloud.on("POST", EXPORT, json_body=LINK)
    result = run_tool(server.export_lp_execution_timeouts, LP, skip_local_check=True)
    assert {k: result[k] for k in LINK} == LINK
    assert "localCheck" in result


def test_set_sends_a_symbol_the_lp_does_not_hold(cloud, run_tool):
    answer = {"items": [{"resource": {"coreSymbol": "NOT_HELD", "executionTimeout": 9000},
                         "status": "Failed",
                         "message": "Symbol NOT_HELD is not held by the liquidity provider"}]}
    cloud.on("PUT", TIMEOUTS, json_body=answer)
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "NOT_HELD", "executionTimeout": 9000}],
                      skip_local_check=True)
    assert paths(cloud) == [("PUT", TIMEOUTS)]
    assert cloud.calls[0][2] == {"liquidityProviderId": LP,
                                 "items": [{"coreSymbol": "NOT_HELD", "executionTimeout": 9000}]}
    assert (result["httpStatus"], result["itemsSent"], result["body"]) == (200, 1, answer)


def test_set_keeps_its_value_checks_and_the_default_flag(cloud, run_tool):
    zero = run_tool(server.set_lp_execution_timeouts, LP,
                    [{"coreSymbol": "EURUSD_x", "executionTimeout": 0}], skip_local_check=True)
    default = run_tool(server.set_lp_execution_timeouts, LP,
                       [{"coreSymbol": None, "executionTimeout": 9000}], skip_local_check=True)
    assert "1 ms or more" in zero["error"]
    assert "changes the default" in default["error"]
    assert cloud.requests == []


def test_set_dry_run_shows_the_body_and_sends_nothing(cloud, run_tool):
    result = run_tool(server.set_lp_execution_timeouts, LP,
                      [{"coreSymbol": "X", "executionTimeout": 9000}], dry_run=True,
                      skip_local_check=True)
    assert result["wouldSend"]["items"] == [{"coreSymbol": "X", "executionTimeout": 9000}]
    assert cloud.requests == []


def test_import_uploads_the_file_as_it_is(cloud, run_tool, tmp_path):
    target = tmp_path / "three-columns.xlsx"
    content = xlsx(["Core symbol", "Execution timeout (in milliseconds)", "Extra"],
                   [("EURUSD_x", 0, "x")])
    target.write_bytes(content)
    refusal = {"items": [{"resource": None, "status": "Failed",
                          "message": "The file must have 2 columns"}]}
    cloud.on("POST", IMPORT, json_body=refusal)
    result = run_tool(server.import_lp_execution_timeouts, LP, str(target),
                      skip_local_check=True)
    assert paths(cloud) == [("POST", IMPORT)]
    assert content in cloud.requests[0].content
    assert (result["fileSent"], result["body"]) == ("three-columns.xlsx", refusal)


def test_import_dry_run_sends_nothing(cloud, run_tool, tmp_path):
    target = tmp_path / "t.xlsx"
    target.write_bytes(xlsx(["a"], [("b",)]))
    result = run_tool(server.import_lp_execution_timeouts, LP, str(target), dry_run=True,
                      skip_local_check=True)
    assert result["dryRun"] is True
    assert cloud.requests == []


def test_without_the_flag_nothing_changes(cloud, run_tool):
    cloud.on("POST", MAKERS, json_body={"items": [], "metaData": {"total": 0}})
    result = run_tool(server.get_lp_execution_timeouts, LP)
    assert "Nothing was sent" in result["error"]
    assert paths(cloud) == [("POST", MAKERS)]
    assert "localCheck" not in json.dumps(result)
