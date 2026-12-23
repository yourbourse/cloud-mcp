"""The error classifier (_error_hint): what an error answer of the Cloud means, row by row.

The portal replays an error answered without a body to its GET-only error page, so a route
the build lacks (C1), a PAT the Cloud revoked (C3) and the rate limit (C6) all arrive as an
empty 405, and a refused token (C2) as a 405 that redirects to the login page. Each row of
that decision table gets its own hint here; C1 and C3, which answer alike, are told apart by
the Cloud's public API spec, and without it by one read with the same token.
"""

import asyncio
import json

import httpx
import pytest

import server

CONFIG_V2, CONFIG_V1 = "/api/v2.0/configuration.json", "/api/v1.0/configuration.json"
REPORT_V2 = "/api/v2.0/reporting.json"
BRIDGES = "/api/v1/config/bridge/all"            # also the probe: a read every build has
SETS = "/api/v1/config/fix-session-set/all"
HEDGING_V1 = "/api/v1/config/fix-session/hedging"
HEDGING_V2 = "/api/v2/config/fix-session/hedging"
FL_CONFIG = "/api/v1/config/floating-leverage/config"
FL_PLUGINS = "/api/v1/config/floating-leverage/plugin/all"
FL_PLUGIN_STATUS = "/api/v1/config/floating-leverage/plugin/status"
MARKOUTS = "/api/v1/report/markouts/aggregated"
EMPTY_405 = {"status": 405, "headers": {"allow": "GET"}}
LOGIN = {"allow": "GET", "location": "https://cloud.example.test/account/login?ReturnUrl=%2Fapi"}

C1 = "this Cloud build has no"
C3 = "the Cloud did not accept the PAT: it was revoked"


def error_of(call) -> str:
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(call())
    return str(raised.value)


def requests_to(cloud, path):
    return [r for r in cloud.requests if r.url.path == path]


# --- C1 / C3: an empty 404 / 405 with no login redirect -----------------------------------

def test_a_route_the_spec_does_not_list_is_missing_from_this_build(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {BRIDGES}")
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert f"{C1} POST {SETS} - it is older than this tool" in message
    assert "spec does not list the route" in message
    assert "PAT" not in message
    # The spec is public and read without the PAT: a refused PAT must not break the check.
    [spec_get] = requests_to(cloud, CONFIG_V2)
    assert "authorization" not in spec_get.headers
    assert [r.url.path for r in cloud.requests] == [SETS, CONFIG_V2]   # no probe


def test_an_empty_404_is_read_the_same_way(cloud):
    cloud.on("POST", SETS, status=404)
    cloud.serve_spec("configuration", f"POST {BRIDGES}")
    assert f"{C1} POST {SETS}" in error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))


@pytest.mark.contract_exempt   # an empty PUT body: only the classifier's answer is under test
def test_a_path_the_spec_lists_for_another_method_only_is_missing(cloud):
    cloud.on("PUT", FL_CONFIG, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {FL_CONFIG}")
    assert f"{C1} PUT {FL_CONFIG}" in error_of(lambda: server._put(FL_CONFIG, {}))


def test_a_route_the_spec_lists_means_the_pat_was_refused(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {SETS}")
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert C3 in message and "install a new PAT" in message
    assert f"this Cloud's API spec lists POST {SETS}" in message
    assert C1 not in message


def test_a_report_route_is_looked_up_in_the_report_document(cloud):
    cloud.on("POST", MARKOUTS, **EMPTY_405)
    cloud.serve_spec("reporting", "POST /api/v1/report/trade-blotter")
    assert f"{C1} POST {MARKOUTS}" in error_of(lambda: server._post(MARKOUTS, {}))
    assert [r.url.path for r in cloud.requests] == [MARKOUTS, REPORT_V2]


def test_an_older_build_without_the_v2_document_is_read_at_v1(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("GET", CONFIG_V2, status=404, text="<html>Not Found</html>")
    cloud.on("GET", CONFIG_V1, json_body={"paths": {BRIDGES: {"post": {}}}})
    assert f"{C1} POST {SETS}" in error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))


async def listed(method, path):
    return await server._route_listed(method, path)


def test_a_route_is_matched_against_the_specs_templates(cloud):
    cloud.serve_spec("configuration", "DELETE /api/v1/config/liquidity-provider/{id}",
                     f"POST {BRIDGES}")
    assert asyncio.run(listed("DELETE", "/api/v1/config/liquidity-provider/50002"))
    assert not asyncio.run(listed("DELETE", "/api/v1/config/liquidity-provider/50002/x"))
    assert not asyncio.run(listed("POST", "/api/v1/config/liquidity-provider/50002"))
    # The Cloud's routing ignores case and a trailing slash.
    assert asyncio.run(listed("post", "/API/v1/config/Bridge/All/"))
    assert [r.url.path for r in cloud.requests] == [CONFIG_V2]      # read once, then cached


def test_the_spec_is_read_once_for_several_errors(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {BRIDGES}")
    for _ in range(3):
        error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert len(requests_to(cloud, CONFIG_V2)) == 1


# --- without the spec: one read with the same token ----------------------------------------

@pytest.mark.parametrize("probe, expected", [
    ({"json_body": {"items": []}}, C1),
    ({"status": 403, "json_body": {"detail": "User doesn't have required permission 'X'"}}, C1),
    (EMPTY_405, C3),
    ({"status": 405, "headers": LOGIN}, C3),
    ({"status": 401}, C3),
])
def test_without_the_spec_a_read_with_the_same_token_decides(cloud, probe, expected):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("GET", CONFIG_V2, status=500, json_body={"title": "Application error."})
    cloud.on("POST", BRIDGES, **probe)
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert expected in message
    assert "its API spec could not be read (HTTPStatusError)" in message
    assert [(c[0], c[1], c[2]) for c in cloud.calls][-1] == ("POST", BRIDGES, {})


def test_the_probe_carries_the_token_of_the_failed_request(cloud, monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "lp", "lp-pat")
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("GET", CONFIG_V2, status=500, json_body={})
    cloud.on("POST", BRIDGES, json_body={"items": []})
    result = asyncio.run(server._post_status(SETS, {"skip": 0, "take": 1}, as_role="lp"))
    assert C1 in result["hint"]
    [probe] = requests_to(cloud, BRIDGES)
    assert probe.headers["authorization"] == "Bearer lp-pat"


def test_the_probe_is_made_once_for_several_errors(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("GET", CONFIG_V2, status=500, json_body={})
    cloud.on("POST", BRIDGES, json_body={"items": []})
    for _ in range(3):
        error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert len(requests_to(cloud, BRIDGES)) == 1


@pytest.mark.parametrize("probe", [
    {"status": 500, "json_body": {"title": "Application error."}},
    {"status": 405, "headers": {"retry-after": "30"}},
])
def test_when_neither_check_can_tell_both_causes_are_named(cloud, probe):
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("GET", CONFIG_V2, status=500, json_body={})
    cloud.on("POST", BRIDGES, **probe)
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert f"either {C1} POST {SETS}" in message
    assert "or the Cloud did not accept the PAT" in message
    assert "If get_bridges works, the route is missing" in message


def test_a_probe_that_cannot_reach_the_cloud_names_both_causes(cloud, monkeypatch):
    cloud.on("POST", SETS, **EMPTY_405)

    async def no_spec(method, path):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(server, "_route_listed", no_spec)
    real = cloud.handler

    def handler(request):
        if request.url.path == BRIDGES:
            raise httpx.ConnectError("down", request=request)
        return real(request)

    monkeypatch.setattr(cloud, "handler", handler)
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert "could not be told apart: its API spec could not be read (ConnectError); " \
           "the test read failed (ConnectError)" in message


def test_a_route_the_spec_does_not_list_although_it_works_is_probed(cloud, monkeypatch):
    monkeypatch.setattr(server, "_SPEC_UNLISTED", {("POST", SETS)})
    cloud.on("POST", SETS, **EMPTY_405)
    cloud.on("POST", BRIDGES, **EMPTY_405)
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert C3 in message and "refused the same way" in message
    assert requests_to(cloud, CONFIG_V2) == []


# --- C6: the rate limit ------------------------------------------------------------------

@pytest.mark.parametrize("status", [405, 429])
def test_the_rate_limit_says_how_long_to_wait(cloud, status):
    cloud.on("POST", BRIDGES, status=status, headers={"allow": "GET", "retry-after": "42"})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert f"the Cloud rate-limited this call (its 429 arrives as {status}): wait 42 s" in message
    assert "a write is not repeated before its result is read back" in message
    assert [r.url.path for r in cloud.requests] == [BRIDGES]          # no spec, no probe


# --- C2: a refused token -----------------------------------------------------------------

@pytest.mark.parametrize("challenge, reason", [
    ("Bearer token is not provided", "no usable token reached the Cloud"),
    ('Bearer token is not provided, error="invalid_token"',
     "the Cloud could not read it as a token - copy the PAT again, whole"),
    ('Bearer token is not provided, error="invalid_token", '
     'error_description="The signature key was not found"',
     "the PAT was not issued by the Cloud at https://cloud.example.test, or was damaged"),
    ('Bearer error="invalid_token", error_description="The token expired at \'10/01/2026\'"',
     "the Cloud says the PAT expired (The token expired at '10/01/2026')"),
    ('Bearer error="invalid_token", error_description="Something else"',
     "the Cloud says: Something else"),
])
def test_a_refused_token_says_why_from_the_challenge(cloud, challenge, reason):
    cloud.on("POST", BRIDGES, status=405, headers={**LOGIN, "www-authenticate": challenge})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "405 redirects to /account/login, so the Cloud did not accept the PAT" in message
    assert reason in message
    assert [r.url.path for r in cloud.requests] == [BRIDGES]


def test_a_refused_token_without_a_challenge_keeps_the_general_hint(cloud):
    cloud.on("POST", BRIDGES, status=405, headers=LOGIN)
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "did not accept the PAT (no exp readable) - check it is valid and meant for " \
           "https://cloud.example.test" in message


def test_a_401_is_a_refused_token_too(cloud):
    cloud.on("POST", SETS, status=401, headers={
        "www-authenticate": 'Bearer error="invalid_token", '
                            'error_description="The signature key was not found"'})
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert "the Cloud did not accept the PAT (no exp readable) - the PAT was not issued" in message
    assert requests_to(cloud, CONFIG_V2) == []


# --- answers that carry their reason -----------------------------------------------------

def test_a_404_that_names_its_cause_gets_no_hint(cloud):
    cloud.on("POST", SETS, status=404, json_body={"title": "Not Found",
                                                  "detail": "Requested resource not found"})
    message = error_of(lambda: server._post(SETS, {"skip": 0, "take": 1}))
    assert "Requested resource not found" in message and "hint:" not in message
    assert [r.url.path for r in cloud.requests] == [SETS]


@pytest.mark.parametrize("status", [400, 415])
def test_a_refused_body_gets_no_hint(cloud, status):
    cloud.on("POST", BRIDGES, status=status, json_body={"title": "Unsupported Media Type"})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "Unsupported Media Type" in message and "hint:" not in message


@pytest.mark.parametrize("status", [301, 308])
def test_an_http_address_is_told_to_use_https(cloud, monkeypatch, status):
    monkeypatch.setattr(server, "BASE_URL", "http://cloud.example.test")
    cloud.on("POST", BRIDGES, status=status, text="Moved",
             headers={"location": "https://cloud.example.test" + BRIDGES})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "the Cloud answers only at https:// - set the Cloud address to " \
           "https://cloud.example.test (YB_CLOUD_BASE_URL)" in message


def test_an_empty_405_outside_the_api_keeps_the_pat_hint(cloud):
    cloud.on("POST", "/x", **EMPTY_405)
    message = error_of(lambda: server._post("/x"))
    assert "405 can also mean an invalid or expired PAT" in message
    assert [r.url.path for r in cloud.requests] == ["/x"]


def test_a_403_no_access_names_the_role_not_an_expired_pat(cloud):
    cloud.on("POST", BRIDGES, status=403,
             json_body={"title": "Access denied", "status": 403, "detail": "No access"})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "the PAT works" in message and "outside the PAT's role" in message
    assert 'get_faq("empty_list")' in message and "expired" not in message


def test_a_403_that_names_a_permission_names_the_role_not_an_expired_pat(cloud):
    cloud.on("POST", BRIDGES, status=403,
             json_body={"detail": "User doesn't have required permission 'MTBridgeView'"})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "its role lacks the permission" in message and "expired" not in message


def test_a_403_without_a_reason_keeps_the_general_hint(cloud):
    cloud.on("POST", BRIDGES, status=403)
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "403 can also mean an invalid or expired PAT" in message


def test_the_classifier_never_hides_the_error(cloud, monkeypatch):
    def broken(response):
        raise RuntimeError("bug")

    monkeypatch.setattr(server, "_auth_hint", broken)
    cloud.on("POST", BRIDGES, status=403, json_body={"detail": "No access"})
    message = error_of(lambda: server._post(BRIDGES, {}))
    assert "403 Forbidden for POST" in message and "No access" in message


# --- every helper gets the same hint -----------------------------------------------------

STATUS_HELPERS = pytest.mark.parametrize("method, call", [
    ("POST", lambda: server._post_status(SETS, {"skip": 0, "take": 1})),
    ("PUT", lambda: server._put_status(SETS, {})),
    ("DELETE", lambda: server._delete_status(SETS, {})),
], ids=["post_status", "put_status", "delete_status"])


@STATUS_HELPERS
@pytest.mark.contract_exempt   # PUT / DELETE on a POST route: the case under test
def test_the_status_helpers_return_the_hint(cloud, method, call):
    cloud.on(method, SETS, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {BRIDGES}")
    result = asyncio.run(call())
    assert result["httpStatus"] == 405 and result["ok"] is False
    assert result["hint"].startswith(f"{C1} {method} {SETS}")


def test_an_upload_returns_the_hint(cloud, tmp_path):
    sheet = tmp_path / "rules.xlsx"
    sheet.write_bytes(b"PK\x03\x04xlsx")
    path = "/api/v1/config/floating-leverage/import"
    cloud.on("POST", path, **EMPTY_405)
    cloud.serve_spec("configuration", f"POST {path}")
    result = asyncio.run(server._post_file(path, str(sheet), {"componentId": 1,
                                                                "serverType": "Mt5"}))
    assert C3 in result["hint"]


def test_a_success_gets_no_hint(cloud):
    cloud.on("POST", SETS, status=202)
    assert asyncio.run(server._post_status(SETS, {"skip": 0, "take": 1})) == {
        "httpStatus": 202, "ok": True}


# --- the tools a supported Cloud may lack: C1 and C3 each ---------------------------------

FL_READ = {"rules": [], "symbolGroups": ["*G*"]}
FL_PLUGIN = "/api/v1/config/floating-leverage/plugin"
FL_PLUGIN_DETAILS = FL_PLUGIN + "/details"
FL_FORCE_UPDATE = "/api/v1/config/floating-leverage/rule/force-update"


def run_sets(cloud):
    cloud.on("POST", SETS, **EMPTY_405)
    return error_of(lambda: server.get_fix_session_sets())


def run_hedging_v2_get(cloud):
    cloud.on("POST", HEDGING_V2, **EMPTY_405)
    return error_of(lambda: server.get_fix_session_hedging_v2(448, "ACME_t"))


def run_hedging_v2_set(cloud):
    # The result keeps the hint of the PUT; its before / after reads keep only the body.
    cloud.on("POST", HEDGING_V2, **EMPTY_405)
    cloud.on("PUT", HEDGING_V2, **EMPTY_405)
    out = asyncio.run(server.set_fix_session_hedging_v2(448, "ACME_t", login=[], group=[]))
    return json.loads(out)["result"]["hint"]


def run_fl_config(cloud):
    cloud.on("POST", FL_CONFIG, json_body=FL_READ)
    cloud.on("PUT", FL_CONFIG, **EMPTY_405)
    out = asyncio.run(server.set_floating_leverage_config(259, "Mt5", add_groups=["*H*"]))
    return json.loads(out)["result"]["hint"]


def run_fl_plugins(cloud):
    cloud.on("POST", FL_PLUGINS, **EMPTY_405)
    cloud.on("POST", FL_PLUGIN_STATUS, **EMPTY_405)
    refused = json.loads(asyncio.run(server.get_floating_leverage_plugins()))["refused"]
    assert [r["request"] for r in refused] == ["plugin/all", "plugin/status"]
    return " || ".join(r["hint"] for r in refused)


def hint_of(call) -> str:
    return json.loads(asyncio.run(call()))["hint"]


def run_fl_plugin_register(cloud):
    cloud.on("POST", FL_PLUGIN, **EMPTY_405)
    return hint_of(lambda: server.register_floating_leverage_plugin("MT5 Live"))


def run_fl_plugin_details(cloud):
    cloud.on("POST", FL_PLUGIN_DETAILS, **EMPTY_405)
    return hint_of(lambda: server.get_floating_leverage_plugin_details(42))


def run_fl_plugin_unregister(cloud):
    cloud.on("DELETE", FL_PLUGIN, **EMPTY_405)
    return hint_of(lambda: server.unregister_floating_leverage_plugin(42))


def run_fl_force_update(cloud):
    cloud.on("POST", FL_FORCE_UPDATE, **EMPTY_405)
    return hint_of(lambda: server.force_update_floating_leverage_rule(42, "Mt5", "Metals"))


def run_markouts(cloud):
    cloud.on("POST", MARKOUTS, **EMPTY_405)
    return error_of(lambda: server.get_markouts_aggregated("2026-10-09T12:00:00.000Z",
                                                           "2026-10-09T12:05:00.000Z"))


TOOLS = [
    ("get_fix_session_sets", run_sets, "configuration", [f"POST {SETS}"],
     "fixSessionId` of get_fix_session_details"),
    ("get_fix_session_hedging_v2", run_hedging_v2_get, "configuration", [f"POST {HEDGING_V2}"],
     "get_fix_session_hedging reads the session through v1"),
    ("set_fix_session_hedging_v2", run_hedging_v2_set, "configuration", [f"PUT {HEDGING_V2}"],
     ""),
    ("set_floating_leverage_config", run_fl_config, "configuration", [f"PUT {FL_CONFIG}"], ""),
    ("get_floating_leverage_plugins", run_fl_plugins, "configuration",
     [f"POST {FL_PLUGINS}", f"POST {FL_PLUGIN_STATUS}"], ""),
    ("register_floating_leverage_plugin", run_fl_plugin_register, "configuration",
     [f"POST {FL_PLUGIN}"], ""),
    ("get_floating_leverage_plugin_details", run_fl_plugin_details, "configuration",
     [f"POST {FL_PLUGIN_DETAILS}"], ""),
    ("unregister_floating_leverage_plugin", run_fl_plugin_unregister, "configuration",
     [f"DELETE {FL_PLUGIN}"], ""),
    ("force_update_floating_leverage_rule", run_fl_force_update, "configuration",
     [f"POST {FL_FORCE_UPDATE}"], ""),
    ("get_markouts_aggregated", run_markouts, "reporting", [f"POST {MARKOUTS}"], ""),
]

# The floating-leverage config is read (POST) on every build; only its PUT is new.
ALSO_LISTED = {"set_floating_leverage_config": [f"POST {FL_CONFIG}"]}
# The v2 hedging read comes with the v2 write.
ALSO_NEW = {"set_fix_session_hedging_v2": [f"POST {HEDGING_V2}"]}


@pytest.mark.parametrize("name, run, document, routes, instead", TOOLS,
                         ids=[t[0] for t in TOOLS])
def test_a_tool_on_a_cloud_without_its_route_names_the_missing_route(
        cloud, name, run, document, routes, instead):
    other = f"POST {BRIDGES}" if document == "configuration" else "POST /api/v1/report/x"
    cloud.serve_spec(document, other, *ALSO_LISTED.get(name, []))
    hint = run(cloud)
    for route in routes:
        assert f"{C1} {route} - it is older than this tool" in hint
    assert "did not accept the PAT" not in hint
    if instead:
        assert instead in hint
    spec_reads = requests_to(cloud, f"/api/v2.0/{document}.json")
    assert spec_reads and all("authorization" not in r.headers for r in spec_reads)


@pytest.mark.parametrize("name, run, document, routes, instead", TOOLS,
                         ids=[t[0] for t in TOOLS])
def test_a_tool_whose_route_this_cloud_has_names_the_refused_pat(
        cloud, name, run, document, routes, instead):
    cloud.serve_spec(document, *routes, *ALSO_LISTED.get(name, []), *ALSO_NEW.get(name, []))
    hint = run(cloud)
    assert C3 in hint and C1 not in hint
