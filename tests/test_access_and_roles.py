"""create_personal_access_token, and as_role on the floating-leverage read / export / import.

Both serve permission tests: a token whose role lacks a permission, and the FL tools
sending it. The request is {name, roles[], expires[, userId]} -> {token}.
"""

import json
import os
import subprocess
import sys

import httpx
import pytest

import server

PAT = "/api/v1/config/access/pat"
FL = "/api/v1/config/floating-leverage"


def test_pat_is_written_to_the_file_and_never_returned(cloud, run_tool, make_jwt, tmp_path):
    token = make_jwt(PatId="abc-123", exp=1791936000)
    cloud.on("POST", PAT, json_body={"token": token})
    out = tmp_path / "pat.json"
    result = run_tool(server.create_personal_access_token, "fl-no-perm", [42],
                      "2026-10-14", str(out))
    assert cloud.calls == [("POST", PAT, {"name": "fl-no-perm", "roles": [42],
                                          "expires": "2026-10-14"})]
    assert token not in json.dumps(result)
    assert result["created"] is True
    assert (result["patId"], result["exp"]) == ("abc-123", "2026-10-14 00:00:00 UTC")
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved == {"name": "fl-no-perm", "roles": [42], "expires": "2026-10-14",
                     "token": token}


def test_pat_without_save_to_sends_nothing(cloud, run_tool):
    result = run_tool(server.create_personal_access_token, "x", [1], "2026-10-14", "")
    assert "save_to is required" in result["error"]
    assert cloud.calls == []


def test_pat_with_a_missing_folder_sends_nothing(cloud, run_tool, tmp_path):
    result = run_tool(server.create_personal_access_token, "x", [1], "2026-10-14",
                      str(tmp_path / "nope" / "pat.json"))
    assert "does not exist" in result["error"]
    assert cloud.calls == []


def test_pat_refusal_is_returned_and_no_file_is_written(cloud, run_tool, tmp_path):
    cloud.on("POST", PAT, status=400, json_body={"title": "bad", "errors": {"Roles": ["x"]}})
    out = tmp_path / "pat.json"
    result = run_tool(server.create_personal_access_token, "x", [999], "2026-10-14", str(out))
    assert (result["created"], result["httpStatus"]) == (False, 400)
    assert result["body"]["errors"] == {"Roles": ["x"]}
    assert not out.exists()


def test_pat_in_an_odd_failed_answer_is_masked(cloud, run_tool, tmp_path):
    cloud.on("POST", PAT, status=500, json_body={"token": "secret-value", "status": 500})
    result = run_tool(server.create_personal_access_token, "x", [1], "2026-10-14",
                      str(tmp_path / "pat.json"))
    assert "secret-value" not in json.dumps(result)
    assert result["body"]["token"] == "***"


def test_pat_into_a_folder_sends_nothing(cloud, run_tool, tmp_path):
    result = run_tool(server.create_personal_access_token, "x", [1], "2026-10-14", str(tmp_path))
    assert "is a folder" in result["error"] and cloud.calls == []


def test_pat_that_could_not_be_written_says_to_revoke_it(cloud, run_tool, make_jwt, tmp_path,
                                                         monkeypatch):
    token = make_jwt(PatId="abc-123", exp=1791936000)
    cloud.on("POST", PAT, json_body={"token": token})

    def refuse(*args, **kwargs):
        raise PermissionError("denied")
    monkeypatch.setattr(server, "_write_secret_json", refuse)
    result = run_tool(server.create_personal_access_token, "x", [1], "2026-10-14",
                      str(tmp_path / "pat.json"))
    monkeypatch.undo()
    assert result["created"] is True and result["tokenSavedTo"] is None
    assert "revoke it" in result["saveError"] and token not in json.dumps(result)


@pytest.mark.parametrize("value, offered", [("", False), ("0", False), ("1", True)])
def test_the_token_tool_is_offered_only_for_permission_tests(value, offered):
    code = ("import asyncio, server; print('create_personal_access_token' in "
            "[t.name for t in asyncio.run(server.mcp.list_tools())])")
    env = {**os.environ, "YB_CLOUD_PERMISSION_TESTS": value}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                         check=True, cwd=os.path.dirname(os.path.abspath(server.__file__)))
    assert out.stdout.strip() == str(offered)


@pytest.fixture
def me_pat(monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "me", "me-pat")


def test_config_read_as_role_sends_that_pat_and_returns_a_refusal(cloud, run_tool, me_pat):
    cloud.on("POST", FL + "/config", status=403,
             json_body={"title": "Forbidden",
                        "detail": "User doesn't have required permission "
                                  "'MTBridgeFloatingLeverageRulesSetup'"})
    result = run_tool(server.get_floating_leverage_config, 1001, "Mt4", as_role="me")
    assert cloud.requests[0].headers["authorization"] == "Bearer me-pat"
    assert result["request"] == "config"
    assert result["httpStatus"] == 403
    assert "MTBridgeFloatingLeverageRulesSetup" in result["body"]["detail"]


def test_config_read_as_role_passes_an_allowed_answer_through(cloud, run_tool, me_pat):
    cloud.on("POST", FL + "/config", json_body={"rules": [], "symbolGroups": ["*A*"]})
    result = run_tool(server.get_floating_leverage_config, 1001, "Mt4", as_role="me")
    assert result["symbolGroups"] == ["*A*"]


def test_config_read_with_the_full_pat_still_raises(cloud, run_tool):
    cloud.on("POST", FL + "/config", status=403, json_body={"title": "Forbidden"})
    with pytest.raises(httpx.HTTPStatusError):
        run_tool(server.get_floating_leverage_config, 1001, "Mt4")


def test_export_as_role_returns_a_refusal(cloud, run_tool, me_pat):
    cloud.on("POST", FL + "/export", status=403, json_body={"title": "Forbidden"})
    result = run_tool(server.export_floating_leverage, 1001, "Mt4", as_role="me")
    assert (result["request"], result["httpStatus"]) == ("export", 403)
    assert cloud.requests[0].headers["authorization"] == "Bearer me-pat"


def test_import_as_role_sends_that_pat(cloud, run_tool, me_pat, tmp_path):
    xlsx = tmp_path / "f.xlsx"
    xlsx.write_bytes(b"PK\x03\x04")
    cloud.on("POST", FL + "/import", status=403, json_body={"title": "Forbidden"})
    result = run_tool(server.import_floating_leverage, 1001, str(xlsx), "Mt4", as_role="me")
    assert cloud.requests[0].headers["authorization"] == "Bearer me-pat"
    assert (result["httpStatus"], result["ok"]) == (403, False)


@pytest.mark.parametrize("tool,args", [
    (server.get_floating_leverage_config, (1001, "Mt4")),
    (server.export_floating_leverage, (1001, "Mt4")),
])
def test_unknown_role_is_refused_before_sending(cloud, run_tool, tool, args):
    with pytest.raises(RuntimeError, match="Unknown as_role"):
        run_tool(tool, *args, as_role="admin")
    assert cloud.calls == []
