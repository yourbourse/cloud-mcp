"""A FIX session set profile as an Excel file:
export_fix_session_set_profile and import_fix_session_set_profile.

The import stages one revision for the whole file. On the Parameters sheet the first columns -
the symbol and its source per session - are read by position and the rest by caption, a Quote /
Trade pair only when both are there; on any other sheet the Cloud first drops every change of
the sheet's type. So the tool compares the person's file with an export of the same revision,
uploads the Parameters rows and columns that change and every other changed sheet whole, and
reports by the log under the operation and a second export. The upload is a multipart form,
which the contract check reads against the spec.
"""

import copy
import io
import json

import openpyxl

import contract
import server

V1 = "/api/v1/config/fix-session-set/profile"
ALL = V1 + "/all"
EXPORT = V1 + "/export"
IMPORT = V1 + "/import"
RESULT = V1 + "/schedule/result"
DETAILS = V1 + "/details"
FILE = "/files/profile.xlsx"

SET = 430
PROFILE, NAMED = 645, 646
REVISION, AFTER = 10873, 10901
OPERATION = "aaaaaaaa-0000-4000-8000-000000000001"
POOL = "Main (ME Main)"

PARAMETERS = ["Taker Symbol", "FIX decimal places", "Quote session", "Quote session ECN symbol",
              "Trade session", "Trade session ECN symbol", "Quote session Bid Markup",
              "Trade session Bid Markup", "Quote session Minimum Spread",
              "Trade session Minimum Spread", "Hedging multiplier", "Base currency"]
BANDS = ["FIX symbol", "Mode", "Volume (notional)", "Price markup", "Spread"]
DELAY = ["FIX symbol", "Min (ms)", "Max (ms)", "Tag", "Glob (match)"]
READ_ONLY = ["FIX symbol", "Parameter name", "Parameter value", "Parameter type"]
MODE = "Markup from the last affected band"


def current_state():
    """The sheets of an export of "Current state": every symbol of the client; the ones the
    set serves have a source."""
    return copy.deepcopy({
        "Parameters": [PARAMETERS,
                       ["Default values", None, None, None, None, None, "0", "0", None, None,
                        0, ""],
                       ["EURUSD", 5, POOL, "EURUSD", POOL, "EURUSD", "0", "0", "0", "0", 0, ""],
                       ["GBPUSD", 5, POOL, "GBPUSD", POOL, "GBPUSD", "0", "0", "0", "0", 0, ""],
                       ["XAUUSD", 2, None, None, None, None, "0", "0", "0", "0", 0, ""]],
        "Hidden_1": [[POOL, None, "True"], ["delete", None, "False"]],
        "Price bands": [BANDS, ["Default values", None, None, None, None],
                        ["EURUSD", None, None, None, None],
                        ["GBPUSD", MODE, 100000, 2, None], ["GBPUSD", MODE, 500000, 4, None],
                        ["XAUUSD", None, None, None, None]],
        "Execution delay": [DELAY, ["Default values", None, None, None, None],
                            ["EURUSD", None, None, None, None]],
        "Managed by Support (read-only)": [READ_ONLY, ["Default values", "ClientAccountGroupTag",
                                                       "583", "Integer"]],
    })


def named_profile():
    """The sheets of an export of a named profile: only the changes it makes."""
    return copy.deepcopy({
        "Parameters": [PARAMETERS,
                       ["Default values", None, None, None, None, None, None, None, None, None,
                        None, None],
                       ["EURUSD", 5, None, None, None, None, "3", "3", None, None, None, None]],
        "Price bands": [BANDS, ["EURUSD", MODE, 100000, 1, None]],
    })


def xlsx(sheets):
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
    sheets = sheets or current_state()
    change(sheets)
    return sheets


def write(tmp_path, sheets):
    path = tmp_path / "edited.xlsx"
    path.write_bytes(xlsx(sheets))
    return str(path)


def cell(sheets, sheet, symbol, column, value):
    header = sheets[sheet][0]
    row = next(r for r in sheets[sheet][1:] if r[0] == symbol)
    row[header.index(column)] = value


def profiles(last=REVISION, saved=REVISION, named_last=7):
    return {"items": [
        {"profileId": PROFILE, "profileName": "Current state", "lastRevision": last,
         "lastSavedRevision": saved, "created": "2026-04-20T11:47:10+00:00", "isDeleted": False},
        {"profileId": NAMED, "profileName": "Night", "lastRevision": named_last,
         "lastSavedRevision": named_last, "created": "2026-04-21T11:47:10+00:00",
         "isDeleted": False}]}


def link():
    return {"originalFileName": "DEMO1_q_DEMO1_t_Current state_settings.xlsx",
            "contentType": "XLSX", "signedUrl": "https://storage.example.test" + FILE}


def log_row(symbol, ptype, status="Success", message=None, new=None, previous=None):
    return {"fixSymbol": symbol, "parameterType": ptype, "status": status, "message": message,
            "newValue": new, "previousValue": previous, "operationId": OPERATION,
            "runName": "Modified via import", "profileId": PROFILE, "componentId": SET,
            "operationType": "ProfileParameterUpdate"}


def prepare(cloud, before=None, after=None, log=(), last=REVISION, after_last=AFTER,
            answer=None, status=200):
    """Queue the reads before an import of "Current state", the import, and the reads after
    it: the log, the profile's revisions, the second export."""
    cloud.on("POST", ALL, json_body=profiles(last))
    cloud.on("POST", ALL, json_body=profiles(after_last))
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(before or current_state()))
    if after is not None:
        cloud.on("GET", FILE, content=xlsx(after))
    cloud.on("POST", IMPORT, status=status,
             json_body=answer if answer is not None else {"operationId": OPERATION})
    cloud.on("POST", RESULT, json_body={"items": list(log),
                                        "metaData": {"total": len(log), "hasMore": False}})
    cloud.on("POST", DETAILS, json_body=stored())


def stored(*source_of):
    """profile/details of the new revision: the symbols whose source it changes."""
    return {"profile": {}, "configuration": {"symbolParameterOverrides": [
        {"fixSymbol": symbol, "sourceParameter": {"value": {}, "markedAsDeleted": False},
         "parameters": []} for symbol in source_of]}}


def reads_only(cloud, sheets=None):
    """Queue what a refused or a dry run reads, as often as it is run: the profile at
    REVISION and its export."""
    cloud.on("POST", ALL, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(sheets or current_state()))


def paths(cloud):
    return [(r.method, r.url.path) for r in cloud.requests]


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


def run_import(run_tool, path, profile_id=PROFILE, **kwargs):
    return run_tool(server.import_fix_session_set_profile, SET, profile_id,
                    kwargs.pop("revision", REVISION), path, **kwargs)


def problems(result):
    assert "Nothing was sent" in result["error"]
    return [p["problem"] for p in result["problems"]]


# --- export_fix_session_set_profile ---------------------------------------------------------

def test_export_sends_the_profile_with_its_last_revision_and_saves_the_file(cloud, run_tool,
                                                                            tmp_path):
    cloud.on("POST", ALL, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(current_state()))
    target = tmp_path / "out" / "profile.xlsx"
    result = run_tool(server.export_fix_session_set_profile, SET, PROFILE, save_to=str(target))
    assert json.loads(cloud.requests[1].content) == {"profileId": PROFILE, "revision": REVISION}
    assert target.is_file() and result["savedBytes"] == target.stat().st_size
    assert result["revision"] == REVISION and "warning" not in result
    assert result["sheets"] == {"Parameters": 4, "Price bands": 5, "Execution delay": 2,
                                "Managed by Support (read-only)": 1}
    assert f"import_fix_session_set_profile({SET}, {PROFILE}, revision={REVISION}" in result["next"]


def test_export_of_an_older_revision_warns_and_of_another_sets_profile_is_refused(cloud,
                                                                                 run_tool):
    cloud.on("POST", ALL, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    older = run_tool(server.export_fix_session_set_profile, SET, PROFILE, revision=10800)
    assert "refuses a file of another revision" in older["warning"]
    other = run_tool(server.export_fix_session_set_profile, SET, 999)
    assert "is not a profile of session set 430" in other["error"]
    assert [p for p in paths(cloud) if p[1] == EXPORT] == [("POST", EXPORT)]


# --- import_fix_session_set_profile: what is refused before anything is sent ----------------

def test_import_refuses_a_missing_file_another_sets_profile_and_another_revision(cloud, run_tool,
                                                                                tmp_path):
    cloud.on("POST", ALL, json_body=profiles())
    missing = run_import(run_tool, str(tmp_path / "nothing.xlsx"))
    assert "no such file" in missing["error"] and cloud.requests == []
    path = write(tmp_path, current_state())
    assert "is not a profile of session set 430" in run_import(run_tool, path, 999)["error"]
    stale = run_import(run_tool, path, revision=10800)
    assert "Export it again" in stale["error"] and stale["lastRevision"] == REVISION
    assert {p[1] for p in paths(cloud)} == {ALL}


def test_import_refuses_what_the_cloud_would_misread(cloud, run_tool, tmp_path):
    reads_only(cloud)

    def refused(change):
        return problems(run_import(run_tool, write(tmp_path, edit(change))))

    moved = refused(lambda s: s["Parameters"][0].__setitem__(10, "Hedging"))
    assert "the columns are not the export's" in moved[0]
    support = refused(lambda s: cell(s, "Managed by Support (read-only)", "Default values",
                                     "Parameter value", "584"))
    assert "does not import this sheet" in support[0]
    foreign = refused(lambda s: s["Parameters"].append(
        ["NOSUCH", 5, None, None, None, None, "1", "1", "0", "0", 0, ""]))
    assert "not a symbol of this client" in foreign[0]
    twice = refused(lambda s: s["Parameters"].append(list(s["Parameters"][2])))
    assert "is in row 3 as well" in twice[0]
    half = refused(lambda s: cell(s, "Parameters", "XAUUSD", "Quote session", POOL))
    assert "skips the whole row" in half[0]
    emptied = refused(lambda s: [cell(s, "Parameters", "EURUSD", c, None)
                                 for c in PARAMETERS[2:6]])
    assert "write 'delete' in one of them" in emptied[0]
    on_defaults = refused(lambda s: cell(s, "Parameters", "Default values", "Quote session", POOL))
    assert "Default values row has no source" in on_defaults[0]
    spread = refused(lambda s: cell(s, "Parameters", "Default values",
                                    "Quote session Minimum Spread", "2"))
    assert "set per symbol only" in spread[0]
    assert ("POST", IMPORT) not in paths(cloud)


def test_rules_emptied_on_a_named_profile_are_refused(cloud, run_tool, tmp_path):
    cloud.on("POST", ALL, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(named_profile()))
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: s["Price bands"].__setitem__(1, ["EURUSD", None, None, None, None]),
        named_profile())), NAMED, revision=7)
    assert "reset_fix_session_set_parameter does" in problems(result)[0]


def test_a_deletion_needs_allow_deletes_and_a_dry_run_sends_nothing(cloud, run_tool, tmp_path):
    reads_only(cloud)
    path = write(tmp_path, edit(lambda s: (
        cell(s, "Parameters", "GBPUSD", "Trade session", "delete"),
        cell(s, "Parameters", "EURUSD", "Hedging multiplier", 50))))
    refused = run_import(run_tool, path)
    assert "allow_deletes=True" in refused["error"] and refused["deletes"] == 1
    dry = run_import(run_tool, path, dry_run=True)
    assert dry["dryRun"] is True and "need allow_deletes=True" in dry["note"]
    assert [(i["symbol"], i["column"], i["kind"]) for i in dry["plan"]["items"]] == [
        ("EURUSD", "Hedging multiplier", "change"), ("GBPUSD", "Source", "delete")]
    assert ("POST", IMPORT) not in paths(cloud)


def test_import_sends_nothing_when_the_file_changes_nothing(cloud, run_tool, tmp_path):
    prepare(cloud)
    result = run_import(run_tool, write(tmp_path, current_state()))
    assert result == {"ok": True, "note": "the file changes nothing - nothing was sent"}
    assert ("POST", IMPORT) not in paths(cloud)


# --- import_fix_session_set_profile: what is uploaded ---------------------------------------

def test_import_uploads_the_changed_rows_with_the_source_and_both_session_columns(
        cloud, run_tool, tmp_path):
    # The source columns are read by position; a Quote / Trade pair only when both are there.
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(lambda s: (
        cell(s, "Parameters", "EURUSD", "Quote session Bid Markup", "3"),
        cell(s, "Parameters", "XAUUSD", "Hedging multiplier", 50)))))
    fields, sheets = upload(cloud)
    assert fields == {"profileId": str(PROFILE), "revision": str(REVISION)}
    assert sheets == {"Parameters": [
        [*PARAMETERS[:6], "Quote session Bid Markup", "Trade session Bid Markup",
         "Hedging multiplier"],
        ["EURUSD", 5, POOL, "EURUSD", POOL, "EURUSD", "3", "0", 0],
        ["XAUUSD", 2, None, None, None, None, "0", "0", 50]]}


def test_import_uploads_another_changed_sheet_whole(cloud, run_tool, tmp_path):
    # The Cloud drops every price band of the profile before it reads the sheet.
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(
        lambda s: s["Price bands"].__setitem__(2, ["EURUSD", MODE, 100000, 1, None]))))
    _, sheets = upload(cloud)
    assert list(sheets) == ["Price bands"]
    assert sheets["Price bands"] == [
        BANDS, ["Default values", None, None, None, None], ["EURUSD", MODE, 100000, 1, None],
        ["GBPUSD", MODE, 100000, 2, None], ["GBPUSD", MODE, 500000, 4, None],
        ["XAUUSD", None, None, None, None]]


def test_a_new_source_and_a_symbol_taken_out_are_uploaded_with_allow_deletes(cloud, run_tool,
                                                                            tmp_path):
    prepare(cloud)
    run_import(run_tool, write(tmp_path, edit(lambda s: (
        [cell(s, "Parameters", "XAUUSD", c, v) for c, v in zip(
            PARAMETERS[2:6], (POOL, "XAUUSD", POOL, "XAUUSD"), strict=True)],
        cell(s, "Parameters", "GBPUSD", "Quote session", "delete")))), allow_deletes=True)
    _, sheets = upload(cloud)
    assert sheets["Parameters"] == [
        PARAMETERS[:6],
        ["GBPUSD", 5, "delete", "GBPUSD", POOL, "GBPUSD"],
        ["XAUUSD", 2, POOL, "XAUUSD", POOL, "XAUUSD"]]


def test_a_symbol_new_to_a_named_profile_is_checked_against_the_current_state(cloud, run_tool,
                                                                             tmp_path):
    cloud.on("POST", ALL, json_body=profiles())
    cloud.on("POST", EXPORT, json_body=link())
    cloud.on("GET", FILE, content=xlsx(named_profile()))      # the named profile's export
    cloud.on("GET", FILE, content=xlsx(current_state()))      # then the current state's
    row = ["GBPUSD", 5, None, None, None, None, "2", "2", None, None, None, None]
    known = run_import(run_tool, write(tmp_path, edit(
        lambda s: s["Parameters"].append(row), named_profile())), NAMED, revision=7, dry_run=True)
    assert [(i["symbol"], i["column"]) for i in known["plan"]["items"]] == [
        ("GBPUSD", "Quote session Bid Markup"), ("GBPUSD", "Trade session Bid Markup")]
    exports = [json.loads(r.content) for r in cloud.requests if r.url.path == EXPORT]
    assert exports == [{"profileId": NAMED, "revision": 7},
                       {"profileId": PROFILE, "revision": REVISION}]


# --- import_fix_session_set_profile: the report ---------------------------------------------

def test_import_reports_what_the_log_and_a_second_export_show(cloud, run_tool, tmp_path):
    def change(s):
        cell(s, "Parameters", "EURUSD", "Quote session Bid Markup", "3")
        cell(s, "Parameters", "EURUSD", "Hedging multiplier", 50)
        cell(s, "Parameters", "GBPUSD", "Base currency", "XXX")

    after = edit(lambda s: (cell(s, "Parameters", "EURUSD", "Quote session Bid Markup", "3"),
                            cell(s, "Parameters", "XAUUSD", "Hedging multiplier", 7)))
    prepare(cloud, after=after, log=[
        log_row("EURUSD", "BidMarkup", new="3"),
        log_row("GBPUSD", "BaseCurrency", "Failed", "Unknown currency"),
        log_row("XAUUSD", "HedgingMultiplier", new="7")])
    result = run_import(run_tool, write(tmp_path, edit(change)))
    assert result["ok"] is False and result["operationId"] == OPERATION
    assert result["revision"] == {"before": REVISION, "after": AFTER,
                                  "lastSavedRevision": REVISION}
    assert [(i["symbol"], i["column"]) for i in result["staged"]["items"]] == [
        ("EURUSD", "Quote session Bid Markup")]
    assert result["failed"]["items"][0]["message"] == "Unknown currency"
    assert [(i["symbol"], i["column"], i["now"]) for i in result["notLanded"]["items"]] == [
        ("EURUSD", "Hedging multiplier", "0")]
    assert result["otherChanges"]["items"] == [
        {"sheet": "Parameters", "symbol": "XAUUSD", "column": "Hedging multiplier",
         "from": "0", "now": "7"}]
    assert result["loggedOutsidePlan"]["items"][0]["fixSymbol"] == "XAUUSD"
    assert f"apply_fix_session_set_profile({SET}, {PROFILE}, revision=" in result["next"]
    assert "save_fix_session_set_profile(" not in result["next"]
    assert f"discard_fix_session_set_profile_changes({SET}, {PROFILE})" in result["undo"]


def test_an_import_that_lands_whole_is_ok(cloud, run_tool, tmp_path):
    def change(s):
        cell(s, "Parameters", "EURUSD", "Hedging multiplier", 50)
        cell(s, "Parameters", "GBPUSD", "Quote session", "delete")

    after = edit(lambda s: (cell(s, "Parameters", "EURUSD", "Hedging multiplier", 50),
                            [cell(s, "Parameters", "GBPUSD", c, None) for c in PARAMETERS[2:6]]))
    prepare(cloud, after=after, log=[log_row("EURUSD", "HedgingMultiplier", new="50"),
                                     log_row("GBPUSD", "VirtualLiquidityPool")])
    result = run_import(run_tool, write(tmp_path, edit(change)), allow_deletes=True)
    assert result["ok"] is True and result["failed"] == [] and result["notLanded"] == []
    assert [(i["symbol"], i["kind"]) for i in result["staged"]["items"]] == [
        ("EURUSD", "change"), ("GBPUSD", "delete")]


def test_an_import_that_stages_nothing_says_so(cloud, run_tool, tmp_path):
    prepare(cloud, after_last=REVISION, status=500, answer={"status": 500, "traceId": "t"})
    result = run_import(run_tool, write(tmp_path, edit(
        lambda s: cell(s, "Parameters", "EURUSD", "Hedging multiplier", 50))))
    assert result["ok"] is False and result["import"]["httpStatus"] == 500
    assert result["revision"]["after"] is None and "nothing was staged" in result["note"]
    assert "next" not in result


def test_the_source_in_force_shown_on_a_row_new_to_a_named_profile_is_no_change(cloud, run_tool,
                                                                               tmp_path):
    # The export of a named profile shows the source in force on every symbol
    # row it lists, whether the profile stages a source or not.
    row = ["GBPUSD", 5, None, None, None, None, "2", "2", None, None, None, None]
    shown = ["GBPUSD", 5, POOL, "GBPUSD", POOL, "GBPUSD", "2", "2", None, None, None, None]

    def run(details):
        cloud.requests.clear()
        cloud._answers.clear()
        cloud.on("POST", ALL, json_body=profiles())
        cloud.on("POST", ALL, json_body=profiles(named_last=8))
        cloud.on("POST", EXPORT, json_body=link())
        for sheets in (named_profile(), current_state(),
                       edit(lambda s: s["Parameters"].append(shown), named_profile())):
            cloud.on("GET", FILE, content=xlsx(sheets))
        cloud.on("POST", IMPORT, json_body={"operationId": OPERATION})
        cloud.on("POST", RESULT, json_body={"items": [log_row("GBPUSD", "BidMarkup", new="2")]})
        cloud.on("POST", DETAILS, json_body=details)
        return run_import(run_tool, write(tmp_path, edit(
            lambda s: s["Parameters"].append(row), named_profile())), NAMED, revision=7)

    clean = run(stored())
    assert clean["ok"] is True and clean["otherChanges"] == []
    assert ("POST", DETAILS) in paths(cloud)
    staged_source = run(stored("GBPUSD"))
    assert staged_source["ok"] is False
    assert {i["column"] for i in staged_source["otherChanges"]["items"]} == set(PARAMETERS[1:6])
