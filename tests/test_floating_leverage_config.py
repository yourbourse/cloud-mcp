"""The whole-config floating-leverage tools.

set_floating_leverage_config wraps PUT floating-leverage/config, get_floating_leverage_plugins
wraps plugin/all + plugin/status, and the import verdict reads the new symbolGroups part.
"""

import json

import httpx
import pytest

import server

FL = "/api/v1/config/floating-leverage"
CONFIG = FL + "/config"
PLUGINS = FL + "/plugin/all"
PLUGIN_STATUS = FL + "/plugin/status"
IMPORT = FL + "/import"

# Above 2^53: a JSON number of this size is rounded by a JavaScript client.
BIG = 70000000000000001


def rule(name="R1", **over):
    return {"name": name, "symbols": "*\\EURUSD.1", "groups": "*", "currency": "",
            "calculationType": "Leverage", "positionRangeType": "Lots",
            "start": "00:00:00", "end": "00:00:00", "changeOnIntervalEnd": False,
            "applyToNewPositions": False, "priority": 1, "isDisabled": True,
            "positionTiers": [{"position": 1, "leverage": 2}], **over}


AS_READ = {"rules": [rule("A"), rule("B")], "symbolGroups": ["*\\X,*\\Y", "*Z*"]}


def puts(cloud):
    return [body for method, path, body in cloud.calls if method == "PUT"]


# --- get_floating_leverage_plugins -------------------------------------------------------

def test_plugins_joins_the_two_lists_by_sender_id_as_a_string(cloud, run_tool):
    cloud.on("POST", PLUGINS, json_body={"items": [
        {"id": 259, "name": "Ours", "senderId": BIG},
        {"id": 177, "name": "Idle", "senderId": 5}]})
    cloud.on("POST", PLUGIN_STATUS, json_body={"items": [
        {"senderId": str(BIG), "status": "Online", "version": "5.0.0.1000"},
        {"senderId": 9, "status": "Offline"}]})
    result = run_tool(server.get_floating_leverage_plugins)
    assert cloud.calls == [("POST", PLUGINS, {}), ("POST", PLUGIN_STATUS, {})]
    ours, idle = result["items"]
    assert (ours["id"], ours["senderId"], ours["status"], ours["version"]) == (
        259, str(BIG), "Online", "5.0.0.1000")
    assert (idle["senderId"], idle["status"]) == ("5", None)
    assert result["statusWithoutPlugin"] == [{"senderId": "9", "status": "Offline"}]
    assert result["senderIdTypes"] == {"plugins": ["number"], "statuses": ["number", "string"]}


def test_plugins_matches_a_numeric_status_sender_id_to_a_string_one(cloud, run_tool):
    cloud.on("POST", PLUGINS, json_body={"items": [{"id": 259, "name": "Ours", "senderId": str(BIG)}]})
    cloud.on("POST", PLUGIN_STATUS, json_body={"items": [{"senderId": BIG, "status": "Online"}]})
    result = run_tool(server.get_floating_leverage_plugins)
    assert result["items"][0]["status"] == "Online"
    assert result["statusWithoutPlugin"] == []


def test_plugins_keeps_every_digit_of_a_big_sender_id(cloud, run_tool):
    cloud.on("POST", PLUGINS, text=f'{{"items":[{{"id":1,"name":"P","senderId":{BIG + 2}}}]}}',
             headers={"content-type": "application/json"})
    cloud.on("POST", PLUGIN_STATUS, json_body={"items": []})
    assert run_tool(server.get_floating_leverage_plugins)["items"][0]["senderId"] == str(BIG + 2)


REFUSAL = {"title": "Access denied", "status": 403,
           "detail": "User doesn't have required permission 'MTBridgeFloatingLeverageRulesSetup'"}


def test_plugins_asks_plugin_status_even_when_plugin_all_is_refused(cloud, run_tool):
    # A permission test needs each route's own answer: the two may differ.
    cloud.on("POST", PLUGINS, status=403, json_body=REFUSAL)
    cloud.on("POST", PLUGIN_STATUS, json_body={"items": [{"senderId": 5, "status": "Online"}]})
    result = run_tool(server.get_floating_leverage_plugins)
    assert [path for _, path, _ in cloud.calls] == [PLUGINS, PLUGIN_STATUS]
    [refused] = result["refused"]
    assert (refused["request"], refused["httpStatus"], refused["body"]) == ("plugin/all", 403, REFUSAL)
    [status] = result["statuses"]
    assert (status["senderId"], status["status"]) == ("5", "Online")
    assert "plugins" not in result and "items" not in result


def test_plugins_returns_the_plugin_list_when_only_plugin_status_is_refused(cloud, run_tool):
    cloud.on("POST", PLUGINS, json_body={"items": [{"id": 259, "name": "Ours", "senderId": 5}]})
    cloud.on("POST", PLUGIN_STATUS, status=403, json_body=REFUSAL)
    result = run_tool(server.get_floating_leverage_plugins)
    assert [r["request"] for r in result["refused"]] == ["plugin/status"]
    assert result["plugins"] == [{"id": 259, "name": "Ours", "senderId": "5"}]
    assert "statuses" not in result


@pytest.mark.parametrize("refused_route", ["plugin/all", "plugin/status"])
def test_plugins_never_return_a_token_when_one_route_is_refused(cloud, run_tool, refused_route):
    secret = "plugin-connection-token-123"
    plugins = {"items": [{"id": 259, "name": "Ours", "senderId": 5, "token": secret}]}
    statuses = {"items": [{"senderId": 5, "status": "Online", "token": secret}]}
    cloud.on("POST", PLUGINS, **({"status": 403, "json_body": REFUSAL}
                                 if refused_route == "plugin/all" else {"json_body": plugins}))
    cloud.on("POST", PLUGIN_STATUS, **({"status": 403, "json_body": REFUSAL}
                                       if refused_route == "plugin/status" else {"json_body": statuses}))
    result = run_tool(server.get_floating_leverage_plugins)
    assert [r["request"] for r in result["refused"]] == [refused_route]
    assert secret not in json.dumps(result) and "token" not in json.dumps(result)


def test_plugins_returns_both_refusals_when_both_routes_refuse(cloud, run_tool):
    cloud.on("POST", PLUGINS, status=403, json_body=REFUSAL)
    cloud.on("POST", PLUGIN_STATUS, status=404, json_body={"status": 404})
    result = run_tool(server.get_floating_leverage_plugins)
    assert [(r["request"], r["httpStatus"]) for r in result["refused"]] == [
        ("plugin/all", 403), ("plugin/status", 404)]
    assert "plugins" not in result and "statuses" not in result


def test_plugins_refuses_an_unknown_role_before_sending(cloud, run_tool):
    with pytest.raises(RuntimeError, match="Unknown as_role"):
        run_tool(server.get_floating_leverage_plugins, as_role="admin")
    assert cloud.calls == []


# --- set_floating_leverage_config: the checked path --------------------------------------

def test_config_adds_a_group_and_sends_everything_else_as_read(cloud, run_tool):
    after = {**AS_READ, "symbolGroups": AS_READ["symbolGroups"] + ["*AI707A*,*AI707B*"]}
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("POST", CONFIG, json_body=after)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "mt5",
                      add_groups=["*AI707A*,*AI707B*"])
    assert [(m, p) for m, p, _ in cloud.calls] == [("POST", CONFIG), ("PUT", CONFIG), ("POST", CONFIG)]
    assert puts(cloud) == [{"componentId": 259, "serverType": "Mt5", "rules": AS_READ["rules"],
                            "symbolGroups": ["*\\X,*\\Y", "*Z*", "*AI707A*,*AI707B*"]}]
    assert result["result"] == {"httpStatus": 200, "ok": True}
    assert result["diff"]["groupsAdded"] == ["*AI707A*,*AI707B*"]
    assert result["diff"]["groupsRemoved"] == [] and result["diff"]["rulesChanged"] == []
    assert result["sent"]["ruleNames"] == ["A", "B"]


def test_config_removes_a_group_and_keeps_the_others_in_their_order(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    run_tool(server.set_floating_leverage_config, 259, "Mt5", remove_groups=["*\\X,*\\Y"])
    assert puts(cloud)[0]["symbolGroups"] == ["*Z*"]


@pytest.mark.parametrize("kwargs, words", [
    ({"remove_groups": ["*\\Y,*\\X"]}, "not in the config"),   # a reordered string is another group
    ({"add_groups": ["*Z*"]}, "already in it"),
])
def test_config_refuses_a_group_change_that_does_not_fit_the_config_as_read(cloud, run_tool, kwargs, words):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", **kwargs)
    assert words in result["error"] and result["groupsAsRead"] == AS_READ["symbolGroups"]
    assert puts(cloud) == []


def test_config_replaces_every_group_and_the_rules_when_given(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    run_tool(server.set_floating_leverage_config, 1335, "Mt4", rules=[], symbol_groups=[])
    assert puts(cloud) == [{"componentId": 1335, "serverType": "Mt4", "rules": [], "symbolGroups": []}]


def test_config_without_any_list_sends_the_config_as_read(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    run_tool(server.set_floating_leverage_config, 259, "Mt5")
    assert puts(cloud) == [{"componentId": 259, "serverType": "Mt5", **AS_READ}]


def test_config_skip_validation_adds_the_flag(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", skip_validation=True)
    assert puts(cloud)[0]["__skipValidation"] is True
    assert result["sent"]["__skipValidation"] is True


def test_config_reports_a_changed_rule_by_name_ignoring_case(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("POST", CONFIG, json_body={**AS_READ, "rules": [rule("a", priority=2), rule("C")]})
    cloud.on("PUT", CONFIG, status=200)
    diff = run_tool(server.set_floating_leverage_config, 259, "Mt5")["diff"]
    assert (diff["rulesChanged"], diff["rulesAdded"], diff["rulesRemoved"]) == (["a"], ["C"], ["B"])


def test_config_returns_a_400_body_and_still_reads_back(cloud, run_tool):
    refusal = {"title": "One or more validation errors occurred.", "status": 400,
               "errors": {"SymbolGroups": ["Floating leverage symbol groups cannot have the same symbol masks."]}}
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=400, json_body=refusal)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", add_groups=["*z*"])
    assert (result["result"]["httpStatus"], result["result"]["body"]) == (400, refusal)
    assert result["diff"] == {"groupsAdded": [], "groupsRemoved": [], "rulesAdded": [],
                              "rulesRemoved": [], "rulesChanged": []}


def test_config_sends_nothing_when_the_first_read_fails(cloud, run_tool):
    cloud.on("POST", CONFIG, status=500, json_body={"status": 500, "traceId": "t"})
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", add_groups=["*AI707A*"])
    assert "nothing was sent" in result["error"]
    assert result["before"]["httpStatus"] == 500
    assert puts(cloud) == []


@pytest.mark.parametrize("kwargs", [
    {"symbol_groups": ["*A*"], "add_groups": ["*B*"]},
    {"symbol_groups": [], "remove_groups": ["*B*"]},
    {"raw_body": {}, "rules": []},
    {"raw_body": {}, "add_groups": ["*B*"]},
    {"raw_body": {}, "skip_validation": True},
    {"raw_body": {}, "upsert_rules": [{"name": "A", "priority": 7}]},
    {"raw_body": {}, "remove_rules": ["A"]},
    {"rules": [], "upsert_rules": [{"name": "A", "priority": 7}]},
    {"rules": [rule("A")], "remove_rules": ["B"]},
])
def test_config_refuses_conflicting_arguments_before_any_request(cloud, run_tool, kwargs):
    assert "Nothing was sent" in run_tool(server.set_floating_leverage_config, 259, "Mt5", **kwargs)["error"]
    assert cloud.calls == []


def test_config_refuses_an_unknown_server_type_and_role_before_any_request(cloud, run_tool):
    assert "not valid" in run_tool(server.set_floating_leverage_config, 259, "Fix")["error"]
    with pytest.raises(RuntimeError, match="Unknown as_role"):
        run_tool(server.set_floating_leverage_config, 259, "Mt5", as_role="nofl")
    assert cloud.calls == []


def test_config_turns_no_answer_into_a_do_not_repeat_result(cloud, run_tool, monkeypatch):
    async def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("timed out")
    cloud.on("POST", CONFIG, json_body=AS_READ)
    monkeypatch.setattr(server, "_put_status", timeout)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5")
    assert result["result"]["httpStatus"] is None and "do NOT repeat" in result["result"]["error"]
    assert "after" in result


# --- set_floating_leverage_config: upsert_rules / remove_rules ---------------------------
# These name only the rule they touch: re-sending every standing rule in full lets one typo
# change or delete a standing rule.

NEW_RULE = {"name": "N1", "symbols": "*/NOSUCH.x", "groups": "test-*",
            "calculationType": "MarginMultiplier", "positionRangeType": "Lots",
            "start": "00:00:00", "end": "00:00:00", "priority": 3, "isDisabled": True,
            "positionTiers": [{"position": 1, "leverage": 2}]}


def test_upsert_changes_one_field_and_sends_every_other_byte_as_read(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("POST", CONFIG, json_body={**AS_READ, "rules": [rule("A", priority=7), rule("B")]})
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "A", "priority": 7}])
    [put] = puts(cloud)
    assert put == {"componentId": 259, "serverType": "Mt5",
                   "rules": [rule("A", priority=7), rule("B")],
                   "symbolGroups": AS_READ["symbolGroups"]}
    assert list(put["rules"][0]) == list(rule("A"))      # the read's key order is kept
    assert result["sent"]["ruleChanges"] == {"updated": ["A"], "unchanged": [], "added": [],
                                             "removed": []}
    assert result["diff"]["rulesChanged"] == ["A"]
    assert result["diff"]["rulesAdded"] == [] and result["diff"]["rulesRemoved"] == []


def test_upsert_matches_a_rule_by_name_ignoring_case_and_keeps_its_stored_name(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "b", "isDisabled": False}])
    rules = puts(cloud)[0]["rules"]
    assert rules == [rule("A"), rule("B", isDisabled=False)]
    assert result["sent"]["ruleChanges"]["updated"] == ["B"]


def test_upsert_of_a_new_name_adds_a_rule_after_the_rules_as_read(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("POST", CONFIG, json_body={**AS_READ, "rules": AS_READ["rules"] + [NEW_RULE]})
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 1335, "Mt4", upsert_rules=[NEW_RULE])
    assert puts(cloud)[0]["rules"] == [rule("A"), rule("B"), NEW_RULE]
    changes = result["sent"]["ruleChanges"]
    assert changes["added"] == ["N1"] and changes["updated"] == []
    # What the call left out is the Cloud's default: the result names it.
    assert changes["defaultedFields"] == {"N1": ["currency", "changeOnIntervalEnd",
                                                 "applyToNewPositions"]}
    assert result["diff"]["rulesAdded"] == ["N1"]


@pytest.mark.parametrize("missing", ["symbols", "groups", "positionTiers", "priority"])
def test_upsert_refuses_a_new_rule_without_a_required_field(cloud, run_tool, missing):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    new = {k: v for k, v in NEW_RULE.items() if k != missing}
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", upsert_rules=[new])
    assert "nothing was sent" in result["error"] and missing in result["error"]
    assert result["ruleNamesAsRead"] == ["A", "B"]
    assert puts(cloud) == []


def test_upsert_with_the_values_already_held_sends_the_config_as_read(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "A", "priority": 1}])
    assert puts(cloud) == [{"componentId": 259, "serverType": "Mt5", **AS_READ}]
    assert result["sent"]["ruleChanges"]["unchanged"] == ["A"]


@pytest.mark.parametrize("upsert, words", [
    ([{"name": "A", "isDisabeld": True}], "unknown key(s) ['isDisabeld']"),
    ([{"name": "A", "disabled": True}], "unknown key(s) ['disabled']"),   # a builder key
    ([{"name": "A", "forceUpdate": True}], "unknown key(s) ['forceUpdate']"),  # not in the PUT
    ([{"priority": 7}], "has no name"),
    ([{"name": " ", "priority": 7}], "has no name"),
    (["A"], "is not an object"),
    ([{"name": "A", "priority": 7}, {"name": "a", "priority": 8}], "twice"),
])
def test_upsert_refuses_a_malformed_entry_before_any_request(cloud, run_tool, upsert, words):
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", upsert_rules=upsert)
    assert "nothing was sent" in result["error"] and words in result["error"]
    assert cloud.calls == []


def test_upsert_and_remove_of_the_same_name_is_refused_before_any_request(cloud, run_tool):
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "A", "priority": 7}], remove_rules=["a"])
    assert "both upserted and removed" in result["error"]
    assert cloud.calls == []


def test_remove_rules_deletes_the_named_rule_ignoring_case_and_keeps_the_rest(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("POST", CONFIG, json_body={**AS_READ, "rules": [rule("B")]})
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", remove_rules=["a"])
    assert puts(cloud)[0]["rules"] == [rule("B")]
    assert result["sent"]["ruleChanges"]["removed"] == ["A"]
    assert result["diff"]["rulesRemoved"] == ["A"]


def test_remove_rules_refuses_a_name_that_is_not_there(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", remove_rules=["A", "C"])
    assert "remove_rules not in the config: ['C']" in result["error"]
    assert result["ruleNamesAsRead"] == ["A", "B"]
    assert [m for m, _, _ in cloud.calls] == ["POST"]


def test_remove_rules_of_the_last_rule_sends_an_empty_list(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body={"rules": [rule("A")], "symbolGroups": []})
    cloud.on("PUT", CONFIG, status=200)
    run_tool(server.set_floating_leverage_config, 1335, "Mt4", remove_rules=["A"])
    assert puts(cloud)[0]["rules"] == []


def test_upsert_and_remove_together_with_groups_skip_validation_and_role(cloud, run_tool, monkeypatch):
    monkeypatch.setitem(server.PAT_TOKENS, "me", "me-pat")
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "B", "priority": 9}, NEW_RULE], remove_rules=["A"],
                      add_groups=["*Q*"], skip_validation=True, as_role="me")
    [put] = puts(cloud)
    assert put == {"componentId": 259, "serverType": "Mt5",
                   "rules": [rule("B", priority=9), NEW_RULE],
                   "symbolGroups": AS_READ["symbolGroups"] + ["*Q*"], "__skipValidation": True}
    put_request = [r for r in cloud.requests if r.method == "PUT"][0]
    assert put_request.headers["authorization"] == "Bearer me-pat"
    assert result["sent"]["__skipValidation"] is True
    assert result["sent"]["ruleChanges"]["removed"] == ["A"]


def test_upsert_that_ties_two_priorities_returns_the_400_body(cloud, run_tool):
    # Two rules may not share a priority. The refusal is the result.
    tie = {"title": "One or more validation errors occurred.", "status": 400,
           "errors": {"Rules": ["The floating leverage rules 'A', 'N1' have the same priority 1. "
                                "Each rule needs its own priority."]}}
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=400, json_body=tie)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{**NEW_RULE, "priority": 1}])
    assert (result["result"]["httpStatus"], result["result"]["body"]) == (400, tie)
    assert result["diff"] == {"groupsAdded": [], "groupsRemoved": [], "rulesAdded": [],
                              "rulesRemoved": [], "rulesChanged": []}


def test_verbose_sent_carries_the_whole_body_and_the_rule_changes(cloud, run_tool):
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=200)
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5",
                      upsert_rules=[{"name": "A", "priority": 7}], verbose=True)
    assert result["sent"]["rules"] == [rule("A", priority=7), rule("B")]
    assert result["sent"]["ruleChanges"]["updated"] == ["A"]


# --- set_floating_leverage_config: raw_body ----------------------------------------------

@pytest.mark.contract_exempt  # raw_body exists for negative tests: this one breaks the spec
def test_config_raw_body_is_sent_verbatim_and_echoed(cloud, run_tool):
    raw = {"componentId": 259, "serverType": "Mt5", "rules": [rule("A")]}   # symbolGroups left out
    cloud.on("POST", CONFIG, json_body=AS_READ)
    cloud.on("PUT", CONFIG, status=400, json_body={"status": 400, "title": "x"})
    result = run_tool(server.set_floating_leverage_config, 259, "Mt5", raw_body=raw)
    assert puts(cloud) == [raw]
    assert result["sent"] == raw and result["raw"] is True


def test_config_raw_body_still_writes_when_the_watched_component_cannot_be_read(cloud, run_tool):
    raw = {"componentId": 999999, "serverType": "Mt4", "rules": [], "symbolGroups": []}
    cloud.on("POST", CONFIG, status=404, json_body={"status": 404, "detail": "MT Bridge 999999 not found"})
    cloud.on("PUT", CONFIG, status=404, json_body={"status": 404, "detail": "MT Bridge 999999 not found"})
    result = run_tool(server.set_floating_leverage_config, 999999, "Mt4", raw_body=raw)
    assert puts(cloud) == [raw]
    assert result["before"]["httpStatus"] == 404 and "diff" not in result


# --- the import verdict and the SymbolGroups sheet ---------------------------------------

def test_import_verdict_names_a_rejected_group_row_with_its_masks():
    answer = {"httpStatus": 200, "ok": True, "body": {
        "items": [], "metaData": {"total": 0, "success": 0, "failed": 0},
        "symbolGroups": {"items": [
            {"status": "Success", "resource": {"rowNumber": 2, "symbols": ["*A*", "*B*"]}},
            {"status": "Failed", "message": "A symbol mask must appear only once in a floating leverage symbol group.",
             "resource": {"rowNumber": 3, "symbols": ["*A*", "*a*"]}}],
            "metaData": {"total": 2, "success": 1, "failed": 1}}}}
    verdict = server._fll_import_verdict(answer)
    assert verdict["ok"] is False
    assert (verdict["rowsOk"], verdict["rowsFailed"], verdict["groupsOk"]) == (0, [], 1)
    assert verdict["groupsFailed"] == [{"row": 3, "symbols": "*A*,*a*",
                                        "message": "A symbol mask must appear only once in a floating leverage symbol group."}]
    assert "changes nothing" in verdict["error"]


def test_import_verdict_of_an_old_build_has_no_group_fields():
    answer = {"httpStatus": 200, "ok": True, "body": {
        "items": [{"status": "Success", "resource": {"rowNumber": 2, "name": "A"}}],
        "metaData": {"total": 1, "success": 1, "failed": 0}}}
    verdict = server._fll_import_verdict(answer)
    assert verdict["ok"] is True and "groupsOk" not in verdict
