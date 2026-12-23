"""A bridge profile as an Excel file: export_bridge_profile and
import_bridge_profile.

The import stages one revision for the whole file; on any sheet but Parameters it first drops
every change of the sheet's type, so the tool compares the person's file with an export of the
same revision, uploads the Parameters rows and columns that change and every other changed
sheet whole, names the revision, and reports by the log under the operation and a second
export. The upload is a multipart form, which the contract check reads against the spec.
"""

import copy
import io
import json

import httpx
import openpyxl
import pytest

import contract
import server

BRIDGE = "/api/v1/config/bridge"
ALL = BRIDGE + "/all"
PROFILES = BRIDGE + "/profile/all"
EXPORT = BRIDGE + "/profile/export"
IMPORT = BRIDGE + "/profile/import"
RESULT = BRIDGE + "/profile/schedule/result"
FILE = "/files/profile.xlsx"

MT4, MT5 = 91513, 91515
PROFILE, NAMED = 17713, 17714
REVISION, AFTER = 92238, 92301
OPERATION = "aaaaaaaa-0000-4000-8000-000000000001"
POOL = "1000 (Main)"

PARAMETERS = ["Core symbol", "Primary liquidity pool", "Bid Markup", "Ask Markup",
              "Minimum Spread", "Included Groups", "Force target spread"]
RANDOM = ["Core symbol", "Min markup", "Max markup", "Groups", "Logins"]
BEST = ["Core symbol", "Enabled groups", "Disabled groups", "Enabled logins", "Disabled logins"]
APPLY_MIN = ["Core symbol", "Apply to A-book", "Apply to B-book", "Logins", "Group patterns"]
LP_GROUPS = ["Core symbol", "Liquidity pool", "Hedging %", "Groups"]
READ_ONLY = ["Core symbol", "Parameter name", "Parameter value", "Parameter type"]


def current_state():
    """The sheets of an export of "Current state": every symbol, the values in force."""
    return copy.deepcopy({
        "Parameters": [PARAMETERS,
                       ["Default values", None, 0, 0, 1, "x1-*", "False"],
                       ["EURUSD.x1", POOL, 0, 0, 1, "x1-*", "False"],
                       ["GBPUSD.x1", POOL, 0, 0, 1, "x1-*", "False"]],
        "Hidden_1": [[POOL, None, "True"], ["delete", None, "False"]],
        "Random markups": [RANDOM, ["Default values", None, None, None, None],
                           ["EURUSD.x1", None, None, None, None],
                           ["GBPUSD.x1", 0, 5, "real*", None]],
        # the export writes the empty lists of best execution as "", not as empty cells
        "Best executions": [BEST, ["Default values", "", "", "", ""],
                            ["EURUSD.x1", "", "", "", ""], ["GBPUSD.x1", "", "", "", ""]],
        "Apply min spread to trades": [APPLY_MIN],
        "LP to groups mapping": [LP_GROUPS, ["Default values", None, None, None]],
        "Managed by Support (read-only)": [READ_ONLY, ["Default values", "SupportOnlySetting",
                                                       "x1", "String"]],
    })


def named_profile():
    """The sheets of an export of a named profile: only the changes it makes."""
    return copy.deepcopy({
        "Parameters": [PARAMETERS,
                       ["Default values", None, 0, 0, 1, "x1-*", "False"],
                       ["EURUSD.x1", POOL, 3, None, None, None, None]],
        "Random markups": [RANDOM, ["Default values", None, None, None, None],
                           ["EURUSD.x1", 1, 2, "vip*", None]],
    })


def xlsx(sheets):
    """An .xlsx of {name: rows} as bytes. Hidden_1 is hidden, as in an export."""
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        for row in rows:
            sheet.append(row)
        if name == "Hidden_1":
            sheet.sheet_state = "hidden"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def edit(change, sheets=None):
    """An export after `change(sheets)`."""
    sheets = sheets or current_state()
    change(sheets)
    return sheets


def write(tmp_path, sheets):
    path = tmp_path / "edited.xlsx"
    path.write_bytes(xlsx(sheets))
    return str(path)


def cell(sheets, sheet, symbol, column, value):
    """Set one cell of the row of `symbol` (the first one) on a sheet."""
    header = sheets[sheet][0]
    row = next(r for r in sheets[sheet][1:] if r[0] == symbol)
    row[header.index(column)] = value


def bridges():
    return {"items": [{"id": str(MT4), "type": "MT4"}, {"id": str(MT5), "type": "MT5"}]}


def profiles(last=REVISION, saved=REVISION, named_last=7):
    # bridge/profile/all also lists the client's named profiles of other bridges
    return {"items": [
        {"bridgeId": MT5, "profileId": PROFILE, "profileName": "Current state",
         "lastRevision": last, "lastSavedRevision": saved},
        {"bridgeId": MT5, "profileId": NAMED, "profileName": "Night spreads",
         "lastRevision": named_last, "lastSavedRevision": named_last},
        {"bridgeId": 60000, "profileId": 17800, "profileName": "Other bridge",
         "lastRevision": 5, "lastSavedRevision": 5}]}


def link():
    return {"originalFileName": "MT5_Current state_settings.xlsx", "contentType": "XLSX",
            "signedUrl": "https://storage.example.test" + FILE}


def log_row(symbol, ptype, status="Success", message=None, new=None, previous=None):
    return {"coreSymbol": symbol, "parameterType": ptype, "status": status,
            "message": message, "newValue": new, "previousValue": previous,
            "operationId": OPERATION, "runName": "Modified via import", "profileId": PROFILE,
            "componentId": MT5, "operationType": "ProfileExecution"}


def prepare(cloud, before=None, after=None, log=(), last=REVISION, saved=REVISION,
            after_last=AFTER, answer=None, status=200):
    """Queue the reads before an import of "Current state", the import, and the reads
    after it: the log, the profile's revisions, the second export."""
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(last, saved))
    cloud.on("POST", PROFILES, json_body=profiles(after_last, saved))
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(before or current_state()))
    if after is not None:
        cloud.on("GET", FILE, content=xlsx(after))
    cloud.on("POST", IMPORT, status=status,
             json_body=answer if answer is not None else {"operationId": OPERATION})
    cloud.on("POST", RESULT, json_body={"items": list(log),
                                        "metaData": {"total": len(log), "hasMore": False}})


def paths(cloud):
    return [(r.method, r.url.path) for r in cloud.requests]


def body(cloud, path, index=0):
    return json.loads([r for r in cloud.requests if r.url.path == path][index].content)


def upload(cloud):
    """(the form fields, {sheet: rows}) of the import request."""
    request = next(r for r in cloud.requests if r.url.path == IMPORT)
    parts = contract.form_parts(request.headers["content-type"], request.content)
    fields = {name: data.decode() for name, is_file, data in parts if not is_file}
    files = [(name, data) for name, is_file, data in parts if is_file]
    assert [name for name, _ in files] == ["file"]
    workbook = openpyxl.load_workbook(io.BytesIO(files[0][1]))
    return fields, {sheet.title: [list(row) for row in sheet.iter_rows(values_only=True)]
                    for sheet in workbook.worksheets}


def run_import(run_tool, path, **kwargs):
    return run_tool(server.import_bridge_profile, MT5, PROFILE, kwargs.pop("revision", REVISION),
                    path, **kwargs)


# --- export_bridge_profile ------------------------------------------------------------------

def queue_export(cloud, last=REVISION):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles(last=last))
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(current_state()))


def test_export_sends_the_profile_with_its_last_revision(cloud, run_tool, tmp_path):
    queue_export(cloud, last=92240)
    target = tmp_path / "out" / "profile.xlsx"
    result = run_tool(server.export_bridge_profile, MT5, PROFILE, save_to=str(target))
    assert body(cloud, EXPORT) == {"profileId": PROFILE, "revision": 92240}
    assert result["revision"] == 92240 and result["savedTo"] == str(target) and target.is_file()
    assert result["profile"] == {"profileId": PROFILE, "profileName": "Current state",
                                 "lastRevision": 92240, "lastSavedRevision": REVISION}
    assert result["sheets"] == {"Parameters": 3, "Random markups": 3, "Best executions": 3,
                                "Apply min spread to trades": 0, "LP to groups mapping": 1,
                                "Managed by Support (read-only)": 1}
    assert "warning" not in result and "revision=92240" in result["next"]


def test_export_takes_another_revision_and_says_the_import_will_not(cloud, run_tool):
    queue_export(cloud)
    result = run_tool(server.export_bridge_profile, MT5, PROFILE, revision=92100)
    assert body(cloud, EXPORT) == {"profileId": PROFILE, "revision": 92100}
    assert "92100 is not the profile's lastRevision 92238" in result["warning"]


def test_export_without_save_to_answers_the_link_only(cloud, run_tool):
    queue_export(cloud)
    result = run_tool(server.export_bridge_profile, MT5, PROFILE)
    assert result["signedUrl"].endswith(FILE) and "savedTo" not in result
    assert "sheets" not in result and ("GET", FILE) not in paths(cloud)


def test_export_refuses_a_profile_of_another_bridge(cloud, run_tool):
    queue_export(cloud)
    result = run_tool(server.export_bridge_profile, MT5, 17800)
    assert "not a profile of bridge 91515" in result["error"]
    assert ("POST", EXPORT) not in paths(cloud)


def test_export_refuses_a_bridge_of_another_client(cloud, run_tool):
    queue_export(cloud)
    result = run_tool(server.export_bridge_profile, 99, PROFILE)
    assert "not one of this client's bridges" in result["error"]
    assert paths(cloud) == [("POST", ALL)]


def test_export_names_an_offline_bridge_on_a_bare_500(cloud, run_tool):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles())
    cloud.on("POST", EXPORT, status=500, json_body={"status": 500, "traceId": "00-1"})
    with pytest.raises(httpx.HTTPStatusError, match="Offline"):
        run_tool(server.export_bridge_profile, MT5, PROFILE)


# --- import_bridge_profile: refusals ---------------------------------------------------------

def test_import_refuses_a_file_it_cannot_read(cloud, run_tool, tmp_path):
    (tmp_path / "x.xlsx").write_text("not a workbook")
    assert "cannot be read as an .xlsx" in run_import(run_tool, str(tmp_path / "x.xlsx"))["error"]
    assert "no such file" in run_import(run_tool, str(tmp_path / "none.xlsx"))["error"]
    assert cloud.requests == []


def test_import_refuses_a_profile_of_another_bridge(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_tool(server.import_bridge_profile, MT5, 17800, 5,
                      write(tmp_path, current_state()))
    assert "not a profile of bridge 91515" in result["error"]
    assert ("POST", EXPORT) not in paths(cloud)


def test_import_refuses_a_revision_that_is_not_the_last(cloud, run_tool, tmp_path):
    prepare(cloud, last=92240)
    result = run_import(run_tool, write(tmp_path, current_state()))
    assert "revision 92238 is not the profile's lastRevision 92240" in result["error"]
    assert result["lastRevision"] == 92240
    assert paths(cloud) == [("POST", ALL), ("POST", PROFILES)]


def problems_of(result):
    assert "Nothing was sent" in result["error"], result
    return result["problems"]


def refused(cloud, run_tool, tmp_path, sheets, **kwargs):
    """Import `sheets`; assert nothing was uploaded; return the problems."""
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, sheets), **kwargs)
    assert ("POST", IMPORT) not in paths(cloud)
    return problems_of(result)


def test_import_refuses_columns_that_are_not_the_exports(cloud, run_tool, tmp_path):
    def swap(sheets):
        for row in sheets["Random markups"]:
            row[1], row[2] = row[2], row[1]
    problems = refused(cloud, run_tool, tmp_path, edit(swap))
    assert problems[0]["sheet"] == "Random markups"
    assert "the columns are not the export's" in problems[0]["problem"]


def test_import_refuses_a_value_right_of_the_last_column(cloud, run_tool, tmp_path):
    problems = refused(cloud, run_tool, tmp_path,
                       edit(lambda s: s["Random markups"][2].append("note")))
    assert "right of the last column" in problems[0]["problem"]


def test_import_refuses_a_sheet_the_profile_does_not_have(cloud, run_tool, tmp_path):
    def taker(sheets):
        sheets["Taker symbols"] = [["Core symbol", "Taker symbol"], ["EURUSD.x1", "EURUSDx"]]
    problems = refused(cloud, run_tool, tmp_path, edit(taker))
    assert problems[0]["sheet"] == "Taker symbols" and "no such sheet" in problems[0]["problem"]


def test_import_refuses_an_edit_of_the_read_only_sheet(cloud, run_tool, tmp_path):
    def change(sheets):
        sheets["Managed by Support (read-only)"][1][2] = "x2"
    problems = refused(cloud, run_tool, tmp_path, edit(change))
    assert "the Cloud does not import this sheet" in problems[0]["problem"]


# "Dealers overriding prices" (MT5): one gateway-wide value, written in Default values
# rows - a group pattern and its dealer logins per row. The export joins logins with ", ";
# the Cloud's import splits them at commas and trims them.
DEALERS = "Dealers overriding prices"
DEALERS_HEADER = ["Core symbol", "Group pattern", "Logins"]


def with_dealers(*rows):
    sheets = current_state()
    sheets[DEALERS] = [DEALERS_HEADER, *(rows or [["Default values", None, None]])]
    return sheets


def test_export_counts_the_dealers_sheet(cloud, run_tool, tmp_path):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(with_dealers()))
    result = run_tool(server.export_bridge_profile, MT5, PROFILE,
                      save_to=str(tmp_path / "profile.xlsx"))
    assert result["sheets"][DEALERS] == 1


def test_import_plans_and_uploads_the_dealers_sheet_whole(cloud, run_tool, tmp_path):
    prepare(cloud, before=with_dealers())
    sheets = with_dealers(["Default values", "x1-*", "1001,1002"],
                          ["Default values", None, 1003])
    plan = run_import(run_tool, write(tmp_path, sheets), dry_run=True)["plan"]
    assert plan == {"count": 1, "items": [
        {"sheet": DEALERS, "symbol": "Default values", "kind": "change", "from": [],
         "to": [["x1-*", "1001, 1002"], ["", "1003"]]}]}
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_uploads_the_dealers_rows_as_written(cloud, run_tool, tmp_path):
    prepare(cloud, before=with_dealers())
    sheets = with_dealers(["Default values", "x1-*", "1001,1002"])
    run_import(run_tool, write(tmp_path, sheets))
    assert upload(cloud)[1][DEALERS] == [DEALERS_HEADER, ["Default values", "x1-*", "1001,1002"]]


def test_import_reports_dealers_logins_staged_in_the_exports_spelling(cloud, run_tool,
                                                                      tmp_path):
    # The second export writes "1001, 1002" for the "1001,1002" of the file: one value.
    sheets = with_dealers(["Default values", "x1-*", "1001,1002"])
    prepare(cloud, before=with_dealers(),
            after=with_dealers(["Default values", "x1-*", "1001, 1002"]),
            log=[log_row("Default values", "DealersOverridingPrices", new="x1-*@1001;1002")])
    result = run_import(run_tool, write(tmp_path, sheets))
    assert result["ok"] is True and result["staged"]["count"] == 1
    assert result["notLanded"] == [] and result["otherChanges"] == []


def test_import_deletes_the_dealers_value_with_allow_deletes(cloud, run_tool, tmp_path):
    before = with_dealers(["Default values", "x1-*", "1001"])
    prepare(cloud, before=before)
    result = run_import(run_tool, write(tmp_path, with_dealers()), dry_run=True)
    assert result["deletes"] == 1 and result["plan"]["items"][0]["kind"] == "delete"
    assert result["plan"]["items"][0]["from"] == [["x1-*", "1001"]]


def test_import_refuses_a_symbol_row_on_the_dealers_sheet(cloud, run_tool, tmp_path):
    # The Cloud fails such a row: the parameter is gateway-wide.
    prepare(cloud, before=with_dealers())
    sheets = with_dealers(["Default values", None, None], ["EURUSD.x1", "x1-*", "1001"])
    problems = problems_of(run_import(run_tool, write(tmp_path, sheets)))
    assert ("POST", IMPORT) not in paths(cloud)
    assert problems[0]["sheet"] == DEALERS and problems[0]["symbol"] == "EURUSD.x1"
    assert "only Default values rows" in problems[0]["problem"]


def test_import_refuses_a_dealers_sheet_the_export_does_not_have(cloud, run_tool, tmp_path):
    # An MT4 bridge's export has no such sheet, and the Cloud skips it for an MT4 bridge.
    problems = refused(cloud, run_tool, tmp_path, with_dealers(["Default values", "a*", "1"]))
    assert problems[0]["sheet"] == DEALERS and "no such sheet" in problems[0]["problem"]
    assert "an MT4 bridge has no Dealers overriding prices" in problems[0]["problem"]


def test_import_leaves_an_unchanged_dealers_sheet_alone(cloud, run_tool, tmp_path):
    rows = ["Default values", "x1-*", "1001, 1002"]
    prepare(cloud, before=with_dealers(rows))
    sheets = with_dealers(["Default values", "x1-*", "1001,1002"])   # the same value
    cell(sheets, "Parameters", "EURUSD.x1", "Bid Markup", 1)
    result = run_import(run_tool, write(tmp_path, sheets), dry_run=True)
    assert [i["sheet"] for i in result["plan"]["items"]] == ["Parameters"]


@pytest.mark.parametrize("sheet, symbol, problem", [
    ("Parameters", "", "the core symbol is empty"),
    ("Parameters", "default values", "write 'Default values' as the export does"),
    ("Parameters", " EURUSD.x1", "spaces around it"),
    ("Apply min spread to trades", "Default values", "has no Default values row"),
    ("LP to groups mapping", "EURUSD.x1", "only Default values rows"),
])
def test_import_refuses_a_symbol_cell_the_cloud_would_misread(cloud, run_tool, tmp_path,
                                                              sheet, symbol, problem):
    def add(sheets):
        width = len(sheets[sheet][0])
        sheets[sheet].append([symbol] + ["1"] * (width - 1))
    problems = refused(cloud, run_tool, tmp_path, edit(add))
    assert problem in problems[0]["problem"] and problems[0]["sheet"] == sheet


def test_import_refuses_a_symbol_twice_on_parameters(cloud, run_tool, tmp_path):
    def twice(sheets):
        sheets["Parameters"].append(["EURUSD.x1", POOL, 5, 0, 1, "x1-*", "False"])
    problems = refused(cloud, run_tool, tmp_path, edit(twice))
    assert problems == [{"sheet": "Parameters", "row": 5, "symbol": "EURUSD.x1",
                         "problem": "the symbol is in row 3 as well"}]


def test_import_refuses_a_symbol_the_bridge_does_not_have(cloud, run_tool, tmp_path):
    def new(sheets):
        sheets["Parameters"].append(["EURUSD.x9", POOL, 5, 0, 1, "x1-*", "False"])
        sheets["Random markups"].append(["EURUSDx1", 0, 1, "a*", None])
    problems = refused(cloud, run_tool, tmp_path, edit(new))
    assert [(p["sheet"], p["symbol"]) for p in problems] == [
        ("Parameters", "EURUSD.x9"), ("Random markups", "EURUSDx1")]
    assert all("not a symbol of this bridge's pools" in p["problem"] for p in problems)


def test_import_refuses_an_emptied_pool_on_current_state(cloud, run_tool, tmp_path):
    problems = refused(cloud, run_tool, tmp_path,
                       edit(lambda s: cell(s, "Parameters", "EURUSD.x1",
                                           "Primary liquidity pool", None)))
    assert "write 'delete'" in problems[0]["problem"]


def test_import_refuses_a_pool_on_the_default_row(cloud, run_tool, tmp_path):
    problems = refused(cloud, run_tool, tmp_path,
                       edit(lambda s: cell(s, "Parameters", "Default values",
                                           "Primary liquidity pool", POOL)))
    assert "has no primary liquidity pool" in problems[0]["problem"]


@pytest.mark.parametrize("change", [
    lambda s: cell(s, "Parameters", "EURUSD.x1", "Bid Markup", "delete"),
    lambda s: cell(s, "Parameters", "EURUSD.x1", "Included Groups", None),
    lambda s: cell(s, "Parameters", "Default values", "Minimum Spread", ""),
    lambda s: cell(s, "Random markups", "GBPUSD.x1", "Groups", "DELETE"),
    lambda s: s["Random markups"].__setitem__(3, ["GBPUSD.x1", None, None, None, None]),
    lambda s: cell(s, "Parameters", "GBPUSD.x1", "Primary liquidity pool", "delete"),
])
def test_import_refuses_a_deletion_without_allow_deletes(cloud, run_tool, tmp_path, change):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, edit(change)))
    assert "pass allow_deletes=True" in result["error"] and result["deletes"] == 1
    assert result["plan"]["items"][0]["kind"] == "delete"
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_sends_nothing_when_the_file_changes_nothing(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, current_state()))
    assert result == {"ok": True, "note": "the file changes nothing - nothing was sent"}
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_reads_cells_as_the_export_writes_them(cloud, run_tool, tmp_path):
    # Excel and a script write the same value as text, a number or a flag; None and "" alike.
    def retype(sheets):
        cell(sheets, "Parameters", "EURUSD.x1", "Bid Markup", "0")
        cell(sheets, "Parameters", "EURUSD.x1", "Minimum Spread", 1.0)
        cell(sheets, "Parameters", "EURUSD.x1", "Force target spread", False)
        cell(sheets, "Parameters", "GBPUSD.x1", "Force target spread", "FALSE")
        cell(sheets, "Random markups", "GBPUSD.x1", "Max markup", "5.0")
        cell(sheets, "Random markups", "GBPUSD.x1", "Logins", "")
        sheets["Best executions"][2] = ["EURUSD.x1", None, None, None, None]
    prepare(cloud)
    assert run_import(run_tool, write(tmp_path, edit(retype)))["note"].startswith(
        "the file changes nothing")


def test_import_leaves_out_a_sheet_it_does_not_know(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, edit(lambda s: s.update(
        {"Notes": [["What", "Why"], ["EURUSD", "a test"]]}))))
    assert result["notes"] == ["sheet 'Notes' is not one the import reads - left out"]


# --- import_bridge_profile: the plan and the upload ------------------------------------------

def two_cells_and_a_rule(sheets):
    cell(sheets, "Parameters", "EURUSD.x1", "Bid Markup", 1)
    cell(sheets, "Parameters", "GBPUSD.x1", "Ask Markup", 1)
    sheets["Random markups"][2] = ["EURUSD.x1", 0, 0, "demo*", None]


def test_dry_run_returns_the_plan_and_sends_nothing(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)), dry_run=True)
    assert result["dryRun"] is True and result["deletes"] == 0
    assert result["plan"] == {"count": 3, "items": [
        {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Bid Markup",
         "kind": "change", "from": "0", "to": "1"},
        {"sheet": "Parameters", "symbol": "GBPUSD.x1", "column": "Ask Markup",
         "kind": "change", "from": "0", "to": "1"},
        {"sheet": "Random markups", "symbol": "EURUSD.x1", "kind": "change", "from": [],
         "to": [["0", "0", "demo*", ""]]}]}
    assert ("POST", IMPORT) not in paths(cloud)


def test_dry_run_names_the_deletions_that_need_the_flag(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Included Groups", ""))), dry_run=True)
    assert result["deletes"] == 1 and "need allow_deletes=True" in result["note"]
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_uploads_the_changed_parameters_rows_and_columns(cloud, run_tool, tmp_path):
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)))
    fields, sheets = upload(cloud)
    assert fields == {"profileId": str(PROFILE), "revision": str(REVISION)}
    assert sheets["Parameters"] == [
        ["Core symbol", "Primary liquidity pool", "Bid Markup", "Ask Markup"],
        ["EURUSD.x1", POOL, 1, 0],
        ["GBPUSD.x1", POOL, 0, 1]]
    assert list(sheets) == ["Parameters", "Random markups"]


def test_import_uploads_another_changed_sheet_whole(cloud, run_tool, tmp_path):
    # The Cloud drops every random markup of the profile before it reads the sheet.
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)))
    assert upload(cloud)[1]["Random markups"] == [
        RANDOM, ["Default values", None, None, None, None],
        ["EURUSD.x1", 0, 0, "demo*", None], ["GBPUSD.x1", 0, 5, "real*", None]]


def test_import_keeps_the_export_rows_of_symbols_the_file_leaves_out(cloud, run_tool,
                                                                      tmp_path):
    def shorter(sheets):
        sheets["Random markups"] = [RANDOM, ["EURUSD.x1", 1, 1, "a*", None]]
        del sheets["Parameters"]
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(shorter)))
    assert upload(cloud)[1] == {"Random markups": [
        RANDOM, ["Default values", None, None, None, None], ["EURUSD.x1", 1, 1, "a*", None],
        ["GBPUSD.x1", 0, 5, "real*", None]]}


def test_import_uploads_a_deletion_with_allow_deletes(cloud, run_tool, tmp_path):
    def deletions(sheets):
        cell(sheets, "Parameters", "EURUSD.x1", "Included Groups", None)
        sheets["Random markups"][3] = ["GBPUSD.x1", None, None, None, None]
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(deletions)), allow_deletes=True)
    sheets = upload(cloud)[1]
    assert sheets["Parameters"] == [
        ["Core symbol", "Primary liquidity pool", "Included Groups"], ["EURUSD.x1", POOL, None]]
    # On "Current state" a symbol row without values deletes the symbol's rules.
    assert sheets["Random markups"][-1] == ["GBPUSD.x1", None, None, None, None]


def test_import_leaves_out_the_empty_rows_of_a_changed_symbol(cloud, run_tool, tmp_path):
    # The Cloud would fail the whole symbol on a row without values.
    def rules(sheets):
        sheets["Random markups"][3] = ["GBPUSD.x1", 1, 5, "real*", None]
        sheets["Random markups"].insert(4, ["GBPUSD.x1", None, None, None, None])
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(rules)))
    assert [row for row in upload(cloud)[1]["Random markups"] if row[0] == "GBPUSD.x1"] == [
        ["GBPUSD.x1", 1, 5, "real*", None]]


def test_import_writes_a_flag_as_the_export_does(cloud, run_tool, tmp_path):
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Force target spread", True))))
    assert upload(cloud)[1]["Parameters"][1][-1] == "True"


def queue_named(cloud, bridge_rows=None):
    """The reads of an import of the named profile: its export, then - for a symbol it does
    not list - an export of "Current state", the bridge's every symbol."""
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(named_profile()))
    cloud.on("GET", FILE, content=xlsx(bridge_rows or current_state()))
    cloud.on("POST", IMPORT, json_body={"operationId": OPERATION})
    cloud.on("POST", RESULT, json_body={"items": [], "metaData": {"total": 0, "hasMore": False}})


def test_import_into_a_named_profile_checks_a_new_symbol_against_the_bridge(cloud, run_tool,
                                                                            tmp_path):
    def new(sheets):
        sheets["Parameters"].append(["GBPUSD.x1", POOL, 2, None, None, None, None])
    queue_named(cloud)
    run_tool(server.import_bridge_profile, MT5, NAMED, 7, write(tmp_path, edit(new, named_profile())))
    exports = [json.loads(r.content) for r in cloud.requests if r.url.path == EXPORT]
    assert exports[:2] == [{"profileId": NAMED, "revision": 7},
                           {"profileId": PROFILE, "revision": REVISION}]
    assert upload(cloud)[1]["Parameters"] == [
        ["Core symbol", "Primary liquidity pool", "Bid Markup"], ["GBPUSD.x1", POOL, 2]]


def test_import_into_a_named_profile_adds_a_symbol_to_a_sheet_it_uploads_whole(cloud, run_tool,
                                                                              tmp_path):
    def new(sheets):
        sheets["Random markups"].append(["GBPUSD.x1", 0, 3, "b*", None])
    queue_named(cloud)
    run_tool(server.import_bridge_profile, MT5, NAMED, 7, write(tmp_path, edit(new, named_profile())))
    assert upload(cloud)[1]["Random markups"] == [
        RANDOM, ["Default values", None, None, None, None], ["EURUSD.x1", 1, 2, "vip*", None],
        ["GBPUSD.x1", 0, 3, "b*", None]]


def test_import_into_a_named_profile_refuses_a_symbol_the_bridge_does_not_have(cloud, run_tool,
                                                                               tmp_path):
    def new(sheets):
        sheets["Parameters"].append(["XAUUSD.x1", POOL, 2, None, None, None, None])
    queue_named(cloud)
    result = run_tool(server.import_bridge_profile, MT5, NAMED, 7,
                      write(tmp_path, edit(new, named_profile())))
    assert problems_of(result)[0]["symbol"] == "XAUUSD.x1"
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_into_a_named_profile_drops_a_change_of_an_emptied_cell(cloud, run_tool,
                                                                       tmp_path):
    # An empty cell makes a named profile stop changing the parameter: no deletion.
    queue_named(cloud)
    result = run_tool(server.import_bridge_profile, MT5, NAMED, 7, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Bid Markup", None), named_profile())),
        dry_run=True)
    assert result["deletes"] == 0 and result["plan"]["items"][0]["kind"] == "reset"


def test_import_into_a_named_profile_refuses_emptied_rules(cloud, run_tool, tmp_path):
    # The Cloud drops them without a line in the log - alone, that stages nothing.
    queue_named(cloud)
    result = run_tool(server.import_bridge_profile, MT5, NAMED, 7, write(tmp_path, edit(
        lambda s: s["Random markups"].__setitem__(2, ["EURUSD.x1", None, None, None, None]),
        named_profile())))
    assert "reset_bridge_parameter" in problems_of(result)[0]["problem"]


# --- import_bridge_profile: the report ------------------------------------------------------

def staged_log():
    return [log_row(None, "BidMarkup", new="1"), log_row("EURUSD.x1", "BidMarkup", new="1"),
            log_row("GBPUSD.x1", "AskMarkup", new="1"),
            log_row("EURUSD.x1", "RandomMarkup", new="0-0:demo*")]


def test_import_reports_what_the_log_and_a_second_export_show(cloud, run_tool, tmp_path):
    after = edit(two_cells_and_a_rule)
    prepare(cloud, after=after, log=staged_log()[1:])
    result = run_import(run_tool, write(tmp_path, after))
    assert result["ok"] is True and result["operationId"] == OPERATION
    assert result["revision"] == {"before": REVISION, "after": AFTER,
                                  "lastSavedRevision": REVISION}
    assert result["staged"]["count"] == 3
    assert result["failed"] == result["notLanded"] == result["otherChanges"] == []
    assert result["loggedOutsidePlan"] == []
    assert result["import"] == {"httpStatus": 200,
                                "sheetsSent": {"Parameters": 2, "Random markups": 3}}
    # an import into "Current state": one confirmed step, never a save alone
    assert f"apply_bridge_profile({MT5}, {PROFILE}, revision={AFTER})" in result["next"]
    assert "othersStaged" not in result  # the import started from the saved revision
    assert f"discard_bridge_profile_changes({PROFILE}, {REVISION})" in result["next"]
    assert "save_bridge_profile(" not in result["next"]
    assert result["undo"] == (f"discard_bridge_profile_changes({PROFILE}, {REVISION}) drops "
                              "every unsaved edit of the profile")
    assert body(cloud, RESULT) == {"operations": [OPERATION], "skip": 0, "take": 1000,
                                   "sorting": "Asc"}
    assert body(cloud, EXPORT, 1) == {"profileId": PROFILE, "revision": AFTER}


def test_import_reports_a_refused_rule_and_the_rule_it_lost(cloud, run_tool, tmp_path):
    def mine(sheets):
        cell(sheets, "Parameters", "EURUSD.x1", "Bid Markup", 2)
        sheets["Random markups"][3] = ["GBPUSD.x1", 5, 1, "real*", None]
    after = edit(lambda s: (cell(s, "Parameters", "EURUSD.x1", "Bid Markup", 2),
                            s["Random markups"].__setitem__(3, ["GBPUSD.x1"] + [None] * 4)))
    prepare(cloud, after=after, log=[
        log_row("EURUSD.x1", "BidMarkup", new="2"),
        log_row("GBPUSD.x1", "RandomMarkup", "Failed", "Min markup must be less or equal Max "
                "markup")])
    result = run_import(run_tool, write(tmp_path, edit(mine)))
    assert result["ok"] is False and result["staged"]["count"] == 1
    assert result["failed"]["items"] == [{
        "sheet": "Random markups", "symbol": "GBPUSD.x1", "kind": "change",
        "from": [["0", "5", "real*", ""]], "to": [["5", "1", "real*", ""]],
        "message": "Min markup must be less or equal Max markup", "now": [],
        "previousLost": True}]


def test_import_reports_a_change_it_did_not_plan(cloud, run_tool, tmp_path):
    after = edit(lambda s: (two_cells_and_a_rule(s),
                            cell(s, "Parameters", "Default values", "Ask Markup", 7)))
    prepare(cloud, after=after, log=staged_log()[1:])
    result = run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)))
    assert result["ok"] is False
    assert result["otherChanges"]["items"] == [{"sheet": "Parameters", "symbol": "Default values",
                                                "column": "Ask Markup", "from": "0", "now": "7"}]


def test_import_lists_log_rows_outside_the_plan(cloud, run_tool, tmp_path):
    after = edit(two_cells_and_a_rule)
    prepare(cloud, after=after, log=staged_log()[1:] + [
        log_row("EURUSD.x1", "VirtualLiquidityPool", "Failed", "Liquidity pool not found")])
    result = run_import(run_tool, write(tmp_path, after))
    assert result["loggedOutsidePlan"]["items"] == [{
        "coreSymbol": "EURUSD.x1", "parameterType": "VirtualLiquidityPool", "status": "Failed",
        "message": "Liquidity pool not found", "previousValue": None, "newValue": None}]


def test_import_reports_a_logged_change_the_second_export_does_not_show(cloud, run_tool,
                                                                       tmp_path):
    prepare(cloud, after=current_state(), log=[log_row("EURUSD.x1", "BidMarkup", new="1")])
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Bid Markup", 1))))
    assert result["ok"] is False and result["staged"] == []
    assert result["notLanded"]["items"] == [{"sheet": "Parameters", "symbol": "EURUSD.x1",
                                             "column": "Bid Markup", "kind": "change",
                                             "from": "0", "to": "1", "now": "0"}]


def test_import_says_why_an_emptied_default_was_not_deleted(cloud, run_tool, tmp_path):
    # A cell showing the built-in default (nothing set) - no log row, no revision.
    prepare(cloud, after_last=REVISION)
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Minimum Spread", None))),
        allow_deletes=True)
    assert result["notLanded"]["items"] == [{
        "sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Minimum Spread",
        "kind": "delete", "from": "1", "to": "", "now": "1",
        "why": server._NOT_LOGGED["delete"]}]
    assert "built-in default" in server._NOT_LOGGED["delete"]


def test_import_counts_a_deletion_the_log_shows_although_the_export_falls_back(cloud, run_tool,
                                                                              tmp_path):
    # A deleted symbol value reads as the default it falls back to: the log tells.
    prepare(cloud, after=current_state(), log=[log_row("EURUSD.x1", "IncludedGroups")])
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD.x1", "Included Groups", "delete"))),
        allow_deletes=True)
    assert result["ok"] is True
    assert result["staged"]["items"][0]["now"] == "x1-*"


def test_import_says_when_nothing_was_staged(cloud, run_tool, tmp_path):
    prepare(cloud, after_last=REVISION, log=[
        log_row("GBPUSD.x1", "RandomMarkup", "Failed", "Max markup is not a valid number")])
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Random markups", "GBPUSD.x1", "Max markup", "x"))))
    assert result["ok"] is False and result["revision"]["after"] is None
    assert "nothing was staged" in result["note"] and "next" not in result
    assert result["failed"]["count"] == 1
    assert len([r for r in cloud.requests if r.url.path == EXPORT]) == 1


def test_import_reports_an_error_answer_and_still_reads_the_revisions(cloud, run_tool,
                                                                       tmp_path):
    # The Cloud answers an error when the revision cannot be saved - its log reads Success.
    prepare(cloud, after_last=REVISION, status=500,
            answer={"title": "Internal Server Error", "status": 500})
    result = run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)))
    assert result["ok"] is False and result["operationId"] is None
    assert result["import"]["error"] == "Internal Server Error"
    assert result["revision"]["after"] is None and ("POST", RESULT) not in paths(cloud)


def test_import_without_an_answer_reads_back_what_was_staged(cloud, run_tool, tmp_path,
                                                             monkeypatch):
    after = edit(two_cells_and_a_rule)
    prepare(cloud, after=after)

    async def no_answer(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")
    monkeypatch.setattr(server, "_post_file", no_answer)
    result = run_import(run_tool, write(tmp_path, after))
    assert "no answer from the Cloud" in result["import"]["error"]
    assert result["revision"]["after"] == AFTER and result["staged"]["count"] == 3
    assert result["ok"] is False


def test_import_says_when_it_cannot_read_back(cloud, run_tool, tmp_path):
    cloud.on("POST", ALL, json_body=bridges())
    cloud.on("POST", PROFILES, json_body=profiles())
    cloud.on("POST", PROFILES, status=503, json_body={"title": "Unavailable"})
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(current_state()))
    cloud.on("POST", IMPORT, json_body={"operationId": OPERATION})
    cloud.on("POST", RESULT, json_body={"items": [], "metaData": {"total": 0, "hasMore": False}})
    result = run_import(run_tool, write(tmp_path, edit(two_cells_and_a_rule)))
    assert "could not be read back" in result["readBack"] and result["ok"] is False


def test_the_undo_says_it_drops_edits_staged_before_the_import(cloud, run_tool, tmp_path):
    after = edit(two_cells_and_a_rule)
    prepare(cloud, after=after, log=staged_log()[1:], saved=92200)
    result = run_import(run_tool, write(tmp_path, after))
    assert result["undo"].endswith("the ones staged before this import too")


# --- helpers ---------------------------------------------------------------------------------

@pytest.mark.parametrize("value, text", [
    (None, ""), ("", ""), (0, "0"), ("0", "0"), (1.0, "1"), ("1.50", "1.5"), (0.01, "0.01"),
    (21474836.47, "21474836.47"), (2147483647, "2147483647"), (1e-05, "0.00001"),
    (True, "True"), ("TRUE", "True"), (" false ", "False"), ("x1-*", "x1-*"),
    (" a ", " a "), ("1,2", "1,2"),
])
def test_a_cell_is_compared_as_the_text_it_stands_for(value, text):
    assert server._sheet_cell(value) == text


def test_a_row_of_empty_text_holds_no_rule():
    # The export writes the empty lists of best execution as "" (openpyxl writes no such
    # cell, so the sheet fixtures cannot show it).
    assert server._rule_rows([{"row": 2, "cells": ["EURUSD.x1", "", "", "", ""]},
                              {"row": 3, "cells": ["EURUSD.x1", "", "a*", None, ""]}]) == [
        ["", "a*", "", ""]]


@pytest.mark.parametrize("row, item, matches", [
    ({"coreSymbol": None, "parameterType": "BidMarkup"},
     {"sheet": "Parameters", "symbol": "Default values", "column": "Bid Markup"}, True),
    ({"coreSymbol": "Default values", "parameterType": "RandomMarkup"},
     {"sheet": "Random markups", "symbol": "Default values"}, True),
    ({"coreSymbol": "eurusd.X1", "parameterType": "Mt5ABookVolumeIncrement"},
     {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "A-book volume increment"}, True),
    ({"coreSymbol": "EURUSD.x1", "parameterType": "AskMarkup"},
     {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Bid Markup"}, False),
    ({"coreSymbol": "GBPUSD.x1", "parameterType": "BidMarkup"},
     {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Bid Markup"}, False),
    ({"coreSymbol": None, "parameterType": "BidMarkup"},
     {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Bid Markup"}, False),
    # a column the tool does not know: the symbol alone decides
    ({"coreSymbol": "EURUSD.x1", "parameterType": "SomethingNew"},
     {"sheet": "Parameters", "symbol": "EURUSD.x1", "column": "Something new"}, True),
])
def test_a_log_row_is_matched_to_a_planned_change(row, item, matches):
    assert server._log_matches(row, item) is matches
