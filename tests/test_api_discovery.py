"""API discovery tools: search_api_endpoints and get_api_endpoint_schema.

Which document is read and what happens when it is missing, the cache, the "(BETA)" stubs, and
what the result says about permissions, row caps, truncation and schemas still to resolve.
"""

import asyncio

import httpx
import pytest

import server

CONFIG_V2, CONFIG_V1 = "/api/v2.0/configuration.json", "/api/v1.0/configuration.json"
REPORT_V2, REPORT_V1 = "/api/v2.0/reporting.json", "/api/v1.0/reporting.json"
BASE = "https://cloud.example.test"
ERRORS = {"400": {"description": "Bad Request", "content": {"application/json": {
    "schema": {"$ref": "#/components/schemas/ProblemDetails"}}}}}


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def body_of(name):
    schema = {"allOf": [ref(name)]}
    return {"content": {"application/json": {"schema": schema}, "text/json": {"schema": schema},
                        "application/*+json": {"schema": schema}}}


def answer_of(name):
    return {"200": {"description": "OK", "content": {
        "text/plain": {"schema": ref(name)}, "application/json": {"schema": ref(name)},
        "text/json": {"schema": ref(name)}}}, **ERRORS}


SPEC = {
    "info": {"title": "Your Bourse API, v2.0"},
    "paths": {
        "/api/v1/config/matching-engine/all": {"post": {
            "tags": ["Matching Engine"], "operationId": "SearchMatchingEngine",
            "summary": "Get all matching engines registered in the company (BETA)",
            "description": "Get all matching engines registered in the company \n <br> "
                           "<b>Permissions:</b>    Manager.MatchingEngineView",
            "requestBody": body_of("SearchMatchingEngineQuery"),
            "responses": answer_of("SearchMatchingEngineResponse")}},
        "/api/v1/config/liquidity-provider/restart": {"post": {
            "tags": ["Liquidity Provider"], "operationId": "RestartLiquidityProvider",
            "summary": "Restart the Liquidity Provider connector",
            "description": "Stops and starts the LP connector. \n <br> <b>Permissions:</b>    "
                           "Client.LiquidityProviderStart <b>OR</b> Client.LiquidityProviderStop",
            "requestBody": body_of("RestartCommand"), "responses": {"202": {"description": "ok"}}}},
        "/api/v1/config/symbol": {
            "post": {"tags": ["Symbol"], "operationId": "CreateSymbol",
                     "summary": "Create or edit a collection of core symbols (BETA)"},
            "delete": {"tags": ["Symbol"], "operationId": "DeleteSymbol", "deprecated": True,
                       "summary": "Delete a batch of symbols"},
            "parameters": ["not an operation"]},
        "/api/v1/report/fix-message": {"post": {
            "tags": ["Reporting"], "operationId": "QueryFixMessageReport",
            "summary": "Run FIX Message Report",
            "description": "Get FIX Message Report data \n <br> <b>Permissions:</b>    "
                           "Client.FixMessageView \n <br> <b>Max records:</b> 1,000",
            "requestBody": body_of("FixMessageQuery"),
            "responses": answer_of("FixMessageResponse")}},
        "/api/v1/config/odd": {"get": {"description": "Only a description here"}},
    },
    "components": {"schemas": {
        "SearchMatchingEngineQuery": {"type": "object"},
        "SearchMatchingEngineResponse": {"type": "object"},
        "RestartCommand": {"type": "object", "properties": {"liquidityProviderId": {"type": "integer"}}},
        "FixMessageQuery": {"allOf": [ref("PaginatedQueryFilter")]},
        "PaginatedQueryFilter": {"properties": {"filter": ref("FixMessageFilter"),
                                                "pagination": ref("SkipTakeFilter")}},
        "FixMessageFilter": {"properties": {"makers": {"type": "array"}, "from": ref("RelativeDate")}},
        "SkipTakeFilter": {"properties": {"skip": {"type": "integer"}}},
        "RelativeDate": {"properties": {"type": {"type": "string"}}},
        "FixMessageResponse": {"properties": {"items": {"type": "array", "items": ref("FixMessageModel")}}},
        "FixMessageModel": {"properties": {"raw": {"type": "string"}}},
        "ProblemDetails": {"properties": {"title": {"type": "string"}}},
    }},
}


@pytest.fixture(autouse=True)
def fresh_spec_cache():
    server._spec_cache.clear()
    yield
    server._spec_cache.clear()


def by_path(result):
    return {(e["method"], e["path"]): e for e in result["endpoints"]}


# --- search -----------------------------------------------------------------------

def test_search_reads_the_v2_document_with_a_get(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints)
    assert cloud.calls == [("GET", CONFIG_V2, None)]
    assert result["spec"] == "config" and result["specUrl"] == BASE + CONFIG_V2
    assert result["totalEndpoints"] == result["matched"] == result["returned"] == 6
    assert result["truncated"] is False
    order = [(e["path"], e["method"]) for e in result["endpoints"]]
    assert order == sorted(order) and order[0] == ("/api/v1/config/liquidity-provider/restart", "POST")


def test_search_reads_the_report_document(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints, "fix-message", "report")
    assert cloud.calls == [("GET", REPORT_V2, None)]
    assert result["specUrl"] == BASE + REPORT_V2 and result["matched"] == 1


def test_search_refuses_an_unknown_spec_without_a_request(cloud, run_tool):
    result = run_tool(server.search_api_endpoints, "x", "trading")
    assert result == {"error": "unknown spec 'trading'", "valid": ["config", "report"]}
    assert cloud.calls == []


def test_search_ands_the_words_and_ignores_case(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints, "SYMBOL delete")
    assert list(by_path(result)) == [("DELETE", "/api/v1/config/symbol")]
    assert run_tool(server.search_api_endpoints, "symbol nosuchword")["matched"] == 0


def test_search_matches_the_description_too(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints, "FixMessageView")
    assert list(by_path(result)) == [("POST", "/api/v1/report/fix-message")]


def test_search_entry_carries_permissions_and_the_row_cap(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    entries = by_path(run_tool(server.search_api_endpoints))
    assert entries[("POST", "/api/v1/report/fix-message")] == {
        "method": "POST", "path": "/api/v1/report/fix-message",
        "summary": "Run FIX Message Report", "tags": ["Reporting"],
        "operationId": "QueryFixMessageReport", "permissions": "Client.FixMessageView",
        "maxRecords": 1000}
    restart = entries[("POST", "/api/v1/config/liquidity-provider/restart")]
    assert restart["permissions"] == "Client.LiquidityProviderStart OR Client.LiquidityProviderStop"
    assert "maxRecords" not in restart and "beta" not in restart


def test_search_marks_beta_stubs_and_explains_them(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints)
    entries = by_path(result)
    assert entries[("POST", "/api/v1/config/matching-engine/all")]["beta"] is True
    assert entries[("POST", "/api/v1/config/symbol")]["beta"] is True
    assert "beta" not in entries[("DELETE", "/api/v1/config/symbol")]
    assert "501" in result["betaNote"]


def test_search_without_beta_rows_has_no_beta_note(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    assert "betaNote" not in run_tool(server.search_api_endpoints, "restart")


def test_search_marks_deprecated_and_falls_back_to_the_description(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    entries = by_path(run_tool(server.search_api_endpoints))
    assert entries[("DELETE", "/api/v1/config/symbol")]["deprecated"] is True
    assert entries[("GET", "/api/v1/config/odd")]["summary"] == "Only a description here"


def test_search_says_when_the_list_is_cut(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.search_api_endpoints, "", "config", 2)
    assert (result["matched"], result["returned"], result["truncated"]) == (6, 2, True)
    assert len(result["endpoints"]) == 2


# --- which document, and the cache ---------------------------------------------------

def test_spec_is_downloaded_once_for_both_tools(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    run_tool(server.search_api_endpoints, "symbol")
    run_tool(server.search_api_endpoints, "restart")
    run_tool(server.get_api_endpoint_schema, "/api/v1/config/symbol")
    assert cloud.calls == [("GET", CONFIG_V2, None)]


def test_spec_is_downloaded_again_when_the_cache_is_old(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    run_tool(server.search_api_endpoints)
    stamp, doc, path = server._spec_cache["config"]
    server._spec_cache["config"] = (stamp - server._SPEC_TTL - 1, doc, path)
    run_tool(server.search_api_endpoints)
    assert len(cloud.calls) == 2


def test_each_spec_has_its_own_cache_entry(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    cloud.on("GET", REPORT_V2, json_body={"paths": {}})
    assert run_tool(server.search_api_endpoints)["totalEndpoints"] == 6
    assert run_tool(server.search_api_endpoints, "", "report")["totalEndpoints"] == 0


def test_spec_falls_back_to_v1_when_v2_is_missing(cloud, run_tool):
    cloud.on("GET", REPORT_V2, status=404)
    cloud.on("GET", REPORT_V1, json_body=SPEC)
    result = run_tool(server.search_api_endpoints, "", "report")
    assert [c[1] for c in cloud.calls] == [REPORT_V2, REPORT_V1]
    assert result["specUrl"] == BASE + REPORT_V1 and result["totalEndpoints"] == 6
    run_tool(server.search_api_endpoints, "", "report")
    assert len(cloud.calls) == 2


def test_spec_falls_back_when_v2_answers_with_a_page(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, text="<!DOCTYPE html><html>Sign in</html>")
    cloud.on("GET", CONFIG_V1, json_body=SPEC)
    assert run_tool(server.search_api_endpoints)["specUrl"] == BASE + CONFIG_V1


def test_spec_falls_back_when_v2_is_json_but_not_a_spec(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body={"detail": "nope"})
    cloud.on("GET", CONFIG_V1, json_body=SPEC)
    assert run_tool(server.search_api_endpoints)["specUrl"] == BASE + CONFIG_V1


def test_spec_missing_everywhere_names_both_urls(cloud):
    cloud.on("GET", CONFIG_V2, status=404)
    cloud.on("GET", CONFIG_V1, text="<html>Not Found</html>")
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(server.search_api_endpoints("x"))
    assert BASE + CONFIG_V2 in str(exc.value) and BASE + CONFIG_V1 in str(exc.value)
    assert server._spec_cache == {}


def test_spec_error_other_than_404_is_raised_as_it_is(cloud):
    cloud.on("GET", CONFIG_V2, status=500, json_body={"title": "Application error."})
    with pytest.raises(httpx.HTTPStatusError, match="500"):
        asyncio.run(server.get_api_endpoint_schema("/api/v1/config/symbol"))
    assert [c[1] for c in cloud.calls] == [CONFIG_V2]


# --- schema ----------------------------------------------------------------------------

FIX_PATH = "/api/v1/report/fix-message"


def test_schema_depth_one_lists_what_is_still_unresolved(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "post", "report", 1, True)
    assert list(result["schemas"]) == ["FixMessageQuery"]
    assert result["unresolvedRefs"] == ["PaginatedQueryFilter"]
    assert "responses" not in result


def test_schema_follows_refs_to_the_depth_asked(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "post", "report", 3, True)
    assert sorted(result["schemas"]) == ["FixMessageFilter", "FixMessageQuery",
                                         "PaginatedQueryFilter", "SkipTakeFilter"]
    assert result["unresolvedRefs"] == ["RelativeDate"]
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "post", "report", 5, True)
    assert "RelativeDate" in result["schemas"] and "unresolvedRefs" not in result


def test_schema_with_responses_includes_their_schemas(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "POST", "report", 1)
    assert sorted(result["schemas"]) == ["FixMessageQuery", "FixMessageResponse", "ProblemDetails"]
    assert set(result["responses"]) == {"200", "400"}


def test_schema_keeps_one_content_type(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "post", "report")
    assert list(result["requestBody"]["content"]) == ["application/json"]
    assert list(result["responses"]["200"]["content"]) == ["application/json"]
    assert result["requestBody"]["content"]["application/json"]["schema"] == {
        "allOf": [ref("FixMessageQuery")]}


def test_schema_carries_the_description_permissions_and_row_cap(cloud, run_tool):
    cloud.on("GET", REPORT_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, FIX_PATH, "post", "report", 1, True)
    assert result["path"] == FIX_PATH and result["method"] == "POST"
    assert result["summary"] == "Run FIX Message Report"
    assert result["description"] == ("Get FIX Message Report data Permissions: "
                                     "Client.FixMessageView Max records: 1,000")
    assert result["permissions"] == "Client.FixMessageView" and result["maxRecords"] == 1000
    assert result["tags"] == ["Reporting"] and result["parameters"] == []
    assert "beta" not in result and "betaNote" not in result


def test_schema_of_a_beta_stub_says_so(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, "/api/v1/config/matching-engine/all")
    assert result["beta"] is True and "501" in result["betaNote"]
    assert result["permissions"] == "Manager.MatchingEngineView"


def test_schema_of_a_deprecated_operation(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, "/api/v1/config/symbol", "DELETE")
    assert result["deprecated"] is True and result["requestBody"] == {}
    assert result["schemas"] == {} and "unresolvedRefs" not in result


def test_schema_unknown_method_lists_the_methods_there(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, "/api/v1/config/symbol", "put")
    assert result["error"] == "no PUT operation at /api/v1/config/symbol"
    assert result["methodsAtThisPath"] == ["delete", "post"]


def test_schema_unknown_path(cloud, run_tool):
    cloud.on("GET", CONFIG_V2, json_body=SPEC)
    result = run_tool(server.get_api_endpoint_schema, "/api/v1/config/nope")
    assert result["methodsAtThisPath"] == [] and "search_api_endpoints" in result["hint"]


def test_schema_refuses_an_unknown_spec_without_a_request(cloud, run_tool):
    result = run_tool(server.get_api_endpoint_schema, "/x", "post", "trading")
    assert result["error"] == "unknown spec 'trading'" and cloud.calls == []
