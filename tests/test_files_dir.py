"""The folder for files (YB_CLOUD_FILES_DIR): where a relative path of a file tool lands.

Claude Desktop starts the `.mcpb` server in the extension's own folder, so the install form
sets this folder (Downloads by default). Without it - the stdio clients - a relative path
stays relative to the working directory, as before.
"""

import ast
import asyncio
import inspect
import os
import re

import pytest

import server

# A tool argument that names a file on the person's disk. date_to and the like are not.
FILE_ARG = re.compile(r"^(save_to|save_file_to|save_token_to|backup_to|file_path|output_path)$"
                      r"|_path$|_file$|_folder$|_dir$")

FL_EXPORT = "/api/v1/config/floating-leverage/export"
EXPORTED = {"originalFileName": "fl.xlsx", "contentType": "XLSX",
            "signedUrl": "https://storage.example.test/exports/fl.xlsx"}
COVERAGE_IMPORT = "/api/v1/config/coverage/settings/import"


def _file_args() -> dict[str, list[str]]:
    """Every tool with a file argument -> those arguments, in signature order."""
    tools = asyncio.run(server.mcp.list_tools())
    found = {}
    for tool in tools:
        names = [n for n in inspect.signature(getattr(server, tool.name)).parameters
                 if FILE_ARG.search(n)]
        if names:
            found[tool.name] = names
    return found


def test_the_file_tools_are_the_ones_we_know():
    # A new file tool joins this list and resolves its path first (next test).
    assert sorted(_file_args()) == sorted([
        "export_bridge_profile", "import_bridge_profile", "build_floating_leverage_rules_file",
        "export_floating_leverage", "import_floating_leverage", "set_floating_leverage_rules",
        "get_coverage_plugins", "register_coverage_plugin", "export_coverage_settings",
        "import_coverage_settings", "export_lp_symbols", "import_lp_symbols", "export_symbols",
        "update_symbols", "delete_symbols", "import_symbols", "export_lp_session_parameters",
        "export_fix_session_set_profile",
        "import_fix_session_set_profile", "register_floating_leverage_plugin",
        "get_floating_leverage_plugin_details", "export_lp_execution_timeouts",
        "import_lp_execution_timeouts"])


# create_personal_access_token is registered with YB_CLOUD_PERMISSION_TESTS=1 only.
@pytest.mark.parametrize("name, args", sorted(_file_args().items())
                         + [("create_personal_access_token", ["save_to"])])
def test_every_file_tool_resolves_its_paths_before_anything_else(name, args):
    function = ast.parse(inspect.getsource(getattr(server, name))).body[0]
    first = [ast.unparse(statement) for statement in function.body[1:1 + len(args)]]
    assert first == [f"{arg} = _local_path({arg})" for arg in args], (
        f"{name}: a relative path must land in the folder for files - start the body "
        "with `<arg> = _local_path(<arg>)` for each file argument")


@pytest.mark.parametrize("folder, path, expected", [
    ("", "a.xlsx", "a.xlsx"),                     # unset: as before
    ("${DOWNLOADS}", "a.xlsx", "a.xlsx"),         # not an absolute path: ignored
    ("ABS", "a.xlsx", os.path.join("ABS", "a.xlsx")),
    ("ABS", os.path.join("sub", "a.xlsx"), os.path.join("ABS", "sub", "a.xlsx")),
    ("ABS", "", ""),                              # no path given: nothing to resolve
])
def test_local_path(monkeypatch, tmp_path, folder, path, expected):
    absolute = str(tmp_path)
    monkeypatch.setattr(server, "FILES_DIR", folder.replace("ABS", absolute))
    monkeypatch.setattr(server, "FILES_DIR_DEFAULT", "")
    assert server._local_path(path) == expected.replace("ABS", absolute)


@pytest.mark.parametrize("folder", ["", "${DOWNLOADS}"])
def test_without_a_usable_folder_the_default_is_used(monkeypatch, tmp_path, folder):
    # The .mcpb's form stores its default "${DOWNLOADS}" as typed; the manifest's env
    # brings the real Downloads folder as YB_CLOUD_FILES_DIR_DEFAULT.
    monkeypatch.setattr(server, "FILES_DIR", folder)
    monkeypatch.setattr(server, "FILES_DIR_DEFAULT", str(tmp_path))
    assert server._local_path("a.xlsx") == os.path.join(str(tmp_path), "a.xlsx")
    assert server._startup_notes() == []  # the expected case says nothing at each start


def test_the_folder_of_the_form_wins_over_the_default(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path / "chosen"))
    monkeypatch.setattr(server, "FILES_DIR_DEFAULT", str(tmp_path / "downloads"))
    assert server._local_path("a.xlsx") == os.path.join(str(tmp_path / "chosen"), "a.xlsx")


def test_an_absolute_path_in_the_folder_is_used_as_it_is(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path / "files"))
    inside = str(tmp_path / "files" / "sub" / "a.xlsx")
    assert server._local_path(inside) == inside


def test_without_a_folder_any_path_is_used_as_it_is(monkeypatch, tmp_path):
    # The stdio clients: no folder for files, nothing to confine to.
    monkeypatch.setattr(server, "FILES_DIR", "")
    monkeypatch.setattr(server, "FILES_DIR_DEFAULT", "")
    for path in (str(tmp_path / "elsewhere" / "a.xlsx"), os.path.join("..", "a.xlsx")):
        assert server._local_path(path) == path


# Every way out of the folder: up with "..", another folder, a sibling whose name starts
# with the folder's (the startswith trap).
@pytest.mark.parametrize("path", [
    os.path.join("..", "a.xlsx"),
    os.path.join("sub", "..", "..", "a.xlsx"),
    "OUT/elsewhere/a.xlsx",
    "OUT/files2/a.xlsx",
])
def test_a_path_outside_the_folder_is_refused(monkeypatch, tmp_path, path):
    folder = tmp_path / "files"
    folder.mkdir()
    monkeypatch.setattr(server, "FILES_DIR", str(folder))
    path = path.replace("OUT", str(tmp_path)).replace("/", os.sep)
    with pytest.raises(ValueError, match="outside the folder for files") as raised:
        server._local_path(path)
    assert str(folder) in str(raised.value) and "nothing was read, written or sent" in str(
        raised.value)


def test_a_link_in_the_folder_that_leads_out_is_refused(monkeypatch, tmp_path):
    folder, elsewhere = tmp_path / "files", tmp_path / "elsewhere"
    folder.mkdir()
    elsewhere.mkdir()
    link = folder / "out"
    if os.name == "nt":  # a junction needs no administrator, unlike a symbolic link
        import _winapi
        _winapi.CreateJunction(str(elsewhere), str(link))
    else:
        link.symlink_to(elsewhere, target_is_directory=True)
    monkeypatch.setattr(server, "FILES_DIR", str(folder))
    with pytest.raises(ValueError, match="outside the folder for files"):
        server._local_path(os.path.join("out", "a.xlsx"))


def test_the_folder_check_is_made_before_anything_is_sent_or_read(cloud, run_tool,
                                                                 monkeypatch, tmp_path):
    folder = tmp_path / "files"
    folder.mkdir()
    secret = tmp_path / "secret.xlsx"
    secret.write_bytes(b"PK\x03\x04 not for the Cloud")
    monkeypatch.setattr(server, "FILES_DIR", str(folder))
    with pytest.raises(ValueError, match="outside the folder for files"):
        run_tool(server.import_coverage_settings, 144, str(secret))
    with pytest.raises(ValueError, match="outside the folder for files"):
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "a.xlsx"))
    assert cloud.requests == []
    assert not (tmp_path / "a.xlsx").exists()


def test_an_export_with_a_file_name_lands_in_the_folder(cloud, run_tool, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to="fl.xlsx")
    assert (tmp_path / "fl.xlsx").read_bytes() == b"xlsx-bytes"
    assert result["savedTo"] == str(tmp_path / "fl.xlsx")


def test_without_the_folder_a_file_name_lands_in_the_working_directory(cloud, run_tool,
                                                                      monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", "")
    monkeypatch.chdir(tmp_path)
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to="fl.xlsx")
    assert (tmp_path / "fl.xlsx").read_bytes() == b"xlsx-bytes"
    assert result["savedTo"] == "fl.xlsx"


def test_an_import_with_a_file_name_is_read_from_the_folder(cloud, run_tool, monkeypatch,
                                                           tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    (tmp_path / "settings.xlsx").write_bytes(b"PK\x03\x04-not-a-real-workbook")
    cloud.on("POST", COVERAGE_IMPORT, json_body={"items": [], "metaData": {"failed": 0}})
    run_tool(server.import_coverage_settings, 144, "settings.xlsx")
    assert b"PK\x03\x04-not-a-real-workbook" in cloud.requests[0].content


@pytest.mark.skipif(os.name != "nt", reason="elsewhere a path from / is a path of this computer")
@pytest.mark.parametrize("path", ["/home/claude/a.xlsx", "/mnt/user-data/outputs/a.xlsx",
                                  "\\reports\\a.xlsx"])
def test_a_path_of_the_chats_sandbox_is_refused_before_anything_is_sent(
        cloud, run_tool, monkeypatch, tmp_path, path):
    # Windows takes it as a folder at the root of the current drive: the export was written
    # to C:\\home\\claude and reported as saved.
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="not a path on this computer") as raised:
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=path)
    assert str(tmp_path) in str(raised.value) and "bare file name" in str(raised.value)
    assert cloud.requests == []


@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
@pytest.mark.parametrize("path", ["C:\\Reports\\a.xlsx", "C:/Reports/a.xlsx",
                                  "\\\\server\\share\\a.xlsx",
                                  "\\\\localhost\\c$\\Temp\\a.xlsx"])
def test_a_full_windows_path_outside_the_folder_is_refused(monkeypatch, tmp_path, path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="outside the folder for files"):
        server._local_path(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows ignores letter case in paths")
def test_the_folder_in_other_letter_case_is_the_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    other_case = str(tmp_path).upper() + "\\a.xlsx"
    assert server._local_path(other_case) == other_case


def test_a_folder_that_cannot_be_used_is_named_at_startup(monkeypatch):
    monkeypatch.setattr(server, "FILES_DIR_DEFAULT", "")
    monkeypatch.setattr(server, "FILES_DIR", "${DOWNLOADS}")
    [line] = server._startup_notes()
    assert "YB_CLOUD_FILES_DIR" in line and "${DOWNLOADS}" in line and "ignored" in line
    monkeypatch.setattr(server, "FILES_DIR", os.path.abspath("."))
    assert server._startup_notes() == []
    monkeypatch.setattr(server, "FILES_DIR", "")
    assert server._startup_notes() == []


# "~\\" is the home folder on Windows only: elsewhere a backslash is part of a file name.
@pytest.fixture
def home(monkeypatch, tmp_path):
    """A home folder of the test's own, with the folder for files in it (Downloads, as the
    .mcpb's default)."""
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(server, "FILES_DIR", str(home / "Downloads"))
    return home


@pytest.mark.parametrize("path", ["~/Downloads/a.xlsx"]
                         + (["~\\Downloads\\a.xlsx"] if os.name == "nt" else []))
def test_a_home_path_into_the_folder_is_expanded(home, path):
    assert server._local_path(path) == os.path.expanduser(path)
    assert "~" not in server._local_path(path)


@pytest.mark.parametrize("path", ["~/Reports/a.xlsx"] + (["~\\a.xlsx"] if os.name == "nt" else []))
def test_a_home_path_outside_the_folder_is_refused(home, path):
    with pytest.raises(ValueError, match="outside the folder for files"):
        server._local_path(path)


def test_a_file_name_that_starts_with_a_tilde_is_a_file_name(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "FILES_DIR", str(tmp_path))
    assert server._local_path("~a.xlsx") == os.path.join(str(tmp_path), "~a.xlsx")


def test_replacing_the_rules_uses_its_own_temporary_file_with_the_folder_set(
        cloud, run_tool, monkeypatch, tmp_path):
    # set_floating_leverage_rules builds the upload file in the temp folder when the
    # person names no save_file_to. That file is the server's own: the folder check is
    # for the person's paths, so it must not refuse it.
    folder = tmp_path / "files"
    folder.mkdir()
    monkeypatch.setattr(server, "FILES_DIR", str(folder))
    rules = [{"name": "Lev", "symbols": "*\\EURUSD.1", "groups": "*",
              "positionTiers": [{"position": 1000, "leverage": 100}]}]
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="old-rules")
    cloud.on("POST", "/api/v1/config/floating-leverage/import", json_body={
        "items": [{"status": "Success", "resource": {"rowNumber": 2, "name": "Lev"}}],
        "metaData": {"total": 1, "success": 1, "failed": 0}})
    cloud.on("POST", "/api/v1/config/floating-leverage/config",
             json_body={"rules": rules, "symbolGroups": []})
    result = run_tool(server.set_floating_leverage_rules, 7, rules, "Mt5",
                      backup_to="before.xlsx")
    assert "error" not in result
    assert result["import"]["ok"] is True
    assert (folder / "before.xlsx").read_bytes() == b"old-rules"
    assert [r.url.path for r in cloud.requests if "/api/" in r.url.path] == [
        FL_EXPORT, "/api/v1/config/floating-leverage/import",
        "/api/v1/config/floating-leverage/config"]


def test_replacing_the_rules_still_refuses_a_save_file_to_outside_the_folder(
        cloud, run_tool, monkeypatch, tmp_path):
    folder = tmp_path / "files"
    folder.mkdir()
    monkeypatch.setattr(server, "FILES_DIR", str(folder))
    with pytest.raises(ValueError, match="outside the folder for files"):
        run_tool(server.set_floating_leverage_rules, 7, [{"name": "Lev"}], "Mt5",
                 save_file_to=str(tmp_path / "sent.xlsx"))
    assert cloud.requests == []
