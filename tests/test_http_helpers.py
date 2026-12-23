"""The HTTP layer every tool goes through: PAT handling, error bodies, PAT hints."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import server

BRIDGES = "/api/v1/config/bridge/all"
ROOT = Path(server.__file__).resolve().parent


def test_request_carries_the_pat_as_bearer(cloud, run_tool):
    cloud.on("POST", BRIDGES, json_body={"items": []})
    run_tool(server.get_bridges)
    request = cloud.requests[0]
    assert str(request.url) == "https://cloud.example.test" + BRIDGES
    assert request.headers["authorization"] == "Bearer test-pat"


def test_missing_pat_names_the_variable_and_sends_nothing(cloud, monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "full", "")
    with pytest.raises(RuntimeError, match="YB_CLOUD_PAT_TOKEN"):
        asyncio.run(server.get_bridges())
    assert cloud.requests == []


def test_missing_address_names_the_variable_and_sends_nothing(cloud, monkeypatch):
    monkeypatch.setattr(server, "BASE_URL", "")
    with pytest.raises(RuntimeError, match="YB_CLOUD_BASE_URL"):
        asyncio.run(server.get_bridges())
    assert cloud.requests == []


HELPERS = pytest.mark.parametrize("call", [
    lambda: server._post(BRIDGES),
    lambda: server._post_status(BRIDGES),
    lambda: server._put(BRIDGES),
    lambda: server._put_status(BRIDGES),
    lambda: server._delete(BRIDGES),
    lambda: server._delete_status(BRIDGES),
    lambda: server._get_json(BRIDGES),
], ids=["post", "post_status", "put", "put_status", "delete", "delete_status", "get_json"])


@HELPERS
def test_every_helper_needs_the_address(cloud, monkeypatch, call):
    monkeypatch.setattr(server, "BASE_URL", "")
    with pytest.raises(RuntimeError, match="YB_CLOUD_BASE_URL"):
        asyncio.run(call())
    assert cloud.requests == []


def test_file_upload_needs_the_address_before_the_pat(cloud, monkeypatch, tmp_path):
    sheet = tmp_path / "rules.xlsx"
    sheet.write_bytes(b"PK\x03\x04xlsx")
    monkeypatch.setattr(server, "BASE_URL", "")
    monkeypatch.setitem(server.PAT_TOKENS, "full", "")
    with pytest.raises(RuntimeError, match="YB_CLOUD_BASE_URL"):
        asyncio.run(server._post_file(BRIDGES, str(sheet), {}))
    assert cloud.requests == []


def test_there_is_no_default_address():
    env = {k: v for k, v in os.environ.items() if k != "YB_CLOUD_BASE_URL"}
    shown = subprocess.run([sys.executable, "-c", "import server; print(repr(server.BASE_URL))"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.strip() == "''"


def test_the_address_is_read_once_at_import():
    env = dict(os.environ, YB_CLOUD_BASE_URL="http://cloud.example.test/dashboard")
    shown = subprocess.run([sys.executable, "-c", "import server; print(server.BASE_URL)"],
                           cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.strip() == "https://cloud.example.test"
    assert ("MCP-YBCloud: YB_CLOUD_BASE_URL is 'http://cloud.example.test/dashboard': "
            "http:// changed to https://; the path dropped.") in shown.stderr


def test_error_keeps_the_cloud_body(cloud):
    cloud.on("POST", BRIDGES, status=403, json_body={
        "title": "Forbidden",
        "detail": "User doesn't have required permission 'MTBridgeView'"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_bridges())
    message = str(raised.value)
    assert "403" in message and BRIDGES in message
    assert "User doesn't have required permission 'MTBridgeView'" in message
    assert "hint:" in message


def test_400_gets_no_pat_hint(cloud):
    cloud.on("POST", BRIDGES, status=400, json_body={"errors": {"bridgeId": ["required"]}})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_bridges())
    message = str(raised.value)
    assert '{"bridgeId":["required"]}' in message
    assert "hint:" not in message


def test_405_with_an_expired_pat_says_so_without_printing_it(cloud, monkeypatch, make_jwt):
    expired = make_jwt(exp=int(time.time()) - 3600, sub="someone")
    monkeypatch.setitem(server.PAT_TOKENS, "full", expired)
    cloud.on("POST", BRIDGES, status=405, headers={"location": "/account/login"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_bridges())
    message = str(raised.value)
    assert "PAT expired at" in message
    assert expired not in message and "someone" not in message


def test_pat_exp_reads_only_a_numeric_exp(make_jwt):
    assert server._pat_exp(make_jwt(exp=1_900_000_000)) == 1_900_000_000
    assert server._pat_exp(make_jwt(exp=True)) is None
    assert server._pat_exp(make_jwt(sub="no exp")) is None
    for not_a_jwt in ("", "test-pat", "a.b", "a.!!!.c"):
        assert server._pat_exp(not_a_jwt) is None


def test_expiry_warnings_cover_expired_and_soon_only(monkeypatch, make_jwt):
    now = 1_800_000_000
    day = 86400
    monkeypatch.setitem(server.PAT_TOKENS, "full", make_jwt(exp=now - 1))
    monkeypatch.setitem(server.PAT_TOKENS, "lp", make_jwt(exp=now + 5 * day))
    monkeypatch.setitem(server.PAT_TOKENS, "me", make_jwt(exp=now + 60 * day))
    lines = server._pat_expiry_warnings(now=now)
    assert len(lines) == 2
    assert "YB_CLOUD_PAT_TOKEN expired at" in lines[0]
    assert "YB_CLOUD_PAT_TOKEN_LP expires at" in lines[1] and "5.0 days" in lines[1]
    for token in server.PAT_TOKENS.values():
        assert all(token not in line for line in lines)


def test_delete_takes_a_timeout_like_post(cloud, monkeypatch):
    # A pool removal runs for minutes: _delete must not be pinned to 30 seconds.
    seen = []
    factory = server.httpx.AsyncClient          # the cloud fixture's client factory

    def client(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return factory(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    cloud.on("DELETE", "/x", json_body={})
    asyncio.run(server._delete("/x", {}, timeout=300.0))
    asyncio.run(server._delete("/x", {}))
    assert seen == [300.0, 30.0]
