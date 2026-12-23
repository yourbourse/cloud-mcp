"""Floating-leverage tools: what each sends to the Cloud and how it reads the answer.

The request bodies were checked against the Cloud's API, and every guard has a test.
"""

import asyncio
import json

import httpx
import pytest

import server

FL = "/api/v1/config/floating-leverage"
CONFIG = FL + "/config"
STATUS = FL + "/status"
EXPORT = FL + "/export"
IMPORT = FL + "/import"

BARE_500 = {"status": 500, "traceId": "00-abc-def-00"}
NOT_FOUND = {"title": "Requested resource not found", "status": 404,
             "detail": "MT5 Floating Leverage Config 91515 not found"}
EXPORTED = {"originalFileName": "FloatingLeverageRules_Mt4_7_20261009.xlsx",
            "contentType": "XLSX", "signedUrl": "https://storage.example.test/exports/fl.xlsx"}


def rule(name="R1", **over):
    return {"name": name, "symbols": "*\\EURUSD.1", "groups": "*", "currency": "",
            "calculationType": "Leverage", "positionRangeType": "Lots",
            "start": "00:00:00", "end": "00:00:00", "changeOnIntervalEnd": False,
            "applyToNewPositions": False, "priority": 1, "isDisabled": False,
            "positionTiers": [{"position": 1000, "leverage": 100}], **over}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


def build(run_tool, tmp_path, rules, **kwargs):
    return run_tool(server.build_floating_leverage_rules_file, rules,
                    str(tmp_path / "rules.xlsx"), **kwargs)


# --- get_floating_leverage_config -------------------------------------------------------

def test_config_sends_the_component_and_the_normalised_server_type(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body={"rules": [rule("A"), rule("B")], "symbolGroups": ["*\\X"]})
    result = run_tool(server.get_floating_leverage_config, 259, "mt5")
    assert cloud.calls == [("POST", CONFIG, {"componentId": 259, "serverType": "Mt5"})]
    assert (result["totalRules"], result["shownRules"]) == (2, 2)
    assert result["symbolGroups"] == ["*\\X"]


def test_config_refuses_an_unknown_server_type_without_a_request(cloud, run_tool):
    result = run_tool(server.get_floating_leverage_config, 259, "Fix")
    assert "not valid" in result["error"]
    assert cloud.calls == []


def test_config_filters_by_name_and_limits_but_reports_the_full_count(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body={"rules": [rule("Gold"), rule("gold 2"), rule("Oil")]})
    result = run_tool(server.get_floating_leverage_config, 7, "Mt4", name_contains="GOLD", limit=1)
    assert result["totalRules"] == 3
    assert [r["name"] for r in result["rules"]] == ["Gold"]


def test_config_explains_the_bare_500_of_an_offline_component(cloud):
    cloud.on("POST", CONFIG, status=500, json_body=BARE_500)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_floating_leverage_config, 1253, "Mt4")
    assert "component is offline" in str(raised.value)


def test_config_adds_no_offline_hint_to_a_404(cloud):
    cloud.on("POST", CONFIG, status=404, json_body=NOT_FOUND)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_floating_leverage_config, 91515, "Mt5")
    assert "91515 not found" in str(raised.value)
    assert "offline" not in str(raised.value)


# --- get_floating_leverage_status -------------------------------------------------------

def test_status_names_the_plugin_in_the_field_the_api_reads(cloud, run_tool):
    cloud.on("POST", STATUS, json_body={"online": True})
    assert run_tool(server.get_floating_leverage_status, 259) == {"online": True}
    assert cloud.calls == [("POST", STATUS, {"floatingLeveragePluginId": 259})]


# --- export_floating_leverage -----------------------------------------------------------

def test_export_explains_the_bare_500_of_an_offline_component(cloud):
    cloud.on("POST", EXPORT, status=500, json_body=BARE_500)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.export_floating_leverage, 1253, "Mt4")
    assert "component is offline" in str(raised.value)


def test_export_without_save_to_returns_the_metadata_and_downloads_nothing(cloud, run_tool):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    assert run_tool(server.export_floating_leverage, 7, "MT4") == EXPORTED
    assert cloud.calls == [("POST", EXPORT, {"componentId": 7, "serverType": "Mt4"})]


# --- build_floating_leverage_rules_file: Start / End ------------------------------------

@pytest.mark.parametrize("given, written", [
    ("Mon 22:00", "Mon 22:0"),
    ("monday 7:5", "Mon 7:5"),
    ("SAT 23:59", "Sat 23:59"),
    ("1.22:00:00", "Mon 22:0"),      # the /config read-back form, Sunday = 0
    ("00:00:00", "Sun 0:0"),
])
def test_build_writes_start_and_end_in_the_sheets_own_form(run_tool, tmp_path, given, written):
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1", "start": given, "end": given}])
    assert (result["rows"][0]["Start"], result["rows"][0]["End"]) == (written, written)


@pytest.mark.parametrize("bad", ["Xyz 25:99", "Mon 24:00", "Mon 22:60", "22:00", "Mo 22:00",
                                 "Mon22:00", "Monxyz 1:00", "7.01:00:00"])
def test_build_refuses_a_time_the_cloud_would_store_as_always_active(run_tool, tmp_path, bad):
    # The importer stores a cell it cannot parse as Sun 0:0 and reports nothing.
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1", "end": bad}])
    assert "rules[0]" in result["error"]
    assert not (tmp_path / "rules.xlsx").exists()


def test_build_names_the_consequence_of_an_unparsable_time(run_tool, tmp_path):
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1", "start": "Xyz 25:99"}])
    assert "'Sun 0:0'" in result["error"] and "active all week" in result["error"]


def test_build_leaves_an_empty_time_and_the_default_alone(run_tool, tmp_path):
    result = build(run_tool, tmp_path, [{"name": "A", "tiers": "100-1", "start": ""},
                                        {"name": "B", "tiers": "100-1"}])
    assert result["rows"][0]["Start"] == ""
    assert (result["rows"][1]["Start"], result["rows"][1]["End"]) == ("Sun 0:0", "Sun 0:0")


def test_build_raw_writes_an_unparsable_time_as_given(run_tool, tmp_path):
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1", "start": "Xyz 25:99"}],
                   raw=True)
    assert result["rows"][0]["Start"] == "Xyz 25:99"


# --- the mask check and Equity rules ----------------------------------------------------

@pytest.mark.parametrize("equity", [
    {"calculationType": "Equity"}, {"calculation_type": "Equity"},
    {"calculation_type": "equity"}, {"calculationType": 3},
])
def test_mask_check_skips_an_equity_rule(equity):
    # The Cloud stores "*/*" for every Equity rule, on MT5 as well.
    assert server._fll_mask_warnings([{"name": "E", "symbols": "*/*", **equity}], "Mt5") == []


def test_mask_check_still_flags_the_wrong_slash_on_other_rules():
    warnings = server._fll_mask_warnings(
        [{"name": "L", "symbols": "*/EURUSD", "calculationType": "Leverage"},
         {"name": "ok", "symbols": "*\\EURUSD"}, {"name": "any", "symbols": "*EURUSD*"}], "Mt5")
    assert [w["rule"] for w in warnings] == ["L"]
    assert warnings[0]["suggested"] == "*\\EURUSD"


def _set_rules(cloud, run_tool, tmp_path, rules, **kwargs):
    cloud.on("POST", IMPORT, json_body={
        "items": [{"status": "Success", "resource": {"rowNumber": i + 2, "name": r["name"]}}
                  for i, r in enumerate(rules)],
        "metaData": {"total": len(rules), "success": len(rules), "failed": 0}})
    cloud.on("POST", CONFIG, json_body={"rules": rules, "symbolGroups": []})
    return run_tool(server.set_floating_leverage_rules, 259, rules, "Mt5",
                    save_file_to=str(tmp_path / "sent.xlsx"), **kwargs)


def test_set_rules_accepts_a_read_back_rule_set_that_holds_an_equity_rule(cloud, run_tool, tmp_path):
    equity = rule("ByEquity", symbols="*/*", calculationType="Equity", positionRangeType="Notional",
                  currency="USD", applyToNewPositions=True)
    result = _set_rules(cloud, run_tool, tmp_path, [rule("Lev"), equity])
    assert "error" not in result and "maskWarnings" not in result
    assert result["import"]["ok"] is True
    assert [r.url.path for r in cloud.requests] == [IMPORT, CONFIG]


def test_set_rules_compact_import_keeps_the_clouds_counters_but_not_the_row_echo(cloud, run_tool, tmp_path):
    # A rejected file: the Cloud lists only the failed row and its counters read 0.
    cloud.on("POST", IMPORT, json_body={
        "items": [{"status": "Failed", "message": "Position tiers value is invalid.",
                   "resource": {"rowNumber": 3}}],
        "metaData": {"total": 0, "success": 0, "failed": 0},
        "symbolGroups": {"items": [], "metaData": {"total": 0, "success": 0, "failed": 0}}})
    cloud.on("POST", CONFIG, json_body={"rules": [], "symbolGroups": []})
    result = run_tool(server.set_floating_leverage_rules, 259, [rule("Lev")], "Mt5",
                      save_file_to=str(tmp_path / "sent.xlsx"))
    imported = result["import"]
    assert "body" not in imported
    assert imported["metaData"] == {"total": 0, "success": 0, "failed": 0}
    assert imported["groupsMetaData"] == {"total": 0, "success": 0, "failed": 0}
    assert (imported["ok"], imported["rowsFailed"][0]["row"]) == (False, 3)


def test_set_rules_compact_import_has_no_groups_counters_without_a_groups_answer(cloud, run_tool, tmp_path):
    result = _set_rules(cloud, run_tool, tmp_path, [rule("Lev")])
    assert result["import"]["metaData"] == {"total": 1, "success": 1, "failed": 0}
    assert "groupsMetaData" not in result["import"]


def test_set_rules_verbose_import_keeps_the_whole_body(cloud, run_tool, tmp_path):
    result = _set_rules(cloud, run_tool, tmp_path, [rule("Lev")], verbose=True)
    assert result["import"]["body"]["metaData"]["total"] == 1
    assert "metaData" not in result["import"]


def test_set_rules_refuses_a_wrong_slash_before_anything_is_sent(cloud, run_tool, tmp_path):
    result = run_tool(server.set_floating_leverage_rules, 259,
                      [rule("Lev", symbols="*/EURUSD.1")], "Mt5",
                      save_file_to=str(tmp_path / "sent.xlsx"))
    assert "wrong slash" in result["error"]
    assert cloud.calls == [] and not (tmp_path / "sent.xlsx").exists()


def test_set_rules_refuses_an_unparsable_time_before_the_import(cloud, run_tool, tmp_path):
    result = run_tool(server.set_floating_leverage_rules, 259, [rule("Lev", start="Xyz 25:99")],
                      "Mt5", save_file_to=str(tmp_path / "sent.xlsx"))
    assert "rules[0]" in result["built"]["error"]
    assert cloud.calls == []


# --- import_floating_leverage -----------------------------------------------------------

def _import(cloud, tmp_path, answer, status=200):
    cloud.on("POST", IMPORT, status=status, json_body=answer)
    source = tmp_path / "rules.xlsx"
    source.write_bytes(b"PK\x03\x04-not-a-real-workbook")
    result = json.loads(run_raw(server.import_floating_leverage, 1335, str(source), "mt4"))
    return result, cloud.requests[0]


def test_import_uploads_the_file_as_multipart_with_the_component_and_type(cloud, tmp_path):
    answer = {"items": [{"status": "Success", "resource": {"rowNumber": 2, "name": "A"}}],
              "metaData": {"total": 1, "success": 1, "failed": 0}}
    result, request = _import(cloud, tmp_path, answer)
    assert (request.method, request.url.path) == ("POST", IMPORT)
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b'name="componentId"\r\n\r\n1335\r\n' in request.content
    assert b'name="serverType"\r\n\r\nMt4\r\n' in request.content
    assert b'name="file"; filename="rules.xlsx"' in request.content
    assert (result["ok"], result["rowsOk"], result["rowsFailed"]) == (True, 1, [])


def test_import_reads_a_rejected_row_as_a_failure_and_says_what_it_did_to_the_rule(cloud, tmp_path):
    answer = {"items": [{"status": "Success", "resource": {"rowNumber": 2, "name": "A"}},
                        {"status": "Failed", "message": "Position tiers value is invalid.",
                         "resource": {"rowNumber": 3, "name": None}}],
              "metaData": {"total": 2, "success": 1, "failed": 1}}
    result, _ = _import(cloud, tmp_path, answer)
    assert result["httpStatus"] == 200 and result["ok"] is False
    assert result["rowsOk"] == 1
    assert result["rowsFailed"] == [{"row": 3, "message": "Position tiers value is invalid."}]
    assert "REJECTED" in result["error"] and "deleted" in result["error"]


def test_import_names_the_rule_the_cloud_could_not_write_or_delete(cloud, tmp_path):
    # A delete failure has no row: only the name tells which rule is still there.
    answer = {"items": [{"status": "Success", "resource": {"rowNumber": 2, "name": "A"}},
                        {"status": "Failed", "resource": {"rowNumber": 0, "name": "Old"},
                         "message": "Unable to delete floating leverage rules. Error: timeout"}]}
    result, _ = _import(cloud, tmp_path, answer)
    assert result["rowsFailed"] == [{
        "row": 0, "name": "Old",
        "message": "Unable to delete floating leverage rules. Error: timeout"}]


def test_import_of_an_unreadable_file_has_no_resource_to_read(cloud, tmp_path):
    answer = {"items": [{"status": "Failed", "message": "Unable to read the file.", "resource": None}],
              "metaData": {"total": 0, "success": 0, "failed": 0}}
    result, _ = _import(cloud, tmp_path, answer)
    assert result["ok"] is False
    assert result["rowsFailed"] == [{"row": None, "message": "Unable to read the file."}]


def test_import_returns_a_403_instead_of_raising(cloud, tmp_path):
    refusal = {"title": "Access denied", "status": 403, "detail": "No access"}
    result, _ = _import(cloud, tmp_path, refusal, status=403)
    assert (result["ok"], result["httpStatus"], result["body"]) == (False, 403, refusal)
    assert "rowsFailed" not in result


# --- symbol_groups: the SymbolGroups sheet -----------------------------------------------

def _sheets(path):
    import openpyxl
    wb = openpyxl.load_workbook(path)
    return {ws.title: [row[0] for row in ws.iter_rows(values_only=True)] for ws in wb.worksheets}


def test_build_without_symbol_groups_writes_no_symbol_groups_sheet(run_tool, tmp_path):
    # No sheet is its own case: the import then keeps the component's groups.
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}])
    assert list(_sheets(tmp_path / "rules.xlsx")) == ["Rules"]
    assert "groups" not in result


def test_build_writes_the_symbol_groups_sheet_as_the_export_does(run_tool, tmp_path):
    groups = ["*\\EURUSD.1,*\\XAUUSD.1", "*AI707*"]
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}], symbol_groups=groups)
    assert _sheets(tmp_path / "rules.xlsx")["SymbolGroups"] == ["Symbols", *groups]
    assert result["groups"] == groups


def test_build_with_an_empty_group_list_writes_the_header_only(run_tool, tmp_path):
    # Header only = every group deleted on import; it must not collapse into "no sheet".
    build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}], symbol_groups=[])
    assert _sheets(tmp_path / "rules.xlsx")["SymbolGroups"] == ["Symbols"]


@pytest.mark.parametrize("bad", ["", "   ", None, 5])
def test_build_refuses_a_group_that_is_not_a_non_empty_string(run_tool, tmp_path, bad):
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}],
                   symbol_groups=["*A*", bad])
    assert "symbol_groups[1]" in result["error"]
    assert not (tmp_path / "rules.xlsx").exists()


def test_build_raw_writes_an_empty_group_as_given(run_tool, tmp_path):
    build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}], raw=True, symbol_groups=["*A*", ""])
    # openpyxl reads an empty cell back as None: the row is there, with nothing in it.
    assert _sheets(tmp_path / "rules.xlsx")["SymbolGroups"] == ["Symbols", "*A*", None]


def test_build_refuses_symbol_groups_that_is_not_a_list(run_tool, tmp_path):
    result = build(run_tool, tmp_path, [{"name": "R", "tiers": "100-1"}], symbol_groups="*A*")
    assert "must be a list" in result["error"]


def test_set_rules_uploads_the_symbol_groups_sheet(cloud, run_tool, tmp_path):
    result = _set_rules(cloud, run_tool, tmp_path, [rule("Lev")], symbol_groups=["*\\X.1,*\\Y.1"])
    assert result["built"]["groups"] == ["*\\X.1,*\\Y.1"]
    assert _sheets(tmp_path / "sent.xlsx")["SymbolGroups"] == ["Symbols", "*\\X.1,*\\Y.1"]


def test_set_rules_without_symbol_groups_uploads_no_symbol_groups_sheet(cloud, run_tool, tmp_path):
    result = _set_rules(cloud, run_tool, tmp_path, [rule("Lev")])
    assert list(_sheets(tmp_path / "sent.xlsx")) == ["Rules"]
    assert "groups" not in result["built"]


def test_set_rules_refuses_a_wrong_slash_in_a_symbol_group_before_anything_is_sent(cloud, run_tool, tmp_path):
    result = run_tool(server.set_floating_leverage_rules, 259, [rule("Lev")], "Mt5",
                      save_file_to=str(tmp_path / "sent.xlsx"), symbol_groups=["*/EURUSD.1,*/XAUUSD.1"])
    assert "wrong slash" in result["error"]
    assert [w["rule"] for w in result["maskWarnings"]] == ["symbol_groups[0]"]
    assert cloud.calls == [] and not (tmp_path / "sent.xlsx").exists()


# --- export save_to: a missing folder is created ----------------------------------------

def test_export_creates_a_missing_folder_and_says_so(cloud, run_tool, tmp_path):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    target = tmp_path / "new" / "deeper" / "fl.xlsx"
    result = run_tool(server.export_floating_leverage, 7, "mt4", save_to=str(target))
    assert target.read_bytes() == b"xlsx-bytes"
    assert result["savedTo"] == str(target)
    assert result["createdFolder"] == str(target.parent)


def test_export_into_an_existing_folder_reports_no_created_folder(cloud, run_tool, tmp_path):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    result = run_tool(server.export_floating_leverage, 7, "mt4", save_to=str(tmp_path / "fl.xlsx"))
    assert "createdFolder" not in result and result["savedBytes"] == 10


def test_export_that_cannot_write_keeps_the_signed_url(cloud, run_tool, tmp_path):
    # A file where the folder should be: the write fails, the link is still returned.
    (tmp_path / "blocker").write_text("not a folder")
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    result = run_tool(server.export_floating_leverage, 7, "mt4",
                      save_to=str(tmp_path / "blocker" / "fl.xlsx"))
    assert result["saveError"].startswith("could not write")
    assert result["signedUrl"] == EXPORTED["signedUrl"] and "savedTo" not in result


# --- set_floating_leverage_rules: the backup it was asked for comes first ------------------

@pytest.mark.parametrize("export, download", [
    ({"json_body": EXPORTED}, {"status": 403, "text": "expired"}),    # the link is refused
    ({"json_body": {"originalFileName": "fl.xlsx"}}, None),           # no link in the answer
])
def test_a_backup_that_was_not_taken_stops_the_replace(cloud, run_tool, tmp_path, export,
                                                       download):
    cloud.on("POST", EXPORT, **export)
    if download:
        cloud.on("GET", "/exports/fl.xlsx", **download)
    result = run_tool(server.set_floating_leverage_rules, 259, [rule("Lev")], "Mt5",
                      backup_to=str(tmp_path / "before.xlsx"))
    assert "the backup was not taken" in result["error"]
    assert "No rule was changed" in result["error"]
    assert not [c for c in cloud.calls if c[1].endswith("/import")]


def test_a_backup_to_the_file_of_the_new_rules_is_refused(cloud, run_tool, tmp_path):
    same = str(tmp_path / "rules.xlsx")
    result = run_tool(server.set_floating_leverage_rules, 259, [rule("Lev")], "Mt5",
                      backup_to=same, save_file_to=same)
    assert "are the same file" in result["error"] and cloud.calls == []
