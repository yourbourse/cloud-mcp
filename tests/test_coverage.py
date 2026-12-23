"""MT5 Coverage plugin tools: what each sends to the Cloud and how it reads the answer.

The plugin token never appears in a tool result: every test that gets one from the fake
Cloud also asserts that the returned text does not carry it.
"""

import asyncio
import json

import pytest

import server

COVERAGE = "/api/v1/config/coverage"
ALL = COVERAGE + "/all"
DETAILS = COVERAGE + "/details"
LINK = COVERAGE + "/link"
UNLINK = COVERAGE + "/unlink"
CONFIG = COVERAGE + "/configuration"
CONFIG_DETAILS = COVERAGE + "/configuration/details"
EXPORT = COVERAGE + "/settings/export"
IMPORT = COVERAGE + "/settings/import"

TOKEN = "s3cr3t+Token/Value="


def plugin(plugin_id=144, **over):
    return {"coveragePluginId": plugin_id, "name": "Cov", "senderId": 1000000000000002,
            "isOnline": False, "token": TOKEN, "gatewayId": None,
            "coverageAccountConfigured": False, "version": None,
            "isLpAccountMappingSupported": False, **over}


def listing(*plugins):
    return {"metaData": {"total": len(plugins), "hasMore": False}, "items": list(plugins)}


def configuration(**over):
    return {"symbolMappings": [{"symbolFrom": "EURUSD.x", "symbolTo": "EURUSD"}],
            "exposureHedgingRules": [], "liquidityProviderMappings": [],
            "aBookCoverageAccount": 1001, "bBookCoverageAccount": 1002, "dealerLogin": 1005,
            "autoHedgingLogin": None, "groups": "real\\*", "manualHedgingGroups": None,
            "bBookSameSide": False, "doNotUseApiData": False, "delayedHedgingLogin": None,
            "delayedHedgingRules": None, **over}


OFFLINE = {"title": "Requested resource not found", "status": 404,
           "detail": "Unable to get coverage plugin configuration for id 144."}
UNKNOWN = {"title": "Requested resource not found", "status": 404,
           "detail": "Coverage plugin with id 999 not found"}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


# --- get_coverage_plugins ---------------------------------------------------------------

def test_plugins_lists_all_and_masks_every_token(cloud):
    cloud.on("POST", ALL, json_body=listing(plugin(144), plugin(145)))
    text = run_raw(server.get_coverage_plugins)
    result = json.loads(text)
    assert cloud.calls == [("POST", ALL, {})]
    assert [p["token"] for p in result["items"]] == ["***", "***"]
    assert result["maskedTokens"] == 2
    assert TOKEN not in text


def test_plugins_with_an_id_reads_that_plugin(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body=listing(plugin(144)))
    result = run_tool(server.get_coverage_plugins, 144)
    assert cloud.calls == [("POST", DETAILS, {"coveragePluginId": 144})]
    assert result["items"][0]["token"] == "***" and result["maskedTokens"] == 1


def test_plugins_saves_the_token_to_a_file_not_to_the_result(cloud, tmp_path):
    cloud.on("POST", DETAILS, json_body=listing(plugin(144)))
    target = tmp_path / "plugin.json"
    text = run_raw(server.get_coverage_plugins, 144, save_token_to=str(target))
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "coveragePluginId": 144, "name": "Cov", "senderId": 1000000000000002, "token": TOKEN}
    assert json.loads(text)["tokenSavedTo"] == str(target)
    assert TOKEN not in text


def test_plugins_save_token_needs_an_id(cloud, run_tool, tmp_path):
    result = run_tool(server.get_coverage_plugins, save_token_to=str(tmp_path / "t.json"))
    assert "coverage_plugin_id" in result["error"]
    assert cloud.requests == [] and list(tmp_path.iterdir()) == []


def test_plugins_save_token_for_an_unknown_id_writes_no_file(cloud, run_tool, tmp_path):
    cloud.on("POST", DETAILS, json_body=listing())
    result = run_tool(server.get_coverage_plugins, 999, save_token_to=str(tmp_path / "t.json"))
    assert "not found" in result["error"] and list(tmp_path.iterdir()) == []


# --- register_coverage_plugin -----------------------------------------------------------

REGISTERED = {"coveragePluginId": 150, "name": "Cov", "senderId": 77, "token": TOKEN, "gatewayId": 0}


def test_register_sends_the_name_only_and_masks_the_token(cloud):
    cloud.on("POST", COVERAGE, json_body=dict(REGISTERED))
    text = run_raw(server.register_coverage_plugin, "Cov")
    result = json.loads(text)
    assert cloud.calls == [("POST", COVERAGE, {"name": "Cov"})]
    assert result["ok"] is True and result["body"]["coveragePluginId"] == 150
    assert result["body"]["token"] == "***" and result["maskedTokens"] == 1
    assert TOKEN not in text


def test_register_with_a_gateway_links_it_in_the_same_request(cloud, run_tool):
    cloud.on("POST", COVERAGE, json_body=dict(REGISTERED, gatewayId=91488))
    run_tool(server.register_coverage_plugin, "Cov", gateway_id=91488)
    assert cloud.calls == [("POST", COVERAGE, {"name": "Cov", "gatewayId": 91488})]


def test_register_saves_the_token_to_a_file(cloud, tmp_path):
    cloud.on("POST", COVERAGE, json_body=dict(REGISTERED))
    target = tmp_path / "plugin.json"
    text = run_raw(server.register_coverage_plugin, "Cov", save_token_to=str(target))
    assert json.loads(target.read_text(encoding="utf-8")) == {
        "coveragePluginId": 150, "name": "Cov", "senderId": 77, "token": TOKEN}
    assert json.loads(text)["tokenSavedTo"] == str(target)
    assert TOKEN not in text


def test_register_checks_the_token_folder_before_sending(cloud, run_tool, tmp_path):
    result = run_tool(server.register_coverage_plugin, "Cov",
                      save_token_to=str(tmp_path / "missing" / "plugin.json"))
    assert "does not exist" in result["error"]
    assert cloud.requests == []


def test_register_returns_a_refusal_instead_of_raising(cloud, run_tool):
    cloud.on("POST", COVERAGE, status=400, json_body={"detail": "Name is too long"})
    result = run_tool(server.register_coverage_plugin, "Cov", gateway_id=1)
    assert result["ok"] is False and result["httpStatus"] == 400
    assert result["body"] == {"detail": "Name is too long"}
    assert "maskedTokens" not in result and "hint" not in result


# What the Cloud answers for a plugin or gateway id that is not the client's.
BARE_500 = {"status": 500, "traceId": "00-00000000000000000000000000000001-0000000000000001-00"}


def test_register_with_a_foreign_gateway_explains_the_bare_500(cloud, run_tool):
    cloud.on("POST", COVERAGE, status=500, json_body=BARE_500)
    result = run_tool(server.register_coverage_plugin, "Cov", gateway_id=999)
    assert result["ok"] is False and result["body"] == BARE_500
    assert "gateway_id" in result["hint"]


def test_register_without_a_gateway_leaves_a_500_unexplained(cloud, run_tool):
    cloud.on("POST", COVERAGE, status=500, json_body=BARE_500)
    assert "hint" not in run_tool(server.register_coverage_plugin, "Cov")


# --- unregister / link / unlink ---------------------------------------------------------

def test_unregister_reads_the_plugin_then_deletes_it(cloud):
    cloud.on("POST", DETAILS, json_body=listing(plugin(144, gatewayId=91488)))
    cloud.on("DELETE", COVERAGE, status=202)
    text = run_raw(server.unregister_coverage_plugin, 144)
    assert cloud.calls == [("POST", DETAILS, {"coveragePluginId": 144}),
                           ("DELETE", COVERAGE, {"coveragePluginId": 144})]
    assert json.loads(text) == {"httpStatus": 202, "ok": True, "plugin": {
        "coveragePluginId": 144, "name": "Cov", "gatewayId": 91488, "isOnline": False}}
    assert TOKEN not in text


def test_unregister_of_an_unknown_id_sends_no_delete(cloud, run_tool):
    # The Cloud would answer 202 and delete nothing.
    cloud.on("POST", DETAILS, json_body=listing())
    result = run_tool(server.unregister_coverage_plugin, 999)
    assert result["ok"] is False and "not found" in result["error"]
    assert cloud.calls == [("POST", DETAILS, {"coveragePluginId": 999})]


def test_link_posts_both_ids_and_reads_an_empty_202_as_success(cloud, run_tool):
    cloud.on("POST", LINK, status=202)
    result = run_tool(server.link_coverage_plugin, 144, 91488)
    assert cloud.calls == [("POST", LINK, {"coveragePluginId": 144, "gatewayId": 91488})]
    assert result == {"httpStatus": 202, "ok": True}


def test_unlink_is_a_delete_with_the_plugin_id(cloud, run_tool):
    cloud.on("DELETE", UNLINK, status=202)
    result = run_tool(server.unlink_coverage_plugin, 144)
    assert cloud.calls == [("DELETE", UNLINK, {"coveragePluginId": 144})]
    assert result == {"httpStatus": 202, "ok": True}


@pytest.mark.parametrize("tool, args, method, path, named", [
    (server.link_coverage_plugin, (999, 91488), "POST", LINK, "coverage_plugin_id or gateway_id"),
    (server.unlink_coverage_plugin, (999,), "DELETE", UNLINK, "coverage_plugin_id"),
])
def test_link_and_unlink_explain_the_bare_500_of_a_foreign_id(cloud, run_tool, tool, args,
                                                               method, path, named):
    cloud.on(method, path, status=500, json_body=BARE_500)
    result = run_tool(tool, *args)
    assert result["ok"] is False and result["httpStatus"] == 500 and result["body"] == BARE_500
    assert f"when {named} is not" in result["hint"]


@pytest.mark.parametrize("tool, args, method, path", [
    (server.link_coverage_plugin, (144, 91488), "POST", LINK),
    (server.unlink_coverage_plugin, (144,), "DELETE", UNLINK),
])
def test_link_and_unlink_return_a_refusal_as_it_is(cloud, run_tool, tool, args, method, path):
    cloud.on(method, path, status=403, json_body={"detail": "No access"})
    result = run_tool(tool, *args)
    assert result["ok"] is False and result["body"] == {"detail": "No access"}
    assert "500" not in result["hint"]  # the PAT hint of a 403, not the foreign-id one


# --- configuration ----------------------------------------------------------------------

def test_configuration_returns_the_model_itself(cloud, run_tool):
    cloud.on("POST", CONFIG_DETAILS, json_body=configuration())
    assert run_tool(server.get_coverage_configuration, 144) == configuration()
    assert cloud.calls == [("POST", CONFIG_DETAILS, {"coveragePluginId": 144})]


def test_configuration_of_an_offline_plugin_is_returned_with_a_hint(cloud, run_tool):
    cloud.on("POST", CONFIG_DETAILS, status=404, json_body=OFFLINE)
    result = run_tool(server.get_coverage_configuration, 144)
    assert result["ok"] is False and result["httpStatus"] == 404 and result["body"] == OFFLINE
    assert "not connected" in result["hint"]


def test_configuration_of_an_unknown_plugin_has_no_offline_hint(cloud, run_tool):
    cloud.on("POST", CONFIG_DETAILS, status=404, json_body=UNKNOWN)
    result = run_tool(server.get_coverage_configuration, 999)
    assert result["ok"] is False and "hint" not in result


def test_set_configuration_sends_back_everything_it_was_not_given(cloud, run_tool):
    before = configuration()
    after = configuration(groups="demo\\*", dealerLogin=None)
    cloud.on("POST", CONFIG_DETAILS, json_body=before)
    cloud.on("POST", CONFIG, json_body=after)

    result = run_tool(server.set_coverage_configuration, 144,
                      {"groups": "demo\\*", "dealerLogin": None, "bBookSameSide": False})

    assert cloud.calls == [
        ("POST", CONFIG_DETAILS, {"coveragePluginId": 144}),
        ("POST", CONFIG, {"coveragePluginId": 144, "configuration": after}),
    ]
    assert result == {"httpStatus": 200, "ok": True, "body": after,
                      "changed": ["dealerLogin", "groups"]}


def test_set_configuration_sends_a_null_list_as_empty(cloud, run_tool):
    cloud.on("POST", CONFIG_DETAILS, json_body=configuration(symbolMappings=None,
                                                             liquidityProviderMappings=None))
    cloud.on("POST", CONFIG, json_body=configuration())
    run_tool(server.set_coverage_configuration, 144, {"groups": "demo\\*"})
    sent = cloud.calls[1][2]["configuration"]
    assert sent["symbolMappings"] == [] and sent["liquidityProviderMappings"] == []


@pytest.mark.parametrize("changes", [{"group": "demo\\*"}, {}])
def test_set_configuration_refuses_an_unknown_key_or_no_change(cloud, run_tool, changes):
    result = run_tool(server.set_coverage_configuration, 144, changes)
    assert "Nothing was sent" in result["error"]
    assert cloud.requests == []


def test_set_configuration_writes_nothing_when_the_plugin_is_offline(cloud, run_tool):
    cloud.on("POST", CONFIG_DETAILS, status=404, json_body=OFFLINE)
    result = run_tool(server.set_coverage_configuration, 144, {"groups": "demo\\*"})
    assert result["ok"] is False and "nothing was sent" in result["error"]
    assert "not connected" in result["hint"]
    assert cloud.calls == [("POST", CONFIG_DETAILS, {"coveragePluginId": 144})]


def test_set_configuration_returns_a_refusal_instead_of_raising(cloud, run_tool):
    # The body fits the spec (the contract check reads it); the 400 is the Cloud's verdict.
    cloud.on("POST", CONFIG_DETAILS, json_body=configuration())
    cloud.on("POST", CONFIG, status=400,
             json_body={"errors": {"Configuration.Groups": ["The group mask is invalid"]}})
    result = run_tool(server.set_coverage_configuration, 144, {"groups": "demo["})
    assert result["ok"] is False and result["httpStatus"] == 400
    assert result["changed"] == ["groups"]


# --- export / import --------------------------------------------------------------------

EXPORTED = {"originalFileName": "MT5CoveragePlugin_Cov.xlsx", "contentType": "XLSX",
            "signedUrl": "https://storage.example.test/exports/cov.xlsx?sig=1"}


def test_export_returns_the_signed_url_metadata(cloud, run_tool):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    assert run_tool(server.export_coverage_settings, 144) == EXPORTED
    assert cloud.calls == [("POST", EXPORT, {"coveragePluginId": 144})]


def test_export_downloads_the_file_when_asked(cloud, run_tool, tmp_path):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/cov.xlsx", text="xlsx-bytes")
    target = tmp_path / "cov.xlsx"
    result = run_tool(server.export_coverage_settings, 144, save_to=str(target))
    assert target.read_bytes() == b"xlsx-bytes"
    # Saved: the signed link is dropped from the result (it would carry its signature).
    assert result == dict({k: v for k, v in EXPORTED.items() if k != "signedUrl"},
                          savedTo=str(target), savedBytes=10)
    # The signed URL is not a Cloud API call: the PAT must not travel with it.
    assert "authorization" not in cloud.requests[1].headers


def test_export_reports_a_failed_download(cloud, run_tool, tmp_path):
    cloud.on("POST", EXPORT, json_body=EXPORTED)
    cloud.on("GET", "/exports/cov.xlsx", status=403)
    result = run_tool(server.export_coverage_settings, 144, save_to=str(tmp_path / "cov.xlsx"))
    assert result["saveError"] == "download failed: HTTP 403"
    assert list(tmp_path.iterdir()) == []


def test_export_of_an_offline_plugin_is_returned_with_a_hint(cloud, run_tool):
    cloud.on("POST", EXPORT, status=404, json_body=OFFLINE)
    result = run_tool(server.export_coverage_settings, 144)
    assert result["ok"] is False and "not connected" in result["hint"]


def test_floating_leverage_export_still_downloads_through_the_shared_helper(cloud, run_tool, tmp_path):
    fl_export = "/api/v1/config/floating-leverage/export"
    cloud.on("POST", fl_export, json_body=EXPORTED)
    cloud.on("GET", "/exports/cov.xlsx", text="xlsx-bytes")
    target = tmp_path / "fl.xlsx"
    result = run_tool(server.export_floating_leverage, 7, "mt5", save_to=str(target))
    assert cloud.calls[0] == ("POST", fl_export, {"componentId": 7, "serverType": "Mt5"})
    assert target.read_bytes() == b"xlsx-bytes"
    # Saved: the signed link is dropped from the result (it would carry its signature).
    assert result == dict({k: v for k, v in EXPORTED.items() if k != "signedUrl"},
                          savedTo=str(target), savedBytes=10)


def _import(cloud, tmp_path, answer, status=200):
    cloud.on("POST", IMPORT, status=status, json_body=answer)
    source = tmp_path / "settings.xlsx"
    source.write_bytes(b"PK\x03\x04-not-a-real-workbook")
    result = json.loads(run_raw(server.import_coverage_settings, 144, str(source)))
    return result, cloud.requests[0]


def test_import_uploads_the_file_as_multipart_with_the_plugin_id(cloud, tmp_path):
    answer = {"items": [{"status": "Success", "resource": {"importedRowId": 0}}],
              "metaData": {"total": 1, "success": 1, "failed": 0}}
    result, request = _import(cloud, tmp_path, answer)
    assert (request.method, request.url.path) == ("POST", IMPORT)
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b'name="coveragePluginId"\r\n\r\n144\r\n' in request.content
    assert b'name="file"; filename="settings.xlsx"' in request.content
    assert b"PK\x03\x04-not-a-real-workbook" in request.content
    assert result == {"httpStatus": 200, "ok": True, "body": answer, "failed": []}


def test_import_reads_a_failed_item_as_a_rejection_although_the_status_is_200(cloud, tmp_path):
    answer = {"items": [{"status": "Failed", "message": "Groups field is required.",
                         "resource": {"importedRowId": 2}}],
              "metaData": {"total": 1, "success": 0, "failed": 1}}
    result, _ = _import(cloud, tmp_path, answer)
    assert result["httpStatus"] == 200 and result["ok"] is False
    assert result["failed"] == [{"row": 2, "message": "Groups field is required."}]
    assert "REJECTED" in result["error"]


def test_import_returns_a_404_instead_of_raising(cloud, tmp_path):
    result, _ = _import(cloud, tmp_path, UNKNOWN, status=404)
    assert result["ok"] is False and result["httpStatus"] == 404 and result["body"] == UNKNOWN
