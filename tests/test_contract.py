"""The contract check itself (tests/contract.py) and the spec snapshots it reads."""

import importlib.util
import json
import pathlib
import re

import httpx
import pytest

import contract

ROOT = pathlib.Path(__file__).resolve().parent.parent
SET = "/api/v1/config/fix-session-set/profile"

# A small spec in the shape the Cloud's has: a base schema, a command that extends it through
# allOf, additionalProperties false on every part.
SPEC = {
    "x-snapshot": {"prefixes": ["/api/v1/config/thing"]},
    "paths": {
        "/api/v1/config/thing": {
            "post": {"requestBody": {"content": {"application/json": {"schema": {
                "allOf": [{"$ref": "#/components/schemas/Command"}]}}}}},
        },
        "/api/v1/config/thing/upload": {
            "post": {"requestBody": {"content": {"multipart/form-data": {"schema": {
                "required": ["file"], "type": "object", "properties": {
                    "file": {"type": "string", "format": "binary"},
                    "revision": {"type": "integer", "minimum": 1, "maximum": 2147483647},
                    "profileId": {"type": "integer", "minimum": 1,
                                  "maximum": 2147483647}}}}}}},
        },
        "/api/v1/config/thing/stub": {
            "post": {"x-beta": True, "requestBody": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Base"}}}}},
        },
    },
    "components": {"schemas": {
        "Common.Model.ObjectHashBase": {"type": "object", "additionalProperties": False},
        "Hashed": {"allOf": [{"$ref": "#/components/schemas/Common.Model.ObjectHashBase"}, {
            "type": "object", "properties": {"value": {"type": "integer"}},
            "additionalProperties": False}]},
        "OperationQuery": {"required": ["operationId"], "type": "object", "properties": {},
                           "additionalProperties": False},
        "Base": {"type": "object", "properties": {
            "profileId": {"type": "integer", "minimum": 1, "maximum": 10}},
            "additionalProperties": False},
        "Rule": {"type": "object", "required": ["value"], "properties": {
            "patterns": {"type": "array", "items": {"type": "string", "minLength": 1},
                         "nullable": True},
            "value": {"type": "integer"}}, "additionalProperties": False},
        "Command": {"allOf": [{"$ref": "#/components/schemas/Base"}, {
            "type": "object", "required": ["kind"], "properties": {
                "kind": {"type": "string", "enum": ["BidMarkup", "AskMarkup"]},
                "symbol": {"type": "string", "nullable": True},
                "volume": {"type": "number"},
                "flag": {"type": "boolean"},
                "rules": {"type": "array", "minItems": 1,
                          "items": {"$ref": "#/components/schemas/Rule"}},
                "inner": {"allOf": [{"$ref": "#/components/schemas/Rule"}], "nullable": True},
            }, "additionalProperties": False}]},
    }},
}


def _check(body):
    return contract.check_value(SPEC, {"$ref": "#/components/schemas/Command"}, body)


def test_a_body_that_fits_has_no_problem():
    assert _check({"profileId": 3, "kind": "BidMarkup", "symbol": None, "volume": 1,
                   "flag": True, "rules": [{"patterns": ["A*"], "value": 2}],
                   "inner": {"value": 1}}) == []


def test_a_field_of_the_base_part_is_known_through_allof():
    assert _check({"profileId": 1, "kind": "AskMarkup"}) == []


def test_an_unknown_field_is_named():
    problems = _check({"profileId": 1, "kind": "BidMarkup", "coreSymbol": "EURUSD"})
    assert len(problems) == 1 and "unknown field 'coreSymbol'" in problems[0]


def test_names_are_matched_without_letter_case_as_the_cloud_reads_them():
    assert _check({"ProfileId": 1, "KIND": "bidmarkup"}) == []


def test_a_missing_required_field_is_named():
    assert _check({"profileId": 1}) == ["body: the required field 'kind' is missing"]


@pytest.mark.parametrize("body, text", [
    ({"profileId": "1", "kind": "BidMarkup"}, "body.profileId: expected an integer"),
    ({"profileId": True, "kind": "BidMarkup"}, "body.profileId: expected an integer"),
    ({"profileId": 0, "kind": "BidMarkup"}, "below the minimum"),
    ({"profileId": 11, "kind": "BidMarkup"}, "above the maximum"),
    ({"kind": "Spread"}, "is not one of"),
    ({"kind": "BidMarkup", "flag": "true"}, "body.flag: expected boolean"),
    ({"kind": "BidMarkup", "volume": "1"}, "body.volume: expected a number"),
    ({"kind": "BidMarkup", "rules": []}, "fewer than 1 items"),
    ({"kind": "BidMarkup", "rules": {"value": 1}}, "body.rules: expected array"),
    ({"kind": "BidMarkup", "rules": [{"value": "1"}]}, "body.rules[0].value: expected an integer"),
    ({"kind": "BidMarkup", "rules": [{"patterns": [""], "value": 1}]}, "shorter than 1"),
    ({"kind": "BidMarkup", "rules": [{"patterns": ["A"]}]}, "rules[0]: the required field"),
    ({"kind": "BidMarkup", "rules": [{"value": 1, "group": "A"}]}, "unknown field 'group'"),
    ({"kind": "BidMarkup", "inner": {"value": 1, "x": 0}}, "body.inner: unknown field 'x'"),
    ({"kind": None}, "body.kind: null"),
])
def test_each_kind_of_problem_is_found(body, text):
    problems = _check(body)
    assert any(text in p for p in problems), problems


def test_null_is_allowed_where_the_schema_says_nullable():
    assert _check({"kind": "BidMarkup", "inner": None, "symbol": None}) == []


def test_a_path_the_snapshot_does_not_cover_is_not_checked():
    assert contract.check_request("POST", "/api/v1/config/other", "application/json",
                                  b'{"anything": 1}', SPEC) == []


def test_a_covered_path_the_spec_does_not_have_is_an_error():
    problems = contract.check_request("POST", "/api/v1/config/thing/nosuch",
                                      "application/json", b"{}", SPEC)
    assert problems == ["POST /api/v1/config/thing/nosuch: the spec has no such path"]


def test_a_method_the_path_does_not_take_is_an_error():
    problems = contract.check_request("DELETE", "/api/v1/config/thing", "application/json",
                                      b'{"kind": "BidMarkup"}', SPEC)
    assert problems and "has no DELETE" in problems[0]


def test_a_json_body_to_an_upload_endpoint_is_an_error():
    problems = contract.check_request("POST", "/api/v1/config/thing/upload",
                                      "application/json", b"{}", SPEC)
    assert problems and "takes ['multipart/form-data']" in problems[0]


UPLOAD = "/api/v1/config/thing/upload"


def _form(*parts):
    """(content type, body) of a multipart form: a part is (name, value) or (name, file
    name, bytes)."""
    chunks = []
    for part in parts:
        head = f'Content-Disposition: form-data; name="{part[0]}"'
        if len(part) == 3:
            head += f'; filename="{part[1]}"\r\nContent-Type: application/octet-stream'
        data = part[-1] if isinstance(part[-1], bytes) else part[-1].encode()
        chunks.append(b"--b0und\r\n" + head.encode() + b"\r\n\r\n" + data + b"\r\n")
    return "multipart/form-data; boundary=b0und", b"".join(chunks) + b"--b0und--\r\n"


def test_form_parts_reads_a_form_as_httpx_writes_it():
    request = httpx.Request("POST", "https://cloud.example.test" + UPLOAD,
                            data={"profileId": "17713", "revision": "92238"},
                            files={"file": ("p.xlsx", b"PK\x03\x04", "application/x")})
    request.read()
    assert contract.form_parts(request.headers["content-type"], request.content) == [
        ("profileId", False, b"17713"), ("revision", False, b"92238"),
        ("file", True, b"PK\x03\x04")]


def test_a_form_that_fits_has_no_problem():
    content_type, body = _form(("ProfileId", "3"), ("revision", "7"), ("file", "p.xlsx", b"PK"))
    assert contract.check_request("POST", UPLOAD, content_type, body, SPEC) == []


@pytest.mark.parametrize("parts, text", [
    ((("bridgeId", "1"), ("file", "p.xlsx", b"PK")), "unknown form field 'bridgeId'"),
    ((("profileId", "3"),), "the required form field 'file' is missing"),
    ((("profileId", "x"), ("file", "p.xlsx", b"PK")), "form.profileId: expected an integer"),
    ((("profileId", "0"), ("file", "p.xlsx", b"PK")), "below the minimum 1"),
    ((("revision", "2147483648"), ("file", "p.xlsx", b"PK")), "above the maximum"),
    ((("upload", "p.xlsx", b"PK"),), "unknown form field 'upload'"),
    ((("file", "PK"),), "'file' is sent as a value, the form takes a file"),
    ((("revision", "r.txt", b"7"), ("file", "p.xlsx", b"PK")),
     "'revision' is sent as a file, the form takes a value"),
])
def test_each_kind_of_form_problem_is_found(parts, text):
    problems = contract.check_request("POST", UPLOAD, *_form(*parts), SPEC)
    assert any(text in p for p in problems), problems
    assert all(p.startswith(f"POST {UPLOAD} form") for p in problems)


def test_a_form_to_a_json_endpoint_is_an_error():
    problems = contract.check_request("POST", "/api/v1/config/thing",
                                      *_form(("kind", "BidMarkup")), SPEC)
    assert problems and "a multipart form was sent, the endpoint takes ['application/json']" \
        in problems[0]


def test_a_body_that_is_neither_json_nor_a_form_is_an_error():
    problems = contract.check_request("POST", "/api/v1/config/thing", "text/plain", b"x", SPEC)
    assert problems and "a body of type 'text/plain' was sent" in problems[0]


def test_the_bridge_profile_import_form_is_the_cloud_commands():
    # ImportBridgeProfileCommand: ProfileId and Revision (ProfileRequest), File - the form
    # binds them ignoring letter case; the portal sends profileId, revision, file.
    path = "/api/v1/config/bridge/profile/import"
    schema = contract.spec_for(path)["paths"][path]["post"]["requestBody"]["content"][
        "multipart/form-data"]["schema"]
    assert sorted(schema["properties"]) == ["file", "profileId", "revision"]
    assert schema["required"] == ["file"]
    assert schema["properties"]["file"]["format"] == "binary"
    assert schema["properties"]["revision"]["minimum"] == 1


def test_the_problems_carry_the_method_and_the_path():
    problems = contract.check_request("POST", "/api/v1/config/thing", "application/json",
                                      json.dumps({"kind": "BidMarkup", "x": 1}).encode(), SPEC)
    assert problems == [
        "POST /api/v1/config/thing body: unknown field 'x' - the schema has "
        "['flag', 'inner', 'kind', 'profileId', 'rules', 'symbol', 'volume']"]


def test_a_stub_the_spec_marks_beta_is_an_error():
    problems = contract.check_request("POST", "/api/v1/config/thing/stub", "application/json",
                                      b'{"profileId": 1}', SPEC)
    assert problems == ["POST /api/v1/config/thing/stub: the spec marks it BETA - a stub, "
                        "the Cloud answers 501"]


def test_a_required_name_the_schema_does_not_declare_is_still_an_unknown_field():
    # Allowed until 2026-11-24, for the operation queries' operationId: the snapshot script
    # had dropped that field from every schema, the Cloud's spec declares it.
    schema = {"$ref": "#/components/schemas/OperationQuery"}
    assert contract.check_value(SPEC, schema, {}) == [
        "body: the required field 'operationId' is missing"]
    assert any("unknown field 'operationId'" in p
               for p in contract.check_value(SPEC, schema, {"operationId": "aaaaaaaa"}))


def test_the_record_key_is_allowed_only_on_a_model_built_on_object_hash_base():
    hashed = {"$ref": "#/components/schemas/Hashed"}
    assert contract.check_value(SPEC, hashed, {"value": 1, "__hash": "1_2"}) == []
    assert any("unknown field '__hash'" in p for p in contract.check_value(
        SPEC, {"$ref": "#/components/schemas/Base"}, {"profileId": 1, "__hash": "1_2"}))


def test_a_path_with_an_id_is_checked_against_its_template():
    spec = {"paths": {"/api/v1/config/lp/{lpId}": {"delete": {}},
                      "/api/v1/config/lp/all": {"post": {}}},
            "x-snapshot": {"prefixes": ["/api/v1/config"]}, "components": {"schemas": {}}}
    assert contract.spec_path(spec, "/api/v1/config/lp/4101") == "/api/v1/config/lp/{lpId}"
    assert contract.spec_path(spec, "/api/v1/config/lp/all") == "/api/v1/config/lp/all"
    assert contract.spec_path(spec, "/api/v1/config/lp/1/x") is None
    assert contract.check_request("DELETE", "/api/v1/config/lp/4101", "", b"", spec) == []
    assert contract.check_request("DELETE", "/api/v1/config/lp/4101", "application/json",
                                  b"{}", spec) == [
        "DELETE /api/v1/config/lp/4101: a body was sent, the endpoint takes none"]


def _fl_rule_schema():
    return {"$ref": "#/components/schemas/FloatingLeverage.Models.FloatingLeverageRuleModel"}


def test_an_enum_name_fits_an_integer_enum_of_format_enumeration():
    # The FL rule's calculationType: [JsonConverter(typeof(JsonStringEnumConverter))] on the
    # property, so the Cloud reads and writes "Leverage"; the spec lists 0..3.
    spec = _snapshot("configuration")
    enum = {"type": "integer", "format": "Enumeration", "enum": [0, 1]}
    assert contract.check_value(spec, enum, "Leverage") == []
    assert contract.check_value(spec, enum, 1) == []
    assert contract.check_value(spec, enum, " ") == ["body: an empty enum name"]
    assert "expected an integer" in contract.check_value(spec, {"type": "integer"}, "Leverage")[0]
    flat = contract._flat(spec, _fl_rule_schema())
    assert flat["properties"]["calculationType"]["format"] == "Enumeration"


def test_a_hidden_field_is_allowed_only_on_the_command_that_takes_it():
    spec = _snapshot("configuration")
    command = {"$ref": "#/components/schemas/"
                       "FloatingLeverage.Commands.SetFloatingLeverageConfigCommand"}
    body = {"componentId": 1, "serverType": "Mt5", "rules": [], "symbolGroups": [],
            "__skipValidation": True}
    assert contract.check_value(spec, command, body) == []
    assert any("unknown field '__skipValidation'" in p
               for p in contract.check_value(spec, _fl_rule_schema(), {"__skipValidation": 1}))


def test_an_operation_not_in_the_spec_is_skipped_only_while_the_snapshot_lacks_it(monkeypatch):
    monkeypatch.setitem(contract.NOT_IN_SPEC, ("PUT", "/api/v1/config/thing"), "a PR")
    monkeypatch.setitem(contract.NOT_IN_SPEC, ("POST", "/api/v1/config/thing"), "a PR")
    assert contract.check_request("PUT", "/api/v1/config/thing", "application/json",
                                  b'{"anything": 1}', SPEC) == []
    # The snapshot has POST here: the entry no longer hides it, the body is checked.
    problems = contract.check_request("POST", "/api/v1/config/thing", "application/json",
                                      b'{"kind": "BidMarkup", "x": 1}', SPEC)
    assert problems and "unknown field 'x'" in problems[0]


# --- the saved snapshots --------------------------------------------------------------

def _snapshot(document):
    return next(s for s in contract.load_specs() if s["x-snapshot"]["document"] == document)


def test_the_snapshots_cover_both_documents_of_the_whole_api():
    assert sorted(s["x-snapshot"]["document"] for s in contract.load_specs()) == [
        "configuration", "reporting"]
    assert _snapshot("configuration")["x-snapshot"]["prefixes"] == ["/api/v1/config",
                                                                    "/api/v2/config"]
    assert _snapshot("reporting")["x-snapshot"]["prefixes"] == ["/api/v1/report"]
    for spec in contract.load_specs():
        prefixes = spec["x-snapshot"]["prefixes"]
        assert all(any(p.startswith(x) for x in prefixes) for p in spec["paths"])
    assert f"{SET}/schedule/result" in _snapshot("configuration")["paths"]
    assert "/api/v2/config/fix-session/hedging" in _snapshot("configuration")["paths"]
    assert "/api/v1/report/markouts/aggregated" in _snapshot("reporting")["paths"]


def test_no_two_snapshots_cover_the_same_path():
    prefixes = [(p, s["x-snapshot"]["document"]) for s in contract.load_specs()
                for p in s["x-snapshot"]["prefixes"]]
    for a, doc_a in prefixes:
        for b, doc_b in prefixes:
            assert doc_a == doc_b or not a.startswith(b), (a, b)


def test_every_api_path_of_the_server_is_covered_by_a_snapshot():
    # The documents themselves (/api/v1.0/..., /api/v2.0/...) are read by the discovery
    # tools and carry no body; every other path a tool names must be one the check reads.
    text = (ROOT / "server.py").read_text(encoding="utf-8")
    paths = set(re.findall(r"""["'](/api/v\d+/[^"'{]*)""", text))
    assert paths
    assert sorted(p for p in paths if contract.spec_for(p) is None) == []


def test_every_operation_not_in_the_spec_is_still_missing_from_the_snapshot():
    for (method, path), why in contract.NOT_IN_SPEC.items():
        spec = contract.spec_for(path)
        assert spec is not None, path
        assert method.lower() not in spec["paths"].get(path, {}), (
            f"the snapshot has {method} {path} now ({why}): take it out of NOT_IN_SPEC, so "
            "that the tool's bodies are checked")


def test_the_server_calls_no_stub():
    # A tool over a BETA operation answers 501 for everyone: no path of server.py may be one.
    text = (ROOT / "server.py").read_text(encoding="utf-8")
    stubs = {path for spec in contract.load_specs() for path, ops in spec["paths"].items()
             if any(isinstance(op, dict) and op.get("x-beta") for op in ops.values())}
    assert stubs
    named = set(re.findall(r"""["'](/api/v\d+/[^"'{]*)["']""", text))
    assert sorted(named & stubs) == []


def test_every_reference_of_the_snapshots_resolves():
    for spec in contract.load_specs():
        for path, operations in spec["paths"].items():
            for method, operation in operations.items():
                for content in (operation.get("requestBody") or {}).get("content", {}).values():
                    contract._flat(spec, content["schema"])  # raises on a missing schema


def test_a_report_body_is_checked_against_the_reporting_snapshot():
    # Until 2026-10-10 the report tools sent bridgeIds, which no report has: the Cloud
    # ignored it and returned the report unfiltered.
    assert contract.spec_for("/api/v1/report/trade-blotter") is _snapshot("reporting")
    old = _request("POST", "/api/v1/report/trade-blotter",
                   {"filter": {"bridgeIds": [91513]}, "pagination": {"skip": 0, "take": 100}})
    problems = contract.check_requests([old])
    assert len(problems) == 1 and "body.filter: unknown field 'bridgeIds'" in problems[0]


def test_the_operation_status_body_fits_the_spec():
    ok = _request("POST", "/api/v1/config/operation/status",
                  {"operationId": "aaaaaaaa-0000-4000-8000-000000000004"})
    assert contract.check_requests([ok]) == []


def test_a_hedging_v2_entry_read_back_with_its_record_key_fits_the_spec():
    put = _request("PUT", "/api/v2/config/fix-session/hedging", {
        "fixServerId": 448, "senderCompId": "ACME_t",
        "login": [{"login": "ECN_1", "hedgingMultiplier": 50, "__hash": "1_2"}],
        "group": []})
    assert contract.check_requests([put]) == []


def _request(method, path, body):
    return httpx.Request(method, "https://cloud.example.test" + path, json=body)


def test_the_session_set_parameter_write_with_fixsymbol_fits_the_spec():
    ok = _request("POST", f"{SET}/parameter",
                  {"profileId": 645, "type": "HedgingMultiplier", "stringValue": "0",
                   "fixSymbol": "EURUSD"})
    assert contract.check_requests([ok]) == []


def test_the_old_body_with_coresymbol_is_caught():
    # Until 2026-10-09 the tools sent the symbol as coreSymbol: the Cloud ignored it and
    # wrote the DEFAULT of the whole set. This is the finding the check exists for.
    old = _request("POST", f"{SET}/parameter",
                   {"profileId": 645, "type": "HedgingMultiplier", "stringValue": "0",
                    "coreSymbol": "EURUSD"})
    problems = contract.check_requests([old])
    assert len(problems) == 1 and "unknown field 'coreSymbol'" in problems[0]


def test_a_v2_group_override_body_fits_and_a_v1_one_does_not():
    path = "/api/v2/config/fix-session-set/profile/parameter/bid-markup"
    v2 = {"profileId": 645, "fixSymbol": "EURUSD", "value": {
        "quote": {"overrides": [{"patterns": [], "value": 1}]},
        "trade": {"overrides": [{"patterns": ["VIP*"], "value": 2}]}}}
    v1 = {"profileId": 645, "fixSymbol": "EURUSD", "value": {"quote": 1, "trade": 2}}
    assert contract.check_requests([_request("POST", path, v2)]) == []
    assert any("expected object" in p for p in contract.check_requests([_request("POST", path, v1)]))


# --- the snapshot script ----------------------------------------------------------------

def _snapshot_module():
    spec = importlib.util.spec_from_file_location("snapshot_spec",
                                                  ROOT / "scripts" / "snapshot_spec.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_trim_keeps_the_paths_of_the_prefixes_and_what_they_reference():
    spec = {
        "info": {"title": "T"},
        "paths": {
            "/api/v1/config/a/x": {"post": {"summary": "s", "requestBody": {"content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/A"}}}}}},
            "/api/v1/config/b": {"post": {}},
        },
        "components": {"schemas": {
            "A": {"description": "d", "properties": {"b": {"$ref": "#/components/schemas/B"}}},
            "B": {"type": "integer", "example": 3},
            "C": {"type": "string"},
        }},
    }
    out = _snapshot_module().trim_spec(spec, ["/api/v1/config/a"], taken="t",
                                       document="reporting", version="v1.0")
    assert list(out["paths"]) == ["/api/v1/config/a/x"]
    assert sorted(out["components"]["schemas"]) == ["A", "B"]
    assert out["components"]["schemas"]["B"] == {"type": "integer"}
    assert "summary" not in out["paths"]["/api/v1/config/a/x"]["post"]
    assert "x-beta" not in out["paths"]["/api/v1/config/a/x"]["post"]
    assert out["x-snapshot"] == {"document": "reporting", "version": "v1.0", "taken": "t",
                                 "prefixes": ["/api/v1/config/a"], "title": "T"}


def test_trim_keeps_a_field_named_like_a_keyword_of_the_spec():
    # A `properties` map is keyed by field names: `operationId` and `description` there are
    # fields of the body, not the operation's id or a text to drop. Until 2026-11-24 they went
    # with the keywords, and the check read `operationId` as a field the endpoint lacks.
    spec = {
        "paths": {"/api/v1/config/a": {"post": {"operationId": "Run", "requestBody": {"content": {
            "application/json": {"schema": {"$ref": "#/components/schemas/A"}}}}}}},
        "components": {"schemas": {"A": {"description": "d", "type": "object", "properties": {
            "operationId": {"type": "string", "format": "uuid", "description": "d"},
            "description": {"type": "string", "example": "e"},
            "properties": {"type": "object", "description": "d", "properties": {
                "tags": {"type": "array", "items": {"type": "string"}}}}}}}},
    }
    out = _snapshot_module().trim_spec(spec, ["/api/v1/config/a"])
    assert "operationId" not in out["paths"]["/api/v1/config/a"]["post"]
    assert out["components"]["schemas"]["A"] == {"type": "object", "properties": {
        "operationId": {"type": "string", "format": "uuid"},
        "description": {"type": "string"},
        "properties": {"type": "object", "properties": {
            "tags": {"type": "array", "items": {"type": "string"}}}}}}


def test_the_snapshots_hold_the_fields_named_like_a_keyword():
    spec = _snapshot("configuration")

    def fields(name):
        return contract._flat(spec, {"$ref": "#/components/schemas/" + name})["properties"]

    assert "operationId" in fields("Operation.GetOperationStatusQuery")
    assert "operationId" in fields("FixServer.Commands.DeleteScheduledFixSessionSetProfileCommand")
    assert "description" in fields("Symbol.Models.SymbolEditBase")


def test_trim_marks_an_operation_the_spec_calls_beta():
    spec = {"paths": {"/api/v1/config/me/all": {
        "post": {"summary": "Get all matching engines (BETA)"},
        "delete": {"summary": "Delete one"}}}}
    ops = _snapshot_module().trim_spec(spec, ["/api/v1/config/me"])["paths"]["/api/v1/config/me/all"]
    assert ops == {"post": {"x-beta": True}, "delete": {}}


class _Answer:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_fetch_reads_v1_when_the_stand_has_no_v2_of_the_document(monkeypatch):
    asked = []

    def get(url, headers, timeout):
        asked.append(url)
        return _Answer(404) if "/v2.0/" in url else _Answer(200, {"paths": {}})

    monkeypatch.setattr(httpx, "get", get)
    spec, version = _snapshot_module().fetch("https://stand.example.test", "reporting", "pat")
    assert (spec, version) == ({"paths": {}}, "v1.0")
    assert asked == ["https://stand.example.test/api/v2.0/reporting.json",
                     "https://stand.example.test/api/v1.0/reporting.json"]


def test_fetch_takes_v2_when_the_stand_has_it(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda url, headers, timeout: _Answer(200, {"v": url}))
    spec, version = _snapshot_module().fetch("https://stand.example.test", "configuration", "pat")
    assert version == "v2.0" and spec == {"v": "https://stand.example.test/api/v2.0/configuration.json"}


def test_a_prefix_that_is_not_an_api_path_is_refused_before_anything_is_read(
        monkeypatch, tmp_path, capsys):
    # What Git Bash makes of /api/v1/report without MSYS_NO_PATHCONV=1.
    monkeypatch.setenv("YB_CLOUD_PAT_TOKEN", "pat")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("nothing may be read"))
    out = tmp_path / "s.json"
    code = _snapshot_module().main(["snapshot_spec.py", "https://stand.example.test", str(out),
                                    "C:/Program Files/Git/api/v1/report"])
    assert code == 2 and not out.exists()
    assert "MSYS_NO_PATHCONV=1" in capsys.readouterr().err
