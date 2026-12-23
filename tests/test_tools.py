"""First tool tests: what each tool sends to the Cloud and how it reads the answer.

One read, one empty-202 write, one error-returning write and one read-modify-write —
the four shapes the other tools follow.
"""

import asyncio

import pytest

import server

BRIDGES = "/api/v1/config/bridge/all"
STATUSES = "/api/v1/config/bridge/statuses"
HEDGING = "/api/v1/config/bridge/hedging"
LP = "/api/v1/config/liquidity-provider/"


def test_get_bridges_posts_an_empty_body(cloud, run_tool):
    cloud.on("POST", BRIDGES, json_body={"items": [{"id": 7, "name": "MT5 gateway"}]})
    assert run_tool(server.get_bridges) == {"items": [{"id": 7, "name": "MT5 gateway"}]}
    assert cloud.calls == [("POST", BRIDGES, {})]


def test_bridge_statuses_without_ids_asks_for_every_bridge(cloud, run_tool):
    cloud.on("POST", BRIDGES, json_body={"items": [{"id": 1}, {"id": 2}, {"name": "no id"}]})
    cloud.on("POST", STATUSES, json_body={"items": []})
    run_tool(server.get_bridge_statuses)
    assert cloud.calls == [("POST", BRIDGES, {}), ("POST", STATUSES, {"bridgeIds": [1, 2]})]


def test_bridge_statuses_accepts_one_id(cloud, run_tool):
    cloud.on("POST", STATUSES, json_body={"items": []})
    run_tool(server.get_bridge_statuses, 91490)
    assert cloud.calls == [("POST", STATUSES, {"bridgeIds": [91490]})]


@pytest.mark.parametrize("tool, verb", [
    (server.start_liquidity_provider, "start"),
    (server.stop_liquidity_provider, "stop"),
    (server.restart_liquidity_provider, "restart"),
])
def test_lp_action_reads_an_empty_202_as_success(cloud, run_tool, tool, verb):
    cloud.on("POST", LP + verb, status=202)
    result = run_tool(tool, 50001)
    assert cloud.calls == [("POST", LP + verb, {"liquidityProviderId": 50001})]
    assert result == {"httpStatus": 202, "ok": True, "lpId": 50001, "action": verb,
                      "via": "api", "asRole": "full"}


def test_lp_action_returns_a_refusal_instead_of_raising(cloud, run_tool):
    cloud.on("POST", LP + "stop", status=403, json_body={"detail": "No access"})
    result = run_tool(server.stop_liquidity_provider, 50001)
    assert result["ok"] is False and result["httpStatus"] == 403
    assert result["body"] == {"detail": "No access"}
    assert "PAT" in result["hint"]


def test_lp_action_with_an_unset_role_pat_names_its_variable(cloud):
    with pytest.raises(RuntimeError, match="YB_CLOUD_PAT_TOKEN_LP"):
        asyncio.run(server.start_liquidity_provider(50001, as_role="lp"))
    assert cloud.requests == []


def test_set_bridge_hedging_keeps_the_categories_it_was_not_given(cloud, run_tool):
    kept_group = {"includedGroups": ["real*"], "excludedGroups": [], "coreSymbols": None,
                  "minVolume": 0, "maxVolume": 100, "hedgingMultiplier": 100}
    old_login = {"logins": [1001], "coreSymbols": None, "hedgingMultiplier": 0}
    new_login = {"logins": [1001, 1002], "coreSymbols": None, "hedgingMultiplier": 50}
    cloud.on("POST", HEDGING, json_body={"bridgeId": 7, "login": [old_login],
                                         "group": [kept_group], "colour": [], "country": None})
    cloud.on("PUT", HEDGING, status=202)

    result = run_tool(server.set_bridge_hedging, 7, login=[new_login])

    assert cloud.calls == [
        ("POST", HEDGING, {"bridgeId": 7}),
        ("PUT", HEDGING, {"bridgeId": 7, "login": [new_login], "colour": [], "country": [],
                          "comment": [], "group": [kept_group]}),
    ]
    assert result == {"status": 202, "ok": True}
