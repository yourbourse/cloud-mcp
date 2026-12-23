"""The Claude Desktop extension (.mcpb) that scripts/build_mcpb.py builds.

That the manifest holds what Claude Desktop reads and no key the manifest spec (0.4) does
not have; that each install-form field feeds a variable server.py reads; that the address
and PAT fields say what the PAT article snapshot says; that the extension links to that
article; that the text customers see carries nothing internal; that the icon is a PNG of
the recommended size; and that the bundle holds exactly its five files. Offline: uv, which writes the bundle's lock, is not run here.
"""

import asyncio
import importlib.util
import json
import pathlib
import re
import struct
import tomllib
import zipfile

import pytest

import server
from test_recipes import INTERNAL

ROOT = pathlib.Path(__file__).resolve().parent.parent
PRIVACY = "https://example.test/privacy"
KB = "https://kb.example.test"

# The keys of manifest 0.4 (modelcontextprotocol/mcpb, schemas/mcpb-manifest-v0.4.schema.json).
TOP_KEYS = {"$schema", "manifest_version", "name", "display_name", "version", "description",
            "long_description", "author", "repository", "homepage", "documentation", "support",
            "icon", "icons", "screenshots", "localization", "server", "tools", "tools_generated",
            "prompts", "prompts_generated", "keywords", "license", "privacy_policies",
            "compatibility", "user_config", "_meta"}
REQUIRED = {"manifest_version", "name", "version", "description", "author", "server"}
FIELD_KEYS = {"type", "title", "description", "required", "default", "multiple", "sensitive",
              "min", "max"}
FIELD_TYPES = {"string", "number", "boolean", "directory", "file"}


def _builder():
    spec = importlib.util.spec_from_file_location("build_mcpb", ROOT / "scripts" / "build_mcpb.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build = _builder()


@pytest.fixture(scope="module")
def manifest():
    return build.manifest(ROOT, PRIVACY, KB)


def _article_path() -> str:
    return json.loads((ROOT / "connector" / "mcpb-user-config.json").read_text(
        encoding="utf-8"))["source"]["path"]


def test_the_manifest_has_what_claude_desktop_reads(manifest):
    assert REQUIRED <= set(manifest) <= TOP_KEYS
    assert manifest["manifest_version"] == "0.4"
    assert set(manifest["author"]) == {"name"}
    assert manifest["server"]["type"] == "uv"
    assert (ROOT / manifest["server"]["entry_point"]).is_file()
    config = manifest["server"]["mcp_config"]
    assert set(config) <= {"command", "args", "env", "platform_overrides"}
    assert config["command"] == "uv"
    assert config["args"][-1] == manifest["server"]["entry_point"]
    assert "${__dirname}" in config["args"]


def test_the_version_is_the_projects(manifest):
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert manifest["version"] == project["version"]


def test_each_field_feeds_a_variable_server_py_reads(manifest):
    env = manifest["server"]["mcp_config"]["env"]
    assert env == {**{var: f"${{user_config.{key}}}" for key, var in build._FIELDS.items()},
                   "YB_CLOUD_FILES_DIR_DEFAULT": "${DOWNLOADS}"}
    assert set(build._FIELDS) == set(manifest["user_config"])
    source = (ROOT / "server.py").read_text(encoding="utf-8")
    for var in env:
        assert f'os.environ.get("{var}"' in source, var


def test_the_fields_keep_to_the_spec(manifest):
    for key, field in manifest["user_config"].items():
        assert set(field) <= FIELD_KEYS, key
        assert {"type", "title", "description"} <= set(field), key
        assert field["type"] in FIELD_TYPES, key


def test_the_address_and_pat_say_what_the_pat_article_says(manifest):
    texts = json.loads((ROOT / "connector" / "mcpb-user-config.json").read_text(
        encoding="utf-8"))["userConfig"]
    by_var = {var: key for key, var in build._FIELDS.items()}
    for var, text in texts.items():
        field = manifest["user_config"][by_var[var]]
        assert (field["title"], field["description"]) == (text["title"], text["description"])


def test_the_pat_is_sensitive_and_required(manifest):
    fields = manifest["user_config"]
    assert fields["personal_access_token"]["sensitive"] is True
    assert fields["personal_access_token"]["required"] is True
    assert fields["cloud_address"]["required"] is True
    assert not fields["cloud_address"].get("sensitive")


def test_the_folder_for_files_defaults_to_downloads(manifest):
    folder = manifest["user_config"]["files_folder"]
    assert (folder["type"], folder["default"]) == ("directory", "${DOWNLOADS}")
    # Not required: a required field with a default the form does not store would keep
    # the extension from starting.
    assert folder["required"] is False


def test_read_only_mode_is_a_checkbox_left_off(manifest):
    field = manifest["user_config"]["read_only"]
    assert (field["type"], field["default"], field["required"]) == ("boolean", False, False)
    # Desktop passes it as "true" / "false": both must be words the server knows.
    assert {"true", "false"} <= server_values()


def server_values() -> set[str]:
    import server
    return server._READ_ONLY_ON | server._READ_ONLY_OFF


def test_the_manifest_lists_every_tool_even_with_read_only_set():
    # In a fresh interpreter: server.py reads the variable at its first import.
    import os
    import subprocess
    import sys
    code = ("import pathlib, sys; sys.path.insert(0, 'scripts'); import build_mcpb; "
            "print(len(build_mcpb.tool_names(pathlib.Path('.'))))")
    counts = []
    for value in ("", "1"):
        env = {**os.environ, "YB_CLOUD_READ_ONLY": value}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                             text=True, check=True, cwd=ROOT)
        counts.append(out.stdout.strip().splitlines()[-1])
    assert counts[0] == counts[1]


def test_the_extension_links_to_the_pat_article(manifest):
    article = KB + _article_path()
    # Claude Desktop labels documentation itself; the last paragraph's link has our words.
    assert manifest["documentation"] == article
    last = manifest["long_description"].split("\n\n")[-1]
    assert last == f"Need help issuing a PAT? [More details in the knowledge base]({article})"


def test_a_trailing_slash_on_the_knowledge_base_makes_no_double_slash():
    assert build.manifest(ROOT, PRIVACY, KB + "/")["documentation"] == KB + _article_path()


def _customer_text(manifest) -> str:
    fields = [f[k] for f in manifest["user_config"].values() for k in ("title", "description")]
    # The article's address is the setting and the snapshot's path (checked above); the
    # number in its path is no stand's id.
    text = manifest["long_description"].replace(manifest["documentation"], "")
    return "\n".join([manifest["display_name"], manifest["description"], text,
                      manifest["author"]["name"], *manifest["keywords"], *fields])


@pytest.mark.parametrize("what", sorted(INTERNAL))
def test_the_text_customers_see_carries_nothing_internal(manifest, what):
    assert re.findall(INTERNAL[what], _customer_text(manifest)) == [], what


def test_the_tool_list_is_the_servers(manifest):
    names = [tool.name for tool in asyncio.run(server.mcp.list_tools())]
    assert [tool["name"] for tool in manifest["tools"]] == names
    assert manifest["tools_generated"] is False


def test_the_python_range_is_the_one_ci_tests():
    # CI tests the Python versions in the repository workflow.
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    tested = re.search(r"python-version:\s*\[([^\]]*)\]", ci).group(1)
    newest = max(tuple(map(int, v.strip(' "').split("."))) for v in tested.split(","))
    assert build._PYTHON_BELOW == f"{newest[0]}.{newest[1] + 1}"
    lower = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"]["requires-python"]
    assert build.requires_python(ROOT) == f"{lower},<{build._PYTHON_BELOW}"


def test_the_runtime_range_matches_the_bundles_pyproject(manifest):
    bundled = tomllib.loads(build.bundle_pyproject(ROOT))["project"]
    assert manifest["compatibility"]["runtimes"]["python"] == bundled["requires-python"]


@pytest.mark.parametrize("url", ["", "http://example.test/privacy", "example.test/privacy"])
def test_no_manifest_without_an_https_privacy_policy(url):
    with pytest.raises(ValueError, match=build.PRIVACY_SETTING):
        build.manifest(ROOT, url, KB)


@pytest.mark.parametrize("url", ["", "http://kb.example.test", "kb.example.test"])
def test_no_manifest_without_an_https_knowledge_base(url):
    with pytest.raises(ValueError, match=build.KB_SETTING):
        build.manifest(ROOT, PRIVACY, url)


def test_the_privacy_policy_is_the_setting(manifest):
    assert manifest["privacy_policies"] == [PRIVACY]


@pytest.mark.parametrize("name", ["PRIVACY_SETTING", "KB_SETTING"])
def test_a_setting_is_read_from_the_environment_then_dot_env(monkeypatch, tmp_path, name):
    name = getattr(build, name)
    monkeypatch.delenv(name, raising=False)
    assert build.setting(tmp_path, name) == ""
    (tmp_path / ".env").write_text(f'OTHER=1\n{name}="https://example.test/a"\n',
                                   encoding="utf-8")
    assert build.setting(tmp_path, name) == "https://example.test/a"
    monkeypatch.setenv(name, "https://example.test/other")
    assert build.setting(tmp_path, name) == "https://example.test/other"


def test_the_bundles_pyproject_keeps_the_dependencies_and_nothing_else():
    repo = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    bundled = tomllib.loads(build.bundle_pyproject(ROOT))
    # No build system: uv installs the dependencies and does not build the project.
    assert set(bundled) == {"project"}
    assert set(bundled["project"]) == {"name", "version", "description", "requires-python",
                                       "dependencies"}
    assert bundled["project"]["dependencies"] == repo["project"]["dependencies"]


def _built(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    build.stage(ROOT, folder, PRIVACY, KB)
    (folder / "uv.lock").write_text("version = 1\n", encoding="utf-8")  # uv's, at build time
    return build.pack(folder, tmp_path / f"{name}.mcpb")


def test_the_guides_link_to_the_file_the_build_writes(manifest):
    link = f"/yourbourse/cloud-mcp/releases/latest/download/{build.file_name(manifest)}"
    for guide in ("README.md", "docs/CLAUDE_DESKTOP_SETUP.md"):
        assert f"{link})" in (ROOT / guide).read_text(encoding="utf-8"), guide


def test_the_bundle_holds_exactly_its_files(tmp_path):
    with zipfile.ZipFile(_built(tmp_path, "a")) as archive:
        assert sorted(archive.namelist()) == sorted(build.BUNDLE_FILES)
        assert archive.read("server.py") == (ROOT / "server.py").read_bytes()
        assert json.loads(archive.read("manifest.json"))["server"]["type"] == "uv"


def test_the_icon_is_a_512_px_png_with_transparency(manifest):
    # Claude Desktop reads only a PNG inside the bundle, named by a path relative to the
    # manifest; the mcpb CLI recommends 512 x 512.
    assert manifest["icon"] == "icon.png"
    data = (ROOT / "connector" / manifest["icon"]).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR"
    width, height, _depth, colour = struct.unpack(">IIBB", data[16:26])
    assert (width, height) == (512, 512)
    assert colour == 6  # RGBA: a background of its own would show as a square in dark mode


def test_the_bundle_carries_the_icon(tmp_path):
    with zipfile.ZipFile(_built(tmp_path, "a")) as archive:
        assert archive.read("icon.png") == (ROOT / "connector" / "icon.png").read_bytes()


def test_the_same_files_make_the_same_bundle(tmp_path):
    assert _built(tmp_path, "a").read_bytes() == _built(tmp_path, "b").read_bytes()
