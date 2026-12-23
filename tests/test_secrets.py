"""Secrets stay out of tool results, logs and token files.

The export link's signature must not reach the log or, once the file is saved, the chat;
a token file is readable by its owner only; no stray script sends the PAT outside the
server's own https rules.
"""

import json
import logging
import os
import pathlib
import stat

import pytest

import server

ROOT = pathlib.Path(__file__).resolve().parent.parent
FL_EXPORT = "/api/v1/config/floating-leverage/export"
SIGNED = "https://storage.example.test/exports/fl.xlsx?X-Goog-Signature=abc123&sig=abc123"
EXPORTED = {"originalFileName": "fl.xlsx", "contentType": "XLSX", "signedUrl": SIGNED}


def test_the_log_shows_each_request_without_its_query(cloud, run_tool, tmp_path, caplog):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    with caplog.at_level(logging.INFO, logger="httpx"):
        run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "fl.xlsx"))
    lines = [r.getMessage() for r in caplog.records if r.name == "httpx"]
    assert any(FL_EXPORT in line for line in lines), lines      # the request is still logged
    assert any("/exports/fl.xlsx?<query removed>" in line for line in lines), lines
    assert not [line for line in lines if "sig=" in line or "Signature" in line], lines


def test_a_saved_export_drops_the_signed_link(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", text="xlsx-bytes")
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "fl.xlsx"))
    assert result["savedTo"] == str(tmp_path / "fl.xlsx")
    assert "signedUrl" not in result and "sig=" not in json.dumps(result)


def test_an_export_without_save_to_keeps_the_link_the_person_needs(cloud, run_tool):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    assert run_tool(server.export_floating_leverage, 7, "mt5")["signedUrl"] == SIGNED


def test_a_failed_download_keeps_the_link(cloud, run_tool, tmp_path):
    cloud.on("POST", FL_EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/fl.xlsx", status=403, text="expired")
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(tmp_path / "fl.xlsx"))
    assert "saveError" in result and result["signedUrl"] == SIGNED


def test_the_query_filter_leaves_other_log_arguments_alone():
    keep = ("POST", "plain text?", 200, None)
    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, "%s %s %s %s", keep, None)
    server._NoQueryInLog().filter(record)
    assert record.args == keep


@pytest.mark.skipif(os.name == "nt", reason="Windows has no POSIX file modes")
@pytest.mark.parametrize("existing_mode", [None, 0o644])
def test_a_token_file_is_readable_by_its_owner_only(tmp_path, existing_mode):
    path = tmp_path / "token.json"
    if existing_mode is not None:
        path.write_text("old")
        os.chmod(path, existing_mode)
    server._write_secret_json(str(path), {"token": "t"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"token": "t"}


@pytest.mark.parametrize("writer", ["_fll", "_coverage", "_pat"])
def test_every_token_writer_uses_the_owner_only_file(cloud, run_tool, tmp_path, monkeypatch,
                                                     writer):
    seen = []
    real = server._write_secret_json
    monkeypatch.setattr(server, "_write_secret_json",
                        lambda path, data, **kw: (seen.append(path), real(path, data, **kw)))
    target = str(tmp_path / "token.json")
    if writer == "_fll":
        result = {"ok": True, "body": {"id": 1, "name": "P", "senderId": 9, "token": "t"}}
        server._fll_plugin_answer(result, target)
    elif writer == "_coverage":
        server._coverage_save_token({"coveragePluginId": 1, "name": "C", "senderId": "9",
                                     "token": "t"}, target)
    else:
        cloud.on("POST", "/api/v1/config/access/pat", json_body={"token": "a.e30.b"})
        run_tool(server.create_personal_access_token, "x", [1], "2026-10-14", target)
    assert seen == [target] and json.loads(pathlib.Path(target).read_text())["token"]


def test_the_security_guide_no_longer_warns_of_a_signed_link_in_the_log():
    text = (ROOT / "docs" / "SECURITY.md").read_text(encoding="utf-8")
    assert "signed download link" not in text
