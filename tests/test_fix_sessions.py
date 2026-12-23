"""FIX-session (taker) tools: what each sends to the Cloud and how it reads the answer.

The request bodies were checked against the Cloud's API, and every guard has a test.
"""

import asyncio
import json

import httpx
import pytest

import server

FIX = "/api/v1/config/fix-session"
TAKER = FIX + "/taker"
DETAILS = FIX + "/details"
PARAMS = FIX + "/parameter/all"
PARAM = FIX + "/parameter"
HEDGING = FIX + "/hedging"
HEDGING_V2 = "/api/v2/config/fix-session/hedging"

SERVER, SENDER = 448, 1700000001
IDENT = {"FixServerId": SERVER, "SenderCompId": "ACME_t"}
SECRET = "s3cr3t-Session-Pa55"
NO_ACCESS = {"title": "Access denied", "status": 403, "detail": "No access"}


def session(name, taker_id=SERVER, sender_id=SENDER, kind="TradeSession"):
    return {"takerId": taker_id, "takerSenderId": sender_id, "fixSessionType": kind,
            "fixSessionName": name, "senderCompId": name, "targetCompId": None,
            "remoteHost": None, "remotePort": 0, "isDeleted": False}


def page(rows, total=None, takers=None):
    answer = {"items": rows, "metaData": {"total": len(rows) if total is None else total,
                                          "hasMore": False}}
    if takers is not None:
        answer["refs"] = {"takers": takers}
    return answer


def parameter(name, value, kind="String", known=False):
    return {"name": name, "type": kind, "value": value, "isKnownParameter": known}


def run_raw(tool, *args, **kwargs) -> str:
    return asyncio.run(tool(*args, **kwargs))


# --- get_fix_sessions_by_taker ----------------------------------------------------------

def test_taker_list_without_a_filter_pages_as_asked_and_computes_has_more(cloud, run_tool):
    cloud.on("POST", TAKER, json_body=page([session("A_q"), session("A_t")], total=10))
    result = run_tool(server.get_fix_sessions_by_taker, skip=4, take=2)
    assert cloud.calls == [("POST", TAKER, {"skip": 4, "take": 2})]
    assert result["metaData"] == {"total": 10, "hasMore": True}   # the Cloud said false


def test_taker_list_keeps_take_inside_the_range_the_api_accepts(cloud, run_tool):
    cloud.on("POST", TAKER, json_body=page([]))
    run_tool(server.get_fix_sessions_by_taker, take=0)
    run_tool(server.get_fix_sessions_by_taker, take=5000)
    assert [c[2]["take"] for c in cloud.calls] == [1, 1000]


def test_taker_list_filters_by_the_internal_id_itself(cloud, run_tool):
    # The query has no `fixServerId`: the Cloud ignored it and returned every session.
    rows = [session("A_q", kind="QuoteSession"), session("A_t"),
            session("B_t", taker_id=449, sender_id=1700000003), session("C_t")]
    cloud.on("POST", TAKER, json_body=page(rows, takers=[
        {"componentId": str(SENDER), "name": "ACME-FIX"},
        {"componentId": "1700000003", "name": "OTHER-FIX"}]))
    result = run_tool(server.get_fix_sessions_by_taker, SERVER, skip=1, take=1)
    assert cloud.calls == [("POST", TAKER, {"skip": 0, "take": 1000})]
    assert [r["senderCompId"] for r in result["items"]] == ["A_t"]
    assert result["metaData"] == {"total": 3, "hasMore": True}
    assert result["refs"]["takers"] == [{"componentId": str(SENDER), "name": "ACME-FIX"}]
    assert "fixServerIdsSeen" not in result


def test_taker_list_reads_every_page_before_filtering(cloud, run_tool):
    cloud.on("POST", TAKER, json_body=page([session(f"S{i}_t", taker_id=449) for i in range(1000)]))
    cloud.on("POST", TAKER, json_body=page([session("A_t"), session("B_t", taker_id=449)]))
    result = run_tool(server.get_fix_sessions_by_taker, SERVER)
    assert [c[2] for c in cloud.calls] == [{"skip": 0, "take": 1000}, {"skip": 1000, "take": 1000}]
    assert [r["senderCompId"] for r in result["items"]] == ["A_t"]
    assert result["metaData"] == {"total": 1, "hasMore": False}


def test_taker_list_names_the_servers_it_saw_when_the_id_matches_none(cloud, run_tool):
    cloud.on("POST", TAKER, json_body=page([session("A_t"), session("B_t", taker_id=449)]))
    result = run_tool(server.get_fix_sessions_by_taker, SENDER)   # the sender id, a common slip
    assert result["items"] == [] and result["metaData"] == {"total": 0, "hasMore": False}
    assert result["fixServerIdsSeen"] == [448, 449]


# --- get_fix_session_details ------------------------------------------------------------

def test_details_asks_by_fix_server_with_paging_and_computes_has_more(cloud, run_tool):
    rows = [{"fixSessionId": 427, "senderCompId": "A_q", "status": "Unknown"},
            {"fixSessionId": 427, "senderCompId": "A_t", "status": "Unknown"}]
    cloud.on("POST", DETAILS, json_body=page(rows, total=10))
    result = run_tool(server.get_fix_session_details, SERVER, take=2)
    # `fixSessionId` is not a field of the query; a body without `take` is a 400.
    assert cloud.calls == [("POST", DETAILS, {"fixServerId": SERVER, "includeStatus": False,
                                              "skip": 0, "take": 2})]
    assert result["metaData"] == {"total": 10, "hasMore": True}
    assert [r["fixSessionId"] for r in result["items"]] == [427, 427]


def test_details_asks_for_the_status_only_on_request(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body=page([]))
    run_tool(server.get_fix_session_details, SERVER, include_status=True, skip=5, take=7)
    assert cloud.calls[0][2] == {"fixServerId": SERVER, "includeStatus": True, "skip": 5, "take": 7}


def test_details_with_the_status_waits_longer_for_the_answer(cloud, run_tool, monkeypatch):
    # The status comes from a query that is slow on a large FIX server.
    cloud.on("POST", DETAILS, json_body=page([]))
    faked, timeouts = server.httpx.AsyncClient, []

    def client(*args, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return faked(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    run_tool(server.get_fix_session_details, SERVER)
    run_tool(server.get_fix_session_details, SERVER, include_status=True)
    assert timeouts == [30.0, 90.0]


# The Cloud's 404 names the id, not the reason; the tool reads the PAT's own list to say
# which. A model given the bare 404 called a six-digit id "a ten-digit sender id".

def _not_found(cloud, fix_server_id):
    cloud.on("POST", DETAILS, status=404,
             json_body={"detail": f"FIX server with id={fix_server_id} not found"})


def test_details_404_names_the_fix_server_whose_sender_id_was_passed(cloud):
    _not_found(cloud, SENDER)
    cloud.on("POST", TAKER, json_body=page([session("ACME_q"), session("ACME_t")]))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_details, SENDER)
    text = str(raised.value)
    assert f"id={SENDER} not found" in text  # the Cloud's own message stays
    assert f"{SENDER} is the sender id of FIX server {SERVER}" in text
    assert f"fix_server_id={SERVER}" in text


def test_details_404_lists_the_internal_ids_the_pat_sees(cloud):
    _not_found(cloud, 999)
    cloud.on("POST", TAKER, json_body=page([session("A_t"),
                                            session("B_t", taker_id=9, sender_id=SENDER + 1)]))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_details, 999)
    text = str(raised.value)
    assert "no FIX server this PAT sees has the id 999" in text
    assert f"{SERVER}, 9" in text
    assert "sender id of" not in text


def test_details_404_with_no_fix_server_seen_points_to_the_faq(cloud):
    _not_found(cloud, 999)
    cloud.on("POST", TAKER, json_body=page([]))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_details, 999)
    assert 'get_faq("empty_list")' in str(raised.value)


def test_details_404_keeps_the_clouds_error_when_the_list_fails_too(cloud):
    _not_found(cloud, 999)
    cloud.on("POST", TAKER, status=403, json_body=NO_ACCESS)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_details, 999)
    text = str(raised.value)
    assert "id=999 not found" in text
    assert "takerId of get_fix_sessions_by_taker" in text


def test_details_other_errors_read_no_list(cloud):
    cloud.on("POST", DETAILS, status=403, json_body=NO_ACCESS)
    with pytest.raises(httpx.HTTPStatusError):
        run_raw(server.get_fix_session_details, SERVER)
    assert [path for _, path, _ in cloud.calls] == [DETAILS]


# --- get_fix_session_parameters ---------------------------------------------------------

def test_parameters_are_read_by_server_and_session(cloud, run_tool):
    answer = {"items": [parameter("ClientAccountGroupTag", "583"),
                        parameter("BidMarkup", "5", "Integer", known=True)]}
    cloud.on("POST", PARAMS, json_body=answer)
    assert run_tool(server.get_fix_session_parameters, SERVER, "ACME_t") == answer
    assert cloud.calls == [("POST", PARAMS, IDENT)]


def test_parameters_mask_a_password_by_type_and_by_name(cloud):
    cloud.on("POST", PARAMS, json_body={"items": [
        parameter("Password", SECRET), parameter("LpKey", SECRET, "Password"),
        parameter("UserPassword", ""), parameter("TargetCompId", "ACME")]})
    text = run_raw(server.get_fix_session_parameters, SERVER, "ACME_t")
    result = json.loads(text)
    assert SECRET not in text
    assert [p["value"] for p in result["items"]] == ["***", "***", "", "ACME"]
    assert result["maskedSecrets"] == 2


# --- update_fix_session_parameter -------------------------------------------------------

def test_update_sends_the_given_type_in_the_clouds_spelling(cloud, run_tool):
    cloud.on("POST", PARAM, status=202)
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "583", "integer")
    assert cloud.calls == [("POST", PARAM, {**IDENT, "Name": "Tag", "Value": "583",
                                           "Type": "Integer"})]
    assert result == {"httpStatus": 202, "ok": True, "sentType": "Integer"}


def test_update_refuses_a_type_the_cloud_does_not_have(cloud, run_tool):
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "583", "Number")
    assert "param_type 'Number' is not valid" in result["error"]
    assert cloud.calls == []


def test_update_never_sends_a_type_the_cloud_cannot_read_back(cloud, run_tool):
    for given, named in (("Decimal", "Decimal"), ("nullableinteger", "NullableInteger"),
                         (" NullableDouble ", "NullableDouble")):
        result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "1", given)
        assert f"param_type '{named}' is never sent" in result["error"], given
        assert "Nothing was sent" in result["error"]
        for offered in ("String", "Boolean", "Double", "Integer", "Password"):
            assert offered in result["error"]
    assert cloud.calls == []


def test_update_without_a_type_does_not_keep_a_type_the_cloud_cannot_read_back(cloud, run_tool):
    cloud.on("POST", PARAMS, json_body={"items": [parameter("Tag", "1.5", "Decimal")]})
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "2.5")
    assert "needs param_type" in result["error"] and "Decimal" not in result["error"]
    assert cloud.calls == [("POST", PARAMS, IDENT)]


def test_update_without_a_type_keeps_the_type_the_parameter_has(cloud, run_tool):
    # The request needs a type: an omitted one is not inferred, it is sent as "unknown".
    cloud.on("POST", PARAMS, json_body={"items": [parameter("Tag", "1", "Integer"),
                                                  parameter("Other", "x")]})
    cloud.on("POST", PARAM, status=202)
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "583")
    assert cloud.calls == [("POST", PARAMS, IDENT),
                           ("POST", PARAM, {**IDENT, "Name": "Tag", "Value": "583",
                                            "Type": "Integer"})]
    assert result["sentType"] == "Integer"


def test_update_refuses_a_new_parameter_without_a_type(cloud, run_tool):
    cloud.on("POST", PARAMS, json_body={"items": [parameter("Other", "x")]})
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "583")
    assert "needs param_type" in result["error"] and "Nothing was sent" in result["error"]
    assert cloud.calls == [("POST", PARAMS, IDENT)]


def test_update_sends_nothing_when_the_parameters_cannot_be_read(cloud, run_tool):
    cloud.on("POST", PARAMS, status=403, json_body=NO_ACCESS)
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "583")
    assert (result["httpStatus"], result["ok"], result["body"]) == (403, False, NO_ACCESS)
    assert "nothing was sent" in result["error"]
    assert cloud.calls == [("POST", PARAMS, IDENT)]


def test_update_returns_a_refusal_instead_of_raising(cloud, run_tool):
    cloud.on("POST", PARAM, status=403, json_body=NO_ACCESS)
    result = run_tool(server.update_fix_session_parameter, SERVER, "ACME_t", "Tag", "1", "String")
    assert (result["httpStatus"], result["ok"], result["body"]) == (403, False, NO_ACCESS)


# --- delete_fix_session_parameter -------------------------------------------------------

def test_delete_reads_first_and_deletes_a_parameter_that_is_there(cloud, run_tool):
    cloud.on("POST", PARAMS, json_body={"items": [parameter("Tag", "583")]})
    cloud.on("DELETE", PARAM, status=202)
    result = run_tool(server.delete_fix_session_parameter, SERVER, "ACME_t", "Tag")
    assert cloud.calls == [("POST", PARAMS, IDENT), ("DELETE", PARAM, {**IDENT, "Name": "Tag"})]
    assert result == {"httpStatus": 202, "ok": True}


def test_delete_sends_nothing_for_a_name_the_session_does_not_have(cloud, run_tool):
    # The Cloud answers 202 for it and deletes nothing.
    cloud.on("POST", PARAMS, json_body={"items": [parameter("Tag", "583"),
                                                  parameter("Password", SECRET)]})
    text = run_raw(server.delete_fix_session_parameter, SERVER, "ACME_t", "tag")
    result = json.loads(text)
    assert result["ok"] is False and "nothing was sent" in result["error"]
    assert result["parameters"] == ["Tag", "Password"]
    assert SECRET not in text
    assert cloud.calls == [("POST", PARAMS, IDENT)]


def test_delete_sends_nothing_when_the_parameters_cannot_be_read(cloud, run_tool):
    cloud.on("POST", PARAMS, status=404, json_body={"detail": "FIX server with id=448 not found"})
    result = run_tool(server.delete_fix_session_parameter, SERVER, "ACME_t", "Tag")
    assert result["httpStatus"] == 404 and "nothing was sent" in result["error"]
    assert cloud.calls == [("POST", PARAMS, IDENT)]


# --- hedging, v1 ------------------------------------------------------------------------

HEDGE_ID = {"fixServerId": SERVER, "senderCompId": "ACME_t"}
GROUP = {"includedGroups": ["*"], "excludedGroups": [], "coreSymbols": None,
         "minVolume": 1, "maxVolume": 100, "hedgingMultiplier": 0}


def test_hedging_v1_reads_by_server_and_session(cloud, run_tool):
    rules = {"login": [{"login": 1001, "hedgingMultiplier": 50}], "group": [GROUP]}
    cloud.on("POST", HEDGING, json_body=rules)
    assert run_tool(server.get_fix_session_hedging, SERVER, "ACME_t") == rules
    assert cloud.calls == [("POST", HEDGING, HEDGE_ID)]


@pytest.mark.parametrize("lists", [{}, {"login": []}, {"group": []}])
def test_hedging_set_refuses_a_call_without_both_lists(cloud, lists):
    # An omitted list is stored as [] and deletes every rule of that kind.
    with pytest.raises(ValueError, match="Pass both lists"):
        run_raw(server.set_fix_session_hedging, SERVER, "ACME_t", **lists)
    assert cloud.calls == []


def test_hedging_set_v1_puts_both_lists_between_two_reads(cloud, run_tool):
    before = {"login": [], "group": []}
    after = {"login": [{"login": 1001, "hedgingMultiplier": 50}], "group": []}
    cloud.on("POST", HEDGING, json_body=before)
    cloud.on("POST", HEDGING, json_body=after)
    cloud.on("PUT", HEDGING, status=202)
    new_login = [{"login": 1001, "hedgingMultiplier": 50}]
    result = run_tool(server.set_fix_session_hedging, SERVER, "ACME_t", login=new_login, group=[])
    assert cloud.calls == [("POST", HEDGING, HEDGE_ID),
                           ("PUT", HEDGING, {**HEDGE_ID, "login": new_login, "group": []}),
                           ("POST", HEDGING, HEDGE_ID)]
    assert (result["before"], result["after"], result["changed"]) == (before, after, True)
    assert result["result"] == {"httpStatus": 202, "ok": True}


def test_hedging_set_returns_a_400_body_instead_of_raising(cloud, run_tool):
    refusal = {"status": 400, "errors": {"Login": ["cannot have duplicate logins."]}}
    cloud.on("POST", HEDGING, json_body={"login": [], "group": []})
    cloud.on("PUT", HEDGING, status=400, json_body=refusal)
    result = run_tool(server.set_fix_session_hedging, SERVER, "ACME_t", login=[], group=[])
    assert result["result"] == {"httpStatus": 400, "ok": False, "body": refusal}
    assert result["changed"] is False


# --- hedging, v2 ------------------------------------------------------------------------

def test_hedging_v2_explains_the_empty_404_of_a_build_without_the_route(cloud):
    cloud.on("POST", HEDGING_V2, status=404)
    cloud.serve_spec("configuration", "POST " + HEDGING)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_hedging_v2, SERVER, "ACME_t")
    assert "this Cloud build has no POST " + HEDGING_V2 in str(raised.value)
    assert "get_fix_session_hedging reads the session through v1" in str(raised.value)


def test_hedging_v2_adds_no_route_hint_to_a_404_that_names_its_cause(cloud):
    cloud.on("POST", HEDGING_V2, status=404, json_body={"detail": "FIX server with id=448 not found"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_raw(server.get_fix_session_hedging_v2, SERVER, "ACME_t")
    assert "id=448 not found" in str(raised.value)
    assert "this Cloud build has no" not in str(raised.value)


def test_hedging_v2_marks_the_entries_v1_also_lists(cloud, run_tool):
    cloud.on("POST", HEDGING_V2, json_body={"login": [
        {"login": "1001", "hedgingMultiplier": 50}, {"login": "ECN_1", "hedgingMultiplier": 0},
        {"login": "18446744073709551615", "hedgingMultiplier": 10}], "group": []})
    # v1 types login as int64: the uint64 maximum reads -1.
    cloud.on("POST", HEDGING, json_body={"login": [{"login": 1001}, {"login": -1}], "group": []})
    result = run_tool(server.get_fix_session_hedging_v2, SERVER, "ACME_t", with_v1=True)
    assert cloud.calls == [("POST", HEDGING_V2, HEDGE_ID), ("POST", HEDGING, HEDGE_ID)]
    assert [e["inV1"] for e in result["login"]] == [True, False, True]
    assert result["v1LoginCount"] == 2


def test_hedging_set_v2_puts_both_lists_between_two_reads(cloud, run_tool):
    # The v2 body: string and numeric accounts, a group rule. The contract check reads it
    # against the spec snapshot.
    before = {"login": [{"login": "ECN_1", "hedgingMultiplier": 0, "__hash": "1_ECN_1"}],
              "group": []}
    new_login = [{"login": "ECN_1", "hedgingMultiplier": 50, "__hash": "1_ECN_1"},
                 {"login": "1001", "hedgingMultiplier": 100}]
    group = [{"includedGroups": ["real\\*"], "excludedGroups": None, "coreSymbols": None,
              "minVolume": 0, "maxVolume": 100, "hedgingMultiplier": 100}]
    cloud.on("POST", HEDGING_V2, json_body=before)
    cloud.on("POST", HEDGING_V2, json_body={"login": new_login, "group": group})
    cloud.on("PUT", HEDGING_V2, status=202)
    result = run_tool(server.set_fix_session_hedging_v2, SERVER, "ACME_t", login=new_login,
                      group=group)
    assert [c[:2] for c in cloud.calls] == [("POST", HEDGING_V2), ("PUT", HEDGING_V2),
                                            ("POST", HEDGING_V2)]
    assert cloud.calls[1][2] == {**HEDGE_ID, "login": new_login, "group": group}
    assert result["result"]["httpStatus"] == 202 and result["changed"] is True
    assert result["raw"] is False


@pytest.mark.contract_exempt  # raw_body exists for negative tests: this one breaks the spec
def test_hedging_set_v2_sends_a_raw_body_verbatim(cloud, run_tool):
    raw = {**HEDGE_ID, "login": None, "unlisted": True}
    cloud.on("POST", HEDGING_V2, json_body={"login": [], "group": []})
    cloud.on("PUT", HEDGING_V2, status=202)
    result = run_tool(server.set_fix_session_hedging_v2, SERVER, "ACME_t", raw_body=raw)
    assert cloud.calls[1] == ("PUT", HEDGING_V2, raw)
    assert result["raw"] is True


def test_hedging_set_v2_refuses_a_raw_body_for_another_session(cloud):
    with pytest.raises(ValueError, match="same fixServerId / senderCompId"):
        run_raw(server.set_fix_session_hedging_v2, SERVER, "ACME_t",
                raw_body={"fixServerId": SERVER, "senderCompId": "OTHER_t", "login": []})
    with pytest.raises(ValueError, match="do not pass login / group"):
        run_raw(server.set_fix_session_hedging_v2, SERVER, "ACME_t", login=[],
                raw_body={**HEDGE_ID, "login": []})
    with pytest.raises(ValueError, match="Pass both lists"):
        run_raw(server.set_fix_session_hedging_v2, SERVER, "ACME_t", login=[])
    assert cloud.calls == []
