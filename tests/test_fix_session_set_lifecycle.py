"""The FIX session set tools around a profile's life: the account id of a set, and a
profile's clone, rename, removal, stored content and reset.

Every request body is the contract of its endpoint - the cloud fixture also checks each one
against the spec snapshot - and every guard has a test that fails without it.
"""

import httpx
import pytest

import server

V1 = "/api/v1/config/fix-session-set/profile"
SETS = "/api/v1/config/fix-session-set/all"
SESSIONS = "/api/v1/config/fix-session/details"
ACCOUNT = "/api/v1/config/fix-session-set/account-id"

SET, OTHER_SET, FIX_SERVER = 430, 431, 448


def set_row(set_id, server_id=FIX_SERVER):
    return {"id": set_id, "fixServerId": server_id, "fixServerSenderId": 1700000001,
            "sessions": [{"senderCompId": f"S{set_id}_q", "type": "QuoteSession"},
                         {"senderCompId": f"S{set_id}_t", "type": "TradeSession"}]}


def sets_answer(*set_ids):
    rows = [set_row(i) for i in set_ids]
    return {"items": rows, "metaData": {"total": len(rows), "hasMore": False}, "refs": {}}


def session(set_id, kind, account):
    letter = {"QuoteSession": "q", "TradeSession": "t", "StpSession": "s"}[kind]
    return {"fixSessionId": set_id, "senderCompId": f"S{set_id}_{letter}",
            "fixSessionType": kind, "accountId": account, "isEnabled": True, "status": "Unknown"}


def sessions_answer(*rows):
    return {"items": list(rows), "metaData": {"total": len(rows), "hasMore": False}}


def both(set_id, account):
    return [session(set_id, "QuoteSession", account), session(set_id, "TradeSession", account)]


SESSIONS_BODY = {"fixServerId": FIX_SERVER, "includeStatus": False, "skip": 0, "take": 1000}


# --- set_fix_session_set_account_id ---------------------------------------------------------

def test_account_id_is_written_between_two_reads_of_the_sets_own_sessions(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer(SET, OTHER_SET))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(*both(SET, "7001"),
                                                         *both(OTHER_SET, "9999")))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(*both(SET, "7002"),
                                                         *both(OTHER_SET, "9999")))
    cloud.on("PUT", ACCOUNT, status=202)
    result = run_tool(server.set_fix_session_set_account_id, SET, 7002)
    assert cloud.calls == [
        ("POST", SETS, {"skip": 0, "take": 1000}),
        ("POST", SESSIONS, SESSIONS_BODY),
        ("PUT", ACCOUNT, {"fixSessionSetId": SET, "accountId": 7002}),
        ("POST", SETS, {"skip": 0, "take": 1000}),
        ("POST", SESSIONS, SESSIONS_BODY),
    ]
    assert result["changed"] is True and "warning" not in result
    assert result["before"] == [
        {"senderCompId": "S430_q", "type": "QuoteSession", "accountId": "7001"},
        {"senderCompId": "S430_t", "type": "TradeSession", "accountId": "7001"}]
    assert [s["accountId"] for s in result["after"]] == ["7002", "7002"]   # the other set left out


def test_account_id_already_set_sends_nothing(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer(SET))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(*both(SET, "7001")))
    result = run_tool(server.set_fix_session_set_account_id, SET, 7001)
    assert [c[0] for c in cloud.calls] == ["POST", "POST"]            # no PUT
    assert result["changed"] is False and "Nothing was sent" in result["note"]


def test_account_id_is_sent_when_only_one_session_differs(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer(SET))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(
        session(SET, "QuoteSession", "7001"), session(SET, "TradeSession", "7002")))
    cloud.on("PUT", ACCOUNT, status=202)
    result = run_tool(server.set_fix_session_set_account_id, SET, 7001)
    assert ("PUT", ACCOUNT, {"fixSessionSetId": SET, "accountId": 7001}) in cloud.calls
    # The fake Cloud repeats its one answer, so the trade session still reads the old id.
    assert result["changed"] is True and "S430_t" in result["warning"]


def test_account_id_of_a_set_the_pat_does_not_see_is_refused_here(cloud, run_tool):
    # The tool keeps to the PAT's own list.
    cloud.on("POST", SETS, json_body=sets_answer(OTHER_SET))
    result = run_tool(server.set_fix_session_set_account_id, SET, 7002)
    assert cloud.calls == [("POST", SETS, {"skip": 0, "take": 1000})]
    assert "not among the sets this PAT sees" in result["error"]


def test_account_id_out_of_the_commands_range_is_refused_before_any_request(cloud, run_tool):
    for bad in (-1, 9223372036854775808, True, 7001.0, "7001"):
        result = run_tool(server.set_fix_session_set_account_id, SET, bad)
        assert "Nothing was sent" in result["error"], bad
    assert cloud.calls == []


def test_a_refused_account_write_returns_the_sessions_as_they_read_afterwards(cloud, run_tool):
    # The STP, quote and trade sessions are written one after another.
    cloud.on("POST", SETS, json_body=sets_answer(SET))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(*both(SET, "7001")))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(
        session(SET, "QuoteSession", "7002"), session(SET, "TradeSession", "7001")))
    cloud.on("PUT", ACCOUNT, status=500, json_body={"status": 500, "traceId": "t"})
    result = run_tool(server.set_fix_session_set_account_id, SET, 7002)
    assert result["httpStatus"] == 500 and "one by one" in result["error"]
    assert [s["accountId"] for s in result["before"]] == ["7001", "7001"]
    assert [s["accountId"] for s in result["after"]] == ["7002", "7001"]


def test_a_set_without_a_session_row_is_refused(cloud, run_tool):
    cloud.on("POST", SETS, json_body=sets_answer(SET))
    cloud.on("POST", SESSIONS, json_body=sessions_answer(*both(OTHER_SET, "9999")))
    result = run_tool(server.set_fix_session_set_account_id, SET, 7002)
    assert "nothing to read the result from" in result["error"]
    assert all(c[0] == "POST" for c in cloud.calls)


# --- the profiles of a set ------------------------------------------------------------------

ALL = V1 + "/all"
DETAILS = V1 + "/details"
CLONE = V1 + "/clone"
RESET = V1 + "/reset"
SCHEDULES = V1 + "/schedule/list"

DEFAULT_ID, NAMED_ID = 645, 646
OPERATION = "aaaaaaaa-0000-4000-8000-000000000003"


def profile(profile_id=NAMED_ID, name="Night", last=10900, saved=10900):
    return {"profileName": name, "created": "2026-04-20T11:47:10+00:00", "isDeleted": False,
            "lastRevision": last, "lastSavedRevision": saved, "profileId": profile_id}


def default_profile(last=10873, saved=10873):
    return profile(DEFAULT_ID, "Current state", last, saved)


def profiles_answer(*rows):
    return {"items": list(rows) if rows else [default_profile(), profile()]}


def parameter(kind, value, deleted=False):
    return {"parameterType": kind, "name": kind, "type": "Integer", "value": value,
            "markedAsDeleted": deleted}


def stored_row(symbol, *parameters, source=None, source_deleted=False):
    row = {"fixSymbol": symbol, "fixDecimalPlaces": 0, "parameters": list(parameters)}
    if source is not None or source_deleted:
        row["sourceParameter"] = {"value": source, "markedAsDeleted": source_deleted}
    return row


SOURCE = {"fixDecimalPlaces": 5, "sessionSources": [
    {"ecnSymbolName": "EURUSD", "sessionType": "QuoteSession",
     "matchingEngineSenderId": "1700000002", "baseStreamId": 1, "streamId": 1000}]}


def details_answer(row=None, **stored):
    configuration = {"symbolParameters": [], "symbolParameterOverrides": [],
                     "matchingEngines": [1700000002], "matchingEngineOverrides": [],
                     "defaultParameters": [], "defaultParameterOverrides": [], **stored}
    return {"profile": row or profile(), "configuration": configuration}


# --- get_fix_session_set_profile_details ----------------------------------------------------

def test_details_return_the_profiles_own_changes_and_only_count_the_base(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body=details_answer(
        symbolParameters=[stored_row("EURUSD", parameter("VirtualLiquidityPool", "1000"),
                                     source=SOURCE),
                          stored_row("XAUUSD", source=SOURCE)],
        symbolParameterOverrides=[
            stored_row("EURUSD", parameter("HedgingMultiplier", "50"),
                       parameter("BidMarkup", None, deleted=True)),
            stored_row("GBPUSD", source_deleted=True)],
        defaultParameterOverrides=[parameter("AskMarkup", "3")]))
    result = run_tool(server.get_fix_session_set_profile_details, NAMED_ID)
    assert cloud.calls == [("POST", DETAILS, {"profileId": NAMED_ID})]
    assert result["revision"] == 10900 and result["isDefault"] is False
    assert result["profile"]["profileName"] == "Night"
    assert result["changes"] == {
        "defaults": {"parameters": {"AskMarkup": "3"}},
        "symbols": [
            {"fixSymbol": "EURUSD", "parameters": {"HedgingMultiplier": "50"},
             "removed": ["BidMarkup"]},
            {"fixSymbol": "GBPUSD", "source": "removed", "parameters": {}}],
        "matchingEngines": []}
    assert result["baseCounts"] == {"symbols": 2, "defaults": 0, "matchingEngines": 1}
    assert "base" not in result and "truncated" not in result


def test_details_of_one_revision_and_of_one_symbol(cloud, run_tool):
    cloud.on("POST", DETAILS, json_body=details_answer(
        default_profile(),
        symbolParameters=[stored_row("EURUSD", source=SOURCE), stored_row("XAUUSD")],
        symbolParameterOverrides=[stored_row("eurusd.x", parameter("BidMarkup", "2")),
                                  stored_row("XAUUSD", parameter("BidMarkup", "9"))]))
    result = run_tool(server.get_fix_session_set_profile_details, DEFAULT_ID, revision=10801,
                      fix_symbol_search="EURUSD")
    assert cloud.calls == [("POST", DETAILS, {"profileId": DEFAULT_ID, "revision": 10801})]
    assert result["revision"] == 10801 and result["isDefault"] is True
    assert [r["fixSymbol"] for r in result["changes"]["symbols"]] == ["eurusd.x"]
    assert result["base"] == [{"fixSymbol": "EURUSD", "source": SOURCE, "parameters": {}}]


def test_details_say_when_more_rows_match_than_take(cloud, run_tool):
    rows = [stored_row(f"S{i}", parameter("BidMarkup", "1")) for i in range(3)]
    cloud.on("POST", DETAILS, json_body=details_answer(symbolParameterOverrides=rows))
    result = run_tool(server.get_fix_session_set_profile_details, NAMED_ID, take=2)
    assert len(result["changes"]["symbols"]) == 2 and "raise take" in result["truncated"]


def test_details_verbose_is_the_clouds_answer(cloud, run_tool):
    answer = details_answer(symbolParameters=[stored_row("EURUSD", source=SOURCE)])
    cloud.on("POST", DETAILS, json_body=answer)
    assert run_tool(server.get_fix_session_set_profile_details, NAMED_ID, verbose=True) == answer


def test_details_of_an_id_no_profile_has_explain_the_clouds_bare_500(cloud, run_tool):
    # Without a revision the Cloud answers {status, traceId}, not a 404.
    cloud.on("POST", DETAILS, status=500, json_body={"status": 500, "traceId": "t"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        run_tool(server.get_fix_session_set_profile_details, 999)
    assert "no profile has the id 999" in str(raised.value)
    with pytest.raises(httpx.HTTPStatusError) as raised:       # with a revision: as it came
        run_tool(server.get_fix_session_set_profile_details, 999, revision=5)
    assert "hint: a bare 500" not in str(raised.value)


def test_details_refuse_a_revision_that_is_no_number(cloud, run_tool):
    for bad in (0, -3, True, "10900"):
        assert "Nothing was sent" in run_tool(server.get_fix_session_set_profile_details,
                                              NAMED_ID, revision=bad)["error"]
    assert cloud.calls == []


# --- clone_fix_session_set_profile ----------------------------------------------------------

def test_clone_copies_the_saved_revision_under_the_given_name(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile(last=10880, saved=10873)))
    cloud.on("POST", CLONE, json_body=details_answer(profile(700, "Weekend", 10901, 10901)))
    result = run_tool(server.clone_fix_session_set_profile, SET, DEFAULT_ID, "  Weekend ")
    assert cloud.calls == [
        ("POST", ALL, {"fixSessionSetId": SET}),
        ("POST", CLONE, {"profileId": DEFAULT_ID, "revision": 10873, "profileName": "Weekend"})]
    assert result["cloned"] is True and result["profile"]["profileId"] == 700
    assert result["source"]["revision"] == 10873
    assert "10880" in result["source"]["stagedLeftOut"]
    assert "configuration" not in result


def test_clone_of_a_given_revision_takes_it_as_it_is(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", CLONE, json_body=details_answer(profile(700, "Old", 10902, 10902)))
    result = run_tool(server.clone_fix_session_set_profile, SET, NAMED_ID, "Old", revision=10900)
    assert cloud.calls[-1][2] == {"profileId": NAMED_ID, "revision": 10900, "profileName": "Old"}
    assert "stagedLeftOut" not in result["source"]


def test_clone_refuses_a_name_the_cloud_would_take_for_the_default_or_twice(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    for name, why in (("Current state", "default profile"), ("current STATE", "default profile"),
                      ("__DEFAULT_PROFILE", "default profile"), ("night", "already named"),
                      ("", "empty"), ("   ", "empty"), ("x" * 256, "longer than 255"),
                      (None, "empty")):
        result = run_tool(server.clone_fix_session_set_profile, SET, DEFAULT_ID, name)
        assert why in result["error"] and "Nothing was sent" in result["error"], name
    assert {c[1] for c in cloud.calls} == {ALL}                     # no clone was sent


def test_clone_of_a_profile_of_another_set_is_refused(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    result = run_tool(server.clone_fix_session_set_profile, SET, 999, "Weekend")
    assert "is not a profile of session set 430" in result["error"]
    assert "646 (Night)" in result["error"] and len(cloud.calls) == 1


def test_clone_without_a_saved_revision_asks_for_one(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(profile(saved=None)))
    result = run_tool(server.clone_fix_session_set_profile, SET, NAMED_ID, "Weekend")
    assert "no saved revision" in result["error"] and len(cloud.calls) == 1


def test_a_clone_the_cloud_refuses_is_an_error_with_its_answer(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", CLONE, status=404, json_body={"title": "Profile with id=646 not found"})
    result = run_tool(server.clone_fix_session_set_profile, SET, NAMED_ID, "Old", revision=5)
    assert result["httpStatus"] == 404 and "no profile was created" in result["error"]


# --- rename_fix_session_set_profile ---------------------------------------------------------

def test_rename_sends_the_profile_and_the_name(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", V1, json_body=profile(name="Weekend"))
    result = run_tool(server.rename_fix_session_set_profile, SET, NAMED_ID, " Weekend ")
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", V1, {"profileId": NAMED_ID, "name": "Weekend"})]
    assert result["renamed"] is True and result["before"] == "Night"
    assert result["profile"]["profileName"] == "Weekend" and "warning" not in result


def test_rename_of_the_default_profile_is_refused_here(cloud, run_tool):
    # The Cloud would rename it: the stored name is how it finds the default.
    cloud.on("POST", ALL, json_body=profiles_answer())
    result = run_tool(server.rename_fix_session_set_profile, SET, DEFAULT_ID, "Mine")
    assert "default profile" in result["error"] and len(cloud.calls) == 1


def test_rename_refuses_the_names_it_must_and_a_change_of_case_only(cloud, run_tool):
    other = profile(647, "Weekend")
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile(), profile(), other))
    for name, why in (("Current state", "default profile"), ("WEEKEND", "already named"),
                      ("", "empty"), ("NIGHT", "letter case only")):
        result = run_tool(server.rename_fix_session_set_profile, SET, NAMED_ID, name)
        assert why in result["error"], name
    same = run_tool(server.rename_fix_session_set_profile, SET, NAMED_ID, "Night")
    assert same["renamed"] is False and "Nothing was sent" in same["note"]
    assert {c[1] for c in cloud.calls} == {ALL}


def test_rename_says_when_the_cloud_stored_another_name(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", V1, json_body=profile(name="Weekend"))
    result = run_tool(server.rename_fix_session_set_profile, SET, NAMED_ID, "Week<b>end")
    assert "'Weekend', not 'Week<b>end'" in result["warning"]


def test_a_rename_the_cloud_refuses_is_an_error_with_its_answer(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", V1, status=403, json_body={"title": "No access"})
    result = run_tool(server.rename_fix_session_set_profile, SET, NAMED_ID, "Weekend")
    assert result["httpStatus"] == 403 and "refused the rename" in result["error"]


# --- delete_fix_session_set_profile ---------------------------------------------------------

def scheduled(profile_id=NAMED_ID, status="Pending", cron="0 3 * * 6"):
    return {"items": [{"operationId": OPERATION, "profiles": [
        {"operationId": OPERATION, "profileId": profile_id, "componentId": SET,
         "runName": "weekend", "status": status, "trigger": {"cron": cron, "timezone": "UTC"}},
        {"operationId": OPERATION, "profileId": 999, "componentId": 431,
         "runName": "other", "status": status, "trigger": {"cron": cron, "timezone": "UTC"}}]}],
        "metaData": {"total": 1, "hasMore": False}}


SCHEDULES_BODY = {"profiles": [NAMED_ID], "skip": 0, "take": 1000}


def test_delete_without_confirm_only_reads_and_names_what_would_go(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile(),
                                                    profile(last=10905, saved=10900)))
    cloud.on("POST", SCHEDULES, json_body=scheduled())
    result = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", SCHEDULES, SCHEDULES_BODY)]
    assert result["dryRun"] is True and result["staged"] is True
    assert result["schedules"] == [{"operationId": OPERATION, "runName": "weekend",
                                    "status": "Pending", "cron": "0 3 * * 6"}]
    assert "confirm=True" in result["toDelete"]


def test_delete_with_confirm_sends_the_profile_and_reads_the_list_again(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile()))
    cloud.on("POST", SCHEDULES, json_body={"items": [], "metaData": {"total": 0}})
    cloud.on("DELETE", V1, status=202)
    result = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", SCHEDULES, SCHEDULES_BODY),
                           ("DELETE", V1, {"profileId": NAMED_ID}),
                           ("POST", ALL, {"fixSessionSetId": SET})]
    assert result["deleted"] is True and result["profile"]["profileName"] == "Night"
    assert result["profilesLeft"] == [{"profileId": DEFAULT_ID, "profileName": "Current state"}]
    assert "warning" not in result


def test_delete_of_the_default_profile_is_refused_here(cloud, run_tool):
    # The Cloud would mark it deleted, staged edits and all.
    cloud.on("POST", ALL, json_body=profiles_answer())
    result = run_tool(server.delete_fix_session_set_profile, SET, DEFAULT_ID, confirm=True)
    assert "default profile" in result["error"] and len(cloud.calls) == 1


def test_delete_of_a_profile_of_another_set_is_refused(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    result = run_tool(server.delete_fix_session_set_profile, SET, 999, confirm=True)
    assert "is not a profile of session set 430" in result["error"] and len(cloud.calls) == 1


def test_delete_dry_run_says_when_the_schedules_could_not_be_read(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULES, status=500, json_body={"status": 500})
    result = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID)
    assert result["schedules"] == [] and "HTTP 500" in result["schedulesNotRead"]


def test_a_delete_the_cloud_refuses_and_one_that_left_the_profile_listed(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULES, json_body={"items": []})
    cloud.on("DELETE", V1, status=403, json_body={"title": "No access"})
    cloud.on("DELETE", V1, status=202)
    refused = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert refused["httpStatus"] == 403 and refused["stillListed"] is True
    assert refused["error"] == "the Cloud answered an error to the delete"
    listed = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert listed["deleted"] is True and "still listed" in listed["warning"]


def test_an_error_answer_to_a_delete_that_did_delete_says_so(cloud, run_tool):
    # An error can come after the profile is deleted, while its schedules are removed.
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile()))
    cloud.on("POST", SCHEDULES, status=500, json_body={"status": 500})
    cloud.on("DELETE", V1, status=500, json_body={"status": 500, "traceId": "t"})
    result = run_tool(server.delete_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert result["stillListed"] is False and "it was deleted" in result["error"]


# --- reset_fix_session_set_profile ----------------------------------------------------------

def test_reset_without_confirm_counts_what_the_profile_holds(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile(),
                                                    profile(last=10905, saved=10900)))
    cloud.on("POST", DETAILS, json_body=details_answer(
        symbolParameterOverrides=[stored_row("EURUSD", parameter("BidMarkup", "2")),
                                  stored_row("XAUUSD", parameter("BidMarkup", "9"))],
        defaultParameterOverrides=[parameter("AskMarkup", "3")]))
    result = run_tool(server.reset_fix_session_set_profile, SET, NAMED_ID)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", DETAILS, {"profileId": NAMED_ID, "revision": 10905})]
    assert result["dryRun"] is True and result["staged"] is True
    assert result["holds"] == {"defaults": 1, "symbols": 2, "matchingEngines": 0}


def test_reset_with_confirm_names_the_newest_revision_and_how_to_get_it_back(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(default_profile(),
                                                    profile(last=10905, saved=10900)))
    cloud.on("POST", RESET, json_body=details_answer(profile(last=10906, saved=10906)))
    result = run_tool(server.reset_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert cloud.calls == [("POST", ALL, {"fixSessionSetId": SET}),
                           ("POST", RESET, {"profileId": NAMED_ID, "revision": 10905})]
    assert result["reset"] is True
    assert result["before"] == {"lastRevision": 10905, "lastSavedRevision": 10900}
    assert result["profile"]["lastSavedRevision"] == 10906
    assert "revision=10905" in result["recover"]


def test_reset_of_a_profile_of_another_set_and_one_the_cloud_refuses(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", RESET, status=403, json_body={"title": "No access"})
    other = run_tool(server.reset_fix_session_set_profile, SET, 999, confirm=True)
    assert "is not a profile of session set 430" in other["error"]
    refused = run_tool(server.reset_fix_session_set_profile, SET, NAMED_ID, confirm=True)
    assert refused["httpStatus"] == 403 and "as it was" in refused["error"]
