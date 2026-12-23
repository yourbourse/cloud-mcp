"""File handling: cells stay text, no file is replaced unasked, only real .xlsx files are
uploaded, and a signed link is fetched only over https, from a public host, capped.
"""

import ast
import inspect
import pathlib

import openpyxl
import pytest

import server

ROOT = pathlib.Path(__file__).resolve().parent.parent
FL = "/api/v1/config/floating-leverage"
FL_EXPORT = FL + "/export"
FL_IMPORT = FL + "/import"
FL_PLUGIN = FL + "/plugin"
TIMEOUTS_IMPORT = "/api/v1/config/liquidity-provider/trade-session/execution-timeout/import"
EXPORTED = {"originalFileName": "fl.xlsx", "contentType": "XLSX",
            "signedUrl": "https://storage.example.test/exports/fl.xlsx"}
XLSX_BYTES = b"PK\x03\x04 a workbook"


def _cells(path):
    sheet = openpyxl.load_workbook(path).worksheets[0]
    return {c.coordinate: c for row in sheet.iter_rows() for c in row}


# ---- formulas are written as text --------------------------------------------------

TEXTS = ['=HYPERLINK("https://example.test","x")', "=1+1", "=", " =1", "==x", "+1", "-1",
         "@SUM(A1)", "'=x"]


@pytest.mark.parametrize("text", TEXTS)
def test_a_rule_name_is_stored_as_the_text_typed(run_tool, tmp_path, text):
    path = tmp_path / "rules.xlsx"
    run_tool(server.build_floating_leverage_rules_file,
             [{"name": text, "symbols": "*\\EURUSD", "groups": "*",
               "positionTiers": [{"position": 10, "leverage": 100}], "priority": 3}], str(path))
    cells = _cells(path)
    [name] = [c for c in cells.values() if c.row == 2 and c.value == text]
    assert name.data_type == "s"
    # what the Cloud's import reads: the cached values, which a formula would not have
    values = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    assert text in [c.value for c in values[2]]


def test_numbers_stay_numbers(run_tool, tmp_path):
    path = tmp_path / "rules.xlsx"
    run_tool(server.build_floating_leverage_rules_file,
             [{"name": "=x", "symbols": "*", "groups": "*",
               "positionTiers": [{"position": 10, "leverage": 100}], "priority": 7}], str(path))
    row = [c for c in _cells(path).values() if c.row == 2]
    assert any(c.value == 7 and c.data_type == "n" for c in row)


def test_save_book_turns_every_formula_cell_into_text(tmp_path):
    book = openpyxl.Workbook()
    book.active.append(["=1+1", 5, "plain"])
    book.create_sheet("Second").append(["=WEBSERVICE(\"https://example.test\")"])
    server._save_book(book, str(tmp_path / "b.xlsx"))
    again = openpyxl.load_workbook(tmp_path / "b.xlsx")
    assert [c.data_type for c in again.worksheets[0][1]] == ["s", "n", "s"]
    assert again.worksheets[1]["A1"].value.startswith("=WEBSERVICE")
    assert again.worksheets[1]["A1"].data_type == "s"


def test_every_workbook_the_server_writes_goes_through_save_book():
    tree = ast.parse((ROOT / "server.py").read_text(encoding="utf-8"))
    saves = [(fn.name, node.lineno) for fn in ast.walk(tree)
             if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
             for node in ast.walk(fn)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr == "save"]
    assert [name for name, _ in saves] == ["_save_book"], saves


# ---- no file is replaced unasked ----------------------------------------------------

def test_an_export_to_an_existing_file_is_refused_before_anything_is_sent(cloud, run_tool,
                                                                         tmp_path):
    target = tmp_path / "fl.xlsx"
    target.write_bytes(b"keep me")
    with pytest.raises(ValueError, match="already exists"):
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(target))
    assert cloud.requests == [] and target.read_bytes() == b"keep me"


def test_overwrite_true_replaces_it(cloud, run_tool, tmp_path):
    target = tmp_path / "fl.xlsx"
    target.write_bytes(b"old")
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", content=XLSX_BYTES)
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(target),
                      overwrite=True)
    assert result["savedTo"] == str(target) and target.read_bytes() == XLSX_BYTES


def test_a_folder_is_never_a_target(cloud, run_tool, tmp_path):
    with pytest.raises(ValueError, match="is a folder"):
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path),
                 overwrite=True)
    assert cloud.requests == []


def test_the_same_name_in_other_letter_case_is_the_same_file_on_windows(cloud, run_tool,
                                                                       tmp_path):
    (tmp_path / "a.xlsx").write_bytes(b"x")
    if not (tmp_path / "A.xlsx").exists():
        pytest.skip("this file system tells A.xlsx from a.xlsx")
    with pytest.raises(ValueError, match="already exists"):
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "A.xlsx"))
    assert cloud.requests == []


def test_a_backup_over_an_existing_file_stops_the_replace(cloud, run_tool, tmp_path):
    backup = tmp_path / "before.xlsx"
    backup.write_bytes(b"an older backup")
    with pytest.raises(ValueError, match="already exists"):
        run_tool(server.set_floating_leverage_rules, 7, [{"name": "R"}], "Mt5",
                 backup_to=str(backup))
    assert cloud.requests == [] and backup.read_bytes() == b"an older backup"


def test_a_token_file_that_exists_is_refused_before_the_plugin_is_created(cloud, run_tool,
                                                                         tmp_path):
    token_file = tmp_path / "token.json"
    token_file.write_text("{}")
    with pytest.raises(ValueError, match="already exists"):
        run_tool(server.register_floating_leverage_plugin, "P", save_token_to=str(token_file))
    assert cloud.requests == []


@pytest.mark.parametrize("arg", ["save_to", "save_file_to", "save_token_to", "backup_to",
                                 "output_path"])
def test_every_tool_that_writes_a_file_takes_overwrite(arg):
    tools = [getattr(server, n) for n in dir(server)
             if inspect.iscoroutinefunction(getattr(server, n)) and not n.startswith("_")]
    for fn in tools:
        params = inspect.signature(fn).parameters
        if arg in params:
            assert "overwrite" in params, fn.__name__


# ---- only real .xlsx files are uploaded ---------------------------------------------

@pytest.mark.parametrize("name, content", [
    ("a.txt", XLSX_BYTES),            # not an .xlsx name
    ("a.xlsm", XLSX_BYTES),           # a macro workbook
    ("a.xlsx", b"just some text"),    # no ZIP signature
    ("a.xlsx", b""),                  # empty
])
def test_an_upload_that_is_not_an_xlsx_is_refused_even_without_the_local_check(
        cloud, run_tool, tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content)
    with pytest.raises(ValueError, match="nothing was sent"):
        run_tool(server.import_lp_execution_timeouts, 5, str(path), skip_local_check=True)
    assert [r for r in cloud.requests if r.url.path == TIMEOUTS_IMPORT] == []


def test_an_upper_case_extension_is_an_xlsx(cloud, run_tool, tmp_path):
    path = tmp_path / "A.XLSX"
    path.write_bytes(XLSX_BYTES)
    cloud.on("POST", FL_IMPORT, json_body={"items": [], "metaData": {"failed": 0}})
    run_tool(server.import_floating_leverage, 7, str(path), "Mt5")
    assert [r.url.path for r in cloud.requests] == [FL_IMPORT]


# ---- signed links: https, a public host, a size cap ----------------------------------

@pytest.mark.parametrize("link, reason", [
    ("http://storage.example.test/exports/fl.xlsx", "not https"),
    ("https://127.0.0.1/exports/fl.xlsx", "local or private"),
    ("https://[::1]/exports/fl.xlsx", "local or private"),
    ("https://10.0.0.1/exports/fl.xlsx", "local or private"),
    ("https://localhost/exports/fl.xlsx", "this computer"),
])
def test_a_link_that_is_not_https_or_points_inside_is_not_fetched(cloud, run_tool, tmp_path,
                                                                 link, reason):
    cloud.on("POST", FL_EXPORT, json_body=dict(EXPORTED, signedUrl=link))
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert reason in result["saveError"] and result["signedUrl"] == link
    assert [r.method for r in cloud.requests] == ["POST"]
    assert not (tmp_path / "f.xlsx").exists()


def test_a_redirect_to_http_is_not_followed(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", status=302,
             headers={"location": "http://storage.example.test/plain.xlsx"})
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert "not https" in result["saveError"]
    assert [r.url.path for r in cloud.requests] == [FL_EXPORT, "/exports/fl.xlsx"]


def test_a_redirect_within_https_is_followed(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", status=302,
             headers={"location": "https://storage.example.test/moved.xlsx"})
    cloud.on("GET", "/moved.xlsx", content=XLSX_BYTES)
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert result["savedBytes"] == len(XLSX_BYTES)


def test_too_many_redirects_are_refused(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", status=302,
             headers={"location": "https://storage.example.test/exports/fl.xlsx"})
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert "too many redirects" in result["saveError"]


def test_a_file_over_the_cap_is_refused_by_its_declared_size(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", content=XLSX_BYTES,
             headers={"content-length": str(server._DOWNLOAD_LIMIT + 1)})
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert "larger than 50 MB" in result["saveError"]
    assert not (tmp_path / "f.xlsx").exists()


def test_a_file_over_the_cap_is_refused_while_it_streams(cloud, run_tool, tmp_path,
                                                        monkeypatch):
    monkeypatch.setattr(server, "_DOWNLOAD_LIMIT", 10)
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", content=b"PK\x03\x04" + b"x" * 64)
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "f.xlsx"))
    assert "download refused" in result["saveError"]
    assert not (tmp_path / "f.xlsx").exists()


def test_the_cap_is_50_mb():
    assert server._DOWNLOAD_LIMIT >= 50 * 1024 * 1024

