"""The MT5 floating-leverage plugin tools, and the force update.

register / get_..._details / unregister_floating_leverage_plugin wrap POST, POST details and
DELETE floating-leverage/plugin; force_update_floating_leverage_rule wraps rule/force-update.
The request bodies are checked against the spec snapshot; the spec gives these routes no
answer schema, so the answer shapes are the ones the Cloud's own client models carry. The
plugin token never appears in a tool result: every test that gets one from the fake Cloud
also asserts that the returned text does not carry it.
"""

import asyncio
import hashlib
import json
import re

import pytest

import server
from test_recipes import INTERNAL, _descriptions, _named_tools

FL = "/api/v1/config/floating-leverage"
PLUGIN = FL + "/plugin"
DETAILS = PLUGIN + "/details"
FORCE_UPDATE = FL + "/rule/force-update"

TOKEN = "s3cr3t+FlToken/Value="
# Above 2^53: a JSON number of this size is rounded by a JavaScript client.
BIG = 70000000000000001

NO_ACCESS = {"title": "Access denied", "status": 403, "detail": "No access"}
NO_PERMISSION = {"title": "Access denied", "status": 403,
                 "detail": "User doesn't have required permission "
                           "'MTBridgeFloatingLeverageRulesSetup'"}


def plugin(plugin_id=42, **over):
    return {"id": plugin_id, "name": "MT5 Live", "senderId": BIG, "token": TOKEN, **over}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


def sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


# --- register_floating_leverage_plugin ----------------------------------------------------

def test_register_sends_the_name_only_and_masks_the_token(cloud):
    cloud.on("POST", PLUGIN, json_body=plugin())
    raw = run_raw(server.register_floating_leverage_plugin, "MT5 Live")
    assert TOKEN not in raw
    out = json.loads(raw)
    assert cloud.calls == [("POST", PLUGIN, {"name": "MT5 Live"})]
    assert out["ok"] is True
    assert out["body"] == {"id": 42, "name": "MT5 Live", "senderId": str(BIG), "token": "***"}
    assert out["token"] == {"tokenPresent": True, "tokenLength": len(TOKEN),
                            "tokenSha256Prefix": sha8(TOKEN)}


def test_register_saves_the_token_to_a_file(cloud, tmp_path):
    cloud.on("POST", PLUGIN, json_body=plugin())
    target = tmp_path / "fl-plugin.json"
    raw = run_raw(server.register_floating_leverage_plugin, "MT5 Live", save_token_to=str(target))
    assert TOKEN not in raw
    assert json.loads(raw)["tokenSavedTo"] == str(target)
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "id": 42, "name": "MT5 Live", "senderId": str(BIG), "token": TOKEN}


def test_register_checks_the_token_folder_before_sending(cloud, run_tool, tmp_path):
    out = run_tool(server.register_floating_leverage_plugin, "X",
                   save_token_to=str(tmp_path / "missing" / "t.json"))
    assert "does not exist" in out["error"]
    assert cloud.calls == []


def test_register_returns_a_refusal_instead_of_raising(cloud, run_tool):
    cloud.on("POST", PLUGIN, status=400,
             json_body={"title": "Validation error", "status": 400,
                        "errors": {"Name": ["The name is missing or too long"]}})
    out = run_tool(server.register_floating_leverage_plugin, "N" * 257)
    assert out["ok"] is False and out["httpStatus"] == 400
    assert cloud.calls == [("POST", PLUGIN, {"name": "N" * 257})]
    assert "token" not in out


def test_register_names_a_missing_permission(cloud, run_tool):
    cloud.on("POST", PLUGIN, status=403, json_body=NO_PERMISSION)
    out = run_tool(server.register_floating_leverage_plugin, "X")
    assert "MTBridgeFloatingLeverageRulesSetup" in out["hint"]


def test_register_refuses_an_unknown_role_before_sending(cloud):
    with pytest.raises(RuntimeError, match="Unknown as_role"):
        run_raw(server.register_floating_leverage_plugin, "X", as_role="admin")
    assert cloud.calls == []


# --- get_floating_leverage_plugin_details -------------------------------------------------

def test_details_posts_the_plugin_id_and_masks_the_token(cloud):
    cloud.on("POST", DETAILS, json_body=plugin())
    raw = run_raw(server.get_floating_leverage_plugin_details, 42)
    assert TOKEN not in raw
    out = json.loads(raw)
    assert cloud.calls == [("POST", DETAILS, {"floatingLeveragePluginId": 42})]
    assert out["body"]["token"] == "***" and out["body"]["senderId"] == str(BIG)


def test_details_and_register_describe_one_token_alike(cloud, run_tool):
    cloud.on("POST", PLUGIN, json_body=plugin())
    cloud.on("POST", DETAILS, json_body=plugin())
    registered = run_tool(server.register_floating_leverage_plugin, "MT5 Live")
    read = run_tool(server.get_floating_leverage_plugin_details, 42)
    assert registered["token"] == read["token"]


def test_details_saves_the_token_to_a_file(cloud, tmp_path):
    cloud.on("POST", DETAILS, json_body=plugin())
    target = tmp_path / "t.json"
    raw = run_raw(server.get_floating_leverage_plugin_details, 42, save_token_to=str(target))
    assert TOKEN not in raw
    assert json.loads(target.read_text(encoding="utf-8"))["token"] == TOKEN


def test_details_without_a_token_writes_no_file(cloud, run_tool, tmp_path):
    cloud.on("POST", DETAILS, json_body=plugin(token=None))
    target = tmp_path / "t.json"
    out = run_tool(server.get_floating_leverage_plugin_details, 42, save_token_to=str(target))
    assert out["token"] == {"tokenPresent": False}
    assert "no token" in out["tokenSaveError"]
    assert not target.exists()


def test_details_of_another_clients_plugin_is_an_ownership_refusal(cloud, run_tool):
    cloud.on("POST", DETAILS, status=403, json_body=NO_ACCESS)
    out = run_tool(server.get_floating_leverage_plugin_details, 7)
    assert out["ok"] is False and out["httpStatus"] == 403
    assert "another client" in out["hint"] and "not the PAT" in out["hint"]


def test_details_of_an_unknown_plugin_says_so(cloud, run_tool):
    cloud.on("POST", DETAILS, status=404,
             json_body={"title": "Requested resource not found", "status": 404,
                        "detail": "MT5 Floating Leverage Config 999 not found"})
    out = run_tool(server.get_floating_leverage_plugin_details, 999)
    assert out["hint"].startswith("no such plugin")


@pytest.mark.parametrize("status", [404, 405])
def test_an_empty_404_or_405_keeps_the_hint_of_the_error_classifier(cloud, run_tool, status):
    # Which of the two it is - a Cloud build without the route, or a PAT the Cloud did not
    # accept - is told per tool in test_error_classifier.py.
    cloud.on("POST", DETAILS, status=status)
    cloud.serve_spec("configuration", "POST /api/v1/config/bridge/all")
    out = run_tool(server.get_floating_leverage_plugin_details, 42)
    assert out["ok"] is False
    assert out["hint"].startswith(f"this Cloud build has no POST {DETAILS}")


# --- `next`: what the person still needs, said in the answer ------------------------------
# The Cloud returns SenderId and Token, and neither Hostname nor the download link of the
# plugin file. Claude Desktop's chat passes the model a tool's result and, until the tool is
# loaded, only the first line of its description - so the answer itself says where they are.

def test_register_says_what_is_left_and_where_hostname_is(cloud, run_tool):
    cloud.on("POST", PLUGIN, json_body=plugin())
    text = run_tool(server.register_floating_leverage_plugin, "MT5 Live")["next"]
    assert text.startswith("Registered, and Offline until")
    assert "SenderId, Hostname and Token" in text
    assert "no tool returns it" in text and "download link" in text
    assert "View configuration instructions" in text
    assert "not the address of the MT5 server" in text
    assert 'get_recipe("mt5_floating_leverage"), step 3' in text


def test_next_points_at_the_token_file_or_at_the_way_to_get_one(cloud, run_tool, tmp_path):
    cloud.on("POST", PLUGIN, json_body=plugin())
    saved = run_tool(server.register_floating_leverage_plugin, "MT5 Live",
                     save_token_to=str(tmp_path / "t.json"))
    assert "`tokenSavedTo`" in saved["next"]
    unsaved = run_tool(server.register_floating_leverage_plugin, "MT5 Live")
    assert "get_floating_leverage_plugin_details(<id>, save_token_to=" in unsaved["next"]
    assert "`tokenSavedTo`" not in unsaved["next"]


def test_details_names_hostname_without_calling_the_plugin_offline(cloud, run_tool):
    # The read does not know whether the plugin is connected: it says where the values
    # are, not that something is left to do.
    cloud.on("POST", DETAILS, json_body=plugin())
    text = run_tool(server.get_floating_leverage_plugin_details, 42)["next"]
    assert text.startswith("The plugin on the MT5 server takes three values")
    assert "Offline" not in text and "Registered" not in text
    assert "View configuration instructions" in text and "Hostname" in text


@pytest.mark.parametrize("tool, path, args", [
    (server.register_floating_leverage_plugin, PLUGIN, ("X",)),
    (server.get_floating_leverage_plugin_details, DETAILS, (42,)),
])
def test_a_refusal_carries_no_next(cloud, run_tool, tool, path, args):
    cloud.on("POST", path, status=403, json_body=NO_PERMISSION)
    assert "next" not in run_tool(tool, *args)


@pytest.mark.parametrize("registered", [True, False])
@pytest.mark.parametrize("token_saved", [True, False])
def test_next_is_text_for_customers(registered, token_saved):
    text = server._fll_plugin_next(registered, token_saved)
    assert text.isascii()
    for what, pattern in INTERNAL.items():
        assert re.findall(pattern, text) == [], f"`next` goes to customers, not {what}"
    tools = _descriptions()
    assert _named_tools(text, tools) <= set(tools)


def test_the_step_next_names_is_the_one_done_on_the_mt5_server():
    step = server._RECIPES["mt5_floating_leverage"]["steps"][2]
    assert "MT5 server" in step["where"]
    assert "View configuration instructions" in step["do"]
    assert "SenderId, Hostname and Token" in step["do"]


@pytest.mark.parametrize("tool", ["register_floating_leverage_plugin",
                                  "get_floating_leverage_plugin_details"])
def test_the_description_sends_the_reader_to_next_for_hostname(tool):
    description = _descriptions()[tool]
    assert "Hostname" in description and "`next`" in description


# --- unregister_floating_leverage_plugin --------------------------------------------------

def test_unregister_sends_the_delete_alone_and_reads_an_empty_200_as_done(cloud, run_tool):
    cloud.on("DELETE", PLUGIN, status=200)
    out = run_tool(server.unregister_floating_leverage_plugin, 42)
    assert cloud.calls == [("DELETE", PLUGIN, {"floatingLeveragePluginId": 42})]
    assert out == {"httpStatus": 200, "ok": True}


def test_unregister_of_another_clients_plugin_is_returned(cloud, run_tool):
    cloud.on("DELETE", PLUGIN, status=403, json_body=NO_ACCESS)
    out = run_tool(server.unregister_floating_leverage_plugin, 7)
    assert out["ok"] is False and "another client" in out["hint"]
    assert [method for method, _, _ in cloud.calls] == ["DELETE"]


# --- force_update_floating_leverage_rule --------------------------------------------------

def test_force_update_sends_the_component_the_type_and_the_name(cloud, run_tool):
    cloud.on("POST", FORCE_UPDATE, status=200)
    out = run_tool(server.force_update_floating_leverage_rule, 1001, "mt4", "Metals")
    assert cloud.calls == [("POST", FORCE_UPDATE,
                            {"componentId": 1001, "serverType": "Mt4", "ruleName": "Metals"})]
    assert out == {"httpStatus": 200, "ok": True}


@pytest.mark.parametrize("server_type, rule_name, message", [
    ("Fix", "Metals", "not valid"),
    ("Mt5", "  ", "rule_name is empty"),
])
def test_force_update_refuses_bad_arguments_before_sending(cloud, run_tool, server_type,
                                                          rule_name, message):
    out = run_tool(server.force_update_floating_leverage_rule, 42, server_type, rule_name)
    assert message in out["error"]
    assert cloud.calls == []


def test_force_update_of_an_unknown_rule_says_so(cloud, run_tool):
    cloud.on("POST", FORCE_UPDATE, status=404,
             json_body={"title": "Requested resource not found", "status": 404,
                        "detail": "Floating leverage rule 'Nope' not found"})
    out = run_tool(server.force_update_floating_leverage_rule, 42, "Mt5", "Nope")
    assert out["hint"].startswith("no such rule, bridge or plugin")


def test_force_update_of_a_bridge_the_role_does_not_grant_is_returned(cloud, run_tool):
    cloud.on("POST", FORCE_UPDATE, status=403, json_body=NO_ACCESS)
    out = run_tool(server.force_update_floating_leverage_rule, 1001, "Mt4", "Metals")
    assert out["ok"] is False and "role does not grant" in out["hint"]


def test_force_update_explains_a_bare_500_as_an_offline_component(cloud, run_tool):
    cloud.on("POST", FORCE_UPDATE, status=500, json_body={"status": 500, "traceId": "00-x"})
    out = run_tool(server.force_update_floating_leverage_rule, 42, "Mt5", "Metals")
    assert "offline" in out["hint"]


# --- the routes of the whole configuration are in every release since v26.11.6 ------------

def test_the_plugin_list_says_its_1970_times_are_not_a_disconnect():
    # An Online plugin can have connectedAt 1970-01-01, which reads as a disconnect.
    description = " ".join(_descriptions()["get_floating_leverage_plugins"].split())
    assert "can read as dates in 1970" in description
    assert "`status` is the answer" in description


@pytest.mark.parametrize("tool", ["get_floating_leverage_plugins",
                                  "set_floating_leverage_config"])
def test_no_description_ties_the_tool_to_a_build_with_a_pull_request(tool):
    # A Cloud without the route is told by the error classifier, as for any tool
    # (test_error_classifier.py); a reader of "only on a build with ..." stops there.
    description = _descriptions()[tool]
    assert "ONLY ON A CLOUD BUILD" not in description
    assert "hint" in description
