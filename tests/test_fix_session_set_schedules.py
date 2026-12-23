"""The schedules of FIX session set profiles: making one (once or on a cron, for one profile
or several), the list, switching one on and off, and deleting one.

Every request body is the contract of its endpoint - the cloud fixture also checks each one
against the spec snapshot - and every guard has a test that fails without it.
"""

from datetime import datetime, timedelta

import pytest

import server

V1 = "/api/v1/config/fix-session-set/profile"
ALL = V1 + "/all"
SCHEDULE = V1 + "/schedule"
MULTIPLE = V1 + "/schedule-multiple"
LIST = V1 + "/schedule/list"
ENABLE = V1 + "/schedule/enable"
DISABLE = V1 + "/schedule/disable"

SET, OTHER_SET = 430, 431
DEFAULT_ID, NAMED_ID, OTHER_ID = 645, 646, 700
PARENT = "aaaaaaaa-0000-4000-8000-000000000003"
CHILD_A = "11111111-2222-4333-8444-555555555555"
CHILD_B = "66666666-7777-4888-9999-000000000000"
NOW = datetime(2026, 11, 24, 10, 0)
WHOLE_LIST = {"skip": 0, "take": 1000}


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    """It is NOW in every zone, as on a computer that has time zone data."""
    monkeypatch.setattr(server, "_zone_now", lambda zone: (NOW, NOW))


def profile(profile_id=NAMED_ID, name="Night", last=10900, saved=10900):
    return {"profileName": name, "created": "2026-04-20T11:47:10+00:00", "isDeleted": False,
            "lastRevision": last, "lastSavedRevision": saved, "profileId": profile_id}


def profiles_answer(*rows):
    return {"items": list(rows) if rows
            else [profile(DEFAULT_ID, "Current state", 10873, 10873), profile()]}


def entry(operation_id=PARENT, profile_id=NAMED_ID, set_id=SET, status="Pending",
          cron="30 23 * * 5", zone="UTC", **more):
    return {"operationId": operation_id, "profileId": profile_id, "componentId": set_id,
            "fixServerId": 1700000001, "runName": "weekend", "status": status,
            "trigger": {"cron": cron, "timezone": zone},
            "scheduleInterval": "At 11:30 PM, only on Friday", "scheduleIntervalTimeZone": zone,
            "nextExecution": None, "previousExecution": None, "lastExecutedOperationId": None,
            "created": "2026-11-24T09:00:00+00:00", "createdBy": "alice@example.test", **more}


def listed(*groups):
    """schedule/list with the given groups; a bare entry is a schedule of one profile."""
    items = [g if "profiles" in g else {"operationId": g["operationId"], "profiles": [g]}
             for g in groups]
    return {"items": items, "metaData": {"total": len(items), "hasMore": False},
            "refs": {"profiles": [profile(), profile(OTHER_ID, "Weekend")],
                     "components": [{"takerId": str(SET), "name": "DEMO1_q / DEMO1_t",
                                     "type": "Fix", "deleted": False},
                                    {"takerId": str(OTHER_SET), "name": "DEMO2_q / DEMO2_t",
                                     "type": "Fix", "deleted": False},
                                    {"takerId": "999", "name": "Unlisted_q / Unlisted_t",
                                     "type": "Fix", "deleted": False}],
                     "fixServers": []}}


def accepted(operation_id=PARENT):
    return {"operationId": operation_id, "status": "Pending",
            "created": "2026-11-24T09:00:00+00:00"}


# --- the trigger ----------------------------------------------------------------------------

def test_a_cron_of_five_fields_is_a_recurring_trigger():
    assert server._schedule_trigger(" 30  23 * *  5 ", None, "Europe/London") == (
        {"cron": "30 23 * * 5", "timezone": "Europe/London"}, "")


def test_run_at_becomes_the_exact_date_form_the_cloud_reads():
    # "minute hour day month ? year", as the portal sends it for one run.
    trigger, error = server._schedule_trigger(None, "2026-12-01T03:05", "UTC")
    assert (trigger, error) == ({"cron": "5 3 1 12 ? 2026", "timezone": "UTC"}, "")
    assert server._exact_date(trigger["cron"]) == datetime(2026, 12, 1, 3, 5)
    assert server._schedule_trigger(None, "2026-12-01 03:05:00", "UTC")[0] == trigger


def test_what_the_trigger_refuses():
    refuse = server._schedule_trigger
    assert "one of the two" in refuse(None, None, "UTC")[1]
    assert "one of the two" in refuse("30 23 * * 5", "2026-12-01T03:05", "UTC")[1]
    for cron in ("0 30 23 * * 5", "30 23 * *", "30 23 * * 5 2026", "30 23 * * $"):
        assert "five fields" in refuse(cron, None, "UTC")[1], cron
    for zone in ("", "London", "Europe/Lon don", "+04:00", None, "Mars/Olympus"):
        assert "zones the Cloud supports" in refuse("30 23 * * 5", None, zone)[1], zone
    assert refuse("30 23 * * 5", None, " europe/london ")[0]["timezone"] == "Europe/London"
    for run_at in ("2026-12-01", "01.12.2026 03:05", "2026-13-01T03:05", "2026-12-01T03:05:30",
                   "1999-12-01T03:05"):
        assert "to the minute" in refuse(None, run_at, "UTC")[1], run_at


def test_a_run_at_that_is_not_ahead_is_refused(monkeypatch):
    refuse = server._schedule_trigger
    assert "not in the future" in refuse(None, "2026-11-24T10:00", "UTC")[1]
    assert "not in the future" in refuse(None, "2026-11-23T23:00", "Asia/Dubai")[1]
    assert refuse(None, "2026-11-24T10:02", "UTC")[1] == ""
    assert refuse(None, "2026-11-24T10:02", "Asia/Dubai")[1] == ""


def test_one_run_in_a_clock_change_is_never_sent():
    # A time the zone's clocks skip or repeat has no single UTC time.
    refuse = server._schedule_trigger
    for run_at, zone in (("2027-03-28T01:30", "Europe/London"),
                         ("2027-03-28T02:00", "Europe/Paris"),
                         ("2027-03-28T02:59", "Europe/Frankfurt"),   # the Cloud's name for Berlin
                         ("2027-03-14T02:30", "America/New_York")):
        trigger, error = refuse(None, run_at, zone)
        assert trigger == {} and "set forward over, so it never comes" in error, (run_at, zone)
    for run_at, zone in (("2027-10-31T01:30", "Europe/London"),
                         ("2027-10-31T02:00", "Europe/Frankfurt"),
                         ("2027-11-07T01:59", "America/New_York")):
        trigger, error = refuse(None, run_at, zone)
        assert trigger == {} and "set back over, so it comes twice" in error, (run_at, zone)
    # The minute before the change and the first minute after it are ordinary times.
    for run_at, zone in (("2027-03-28T00:59", "Europe/London"), ("2027-03-28T02:00", "Europe/London"),
                         ("2027-10-31T00:59", "Europe/London"), ("2027-10-31T02:00", "Europe/London"),
                         ("2027-03-28T03:00", "Europe/Frankfurt"),
                         ("2027-03-28T02:30", "Asia/Dubai"), ("2027-03-28T02:30", "UTC"),
                         ("2027-03-28T02:30", "Etc/UTC")):
        trigger, error = refuse(None, run_at, zone)
        assert error == "" and trigger["timezone"] == zone, (run_at, zone)


def test_a_clock_change_is_told_apart(monkeypatch):
    assert server._clock_change(datetime(2027, 3, 28, 1, 30), "Europe/London") == "skipped"
    assert server._clock_change(datetime(2027, 10, 31, 1, 30), "Europe/London") == "repeated"
    assert server._clock_change(datetime(2027, 6, 1, 1, 30), "Europe/London") == ""
    assert server._clock_change(datetime(2027, 3, 28, 1, 30), "UTC") == ""
    monkeypatch.setattr(server, "_zone_info", lambda zone: None)
    assert server._clock_change(datetime(2027, 6, 1, 1, 30), "Europe/London") is None
    assert server._clock_change(datetime(2027, 6, 1, 1, 30), "UTC") == ""


def test_every_zone_of_the_clouds_list_has_time_zone_data():
    # tzdata is a dependency for this: a zone without data could not be checked.
    missing = [name for name in server._SCHEDULE_ZONE_NAMES if server._zone_info(name) is None]
    assert missing == []


def test_one_run_without_time_zone_data_goes_in_utc_only(monkeypatch):
    # Without the data a clock change cannot be ruled out, so only UTC is sent.
    monkeypatch.setattr(server, "_zone_info", lambda zone: None)
    refuse = server._schedule_trigger
    for run_at in ("2026-11-24T20:00", "2026-11-26T00:02", "2027-06-01T12:00"):
        trigger, error = refuse(None, run_at, "Asia/Dubai")
        assert trigger == {} and "no time zone data" in error and "in UTC" in error, run_at
    assert refuse(None, "2026-11-24T10:02", "UTC")[1] == ""
    assert refuse("30 23 * * 5", None, "Asia/Dubai")[1] == ""    # a cron is not converted here


def test_the_real_clock_gives_one_time_for_utc(monkeypatch):
    monkeypatch.undo()
    earliest, latest = server._zone_now("UTC")
    assert earliest == latest
    low, high = server._zone_now("Nowhere/Never")
    assert high - low == timedelta(hours=26)


def test_only_a_cron_with_a_year_is_an_exact_date():
    assert server._exact_date("30 23 * * 5") is None
    assert server._exact_date("45 17 14 16 2 ? 2027") == datetime(2027, 2, 16, 14, 17)
    assert server._exact_date("17 14 16 2 ? 2027") == datetime(2027, 2, 16, 14, 17)
    assert server._exact_date("17 14 16 2 ? 1999") is None
    assert server._exact_date("0 30 23 * * 5") is None
    assert server._exact_date(None) is None


# --- schedule_fix_session_set_profile -------------------------------------------------------

def test_one_profile_is_scheduled_on_a_cron_and_read_back(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed(entry(zone="Europe/London")))
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID,
                      cron="30 23 * * 5", timezone="Europe/London", run_name="weekend")
    assert cloud.calls == [
        ("POST", ALL, {"fixSessionSetId": SET}),
        ("POST", SCHEDULE, {"profileId": NAMED_ID, "runName": "weekend",
                            "trigger": {"cron": "30 23 * * 5", "timezone": "Europe/London"}}),
        ("POST", LIST, WHOLE_LIST)]
    assert result["scheduled"] is True and result["operationId"] == PARENT
    assert result["schedule"]["profiles"][0]["profileName"] == "Night"
    assert "notes" not in result


def test_a_listed_schedule_is_changed_under_its_own_id(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID,
                      run_at="2026-12-01T03:05", run_name="weekend", operation_id=PARENT)
    assert ("POST", SCHEDULE, {"profileId": NAMED_ID, "runName": "weekend",
                               "operationId": PARENT,
                               "trigger": {"cron": "5 3 1 12 ? 2026", "timezone": "UTC"}}
            ) in cloud.calls
    assert result["changed"] is True and result["operationId"] == PARENT
    assert "notes" not in result


def test_an_id_the_list_lacks_is_changed_only_when_said_so(cloud, run_tool):
    run = server.schedule_fix_session_set_profile
    cloud.on("POST", LIST, json_body=listed())
    refused = run_tool(run, SET, NAMED_ID, cron="30 23 * * 5", operation_id=PARENT)
    assert "is not in the schedule list" in refused["error"]
    assert "not_listed=True" in refused["error"] and "nothing was sent" in refused["error"]
    assert [c[1] for c in cloud.calls] == [LIST]
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    sent = run_tool(run, SET, NAMED_ID, cron="30 23 * * 5", operation_id=PARENT, not_listed=True)
    assert sent["changed"] is True
    assert any("was not in the list before the change" in note for note in sent["notes"])
    assert [c for c in cloud.calls if c[1] == SCHEDULE][0][2]["operationId"] == PARENT


def test_a_schedule_the_list_cannot_show_is_changed_only_when_said_so(cloud, run_tool):
    # The list cannot be read, so the id comes from outside.
    run = server.schedule_fix_session_set_profile
    cloud.on("POST", LIST, status=500, json_body={"status": 500, "traceId": "00-a-b-00"})
    refused = run_tool(run, SET, NAMED_ID, run_at="2026-12-01T03:05", operation_id=PARENT)
    assert "the schedule list could not be read" in refused["error"]
    assert [c[1] for c in cloud.calls] == [LIST]
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed(entry(cron="5 3 1 12 ? 2026")))
    sent = run_tool(run, SET, NAMED_ID, run_at="2026-12-01T03:05", operation_id=PARENT,
                    not_listed=True)
    assert sent["changed"] is True and sent["schedule"]["operationId"] == PARENT
    assert any("the list answered" in note for note in sent["notes"])


def test_what_a_change_of_a_schedule_refuses_before_any_write(cloud, run_tool):
    run = server.schedule_fix_session_set_profile
    assert "is not a schedule id" in run_tool(run, SET, NAMED_ID, cron="30 23 * * 5",
                                              operation_id="42")["error"]
    assert "one profile" in run_tool(
        run, SET, NAMED_ID, cron="30 23 * * 5", operation_id=PARENT,
        more_profiles=[{"fix_session_set_id": OTHER_SET, "profile_id": OTHER_ID}])["error"]
    assert cloud.requests == []
    cloud.on("POST", LIST, json_body=listed({"operationId": PARENT, "profiles": [
        entry(CHILD_A), entry(CHILD_B, OTHER_ID, OTHER_SET)]}))
    assert "holds several profiles" in run_tool(run, SET, NAMED_ID, cron="30 23 * * 5",
                                                operation_id=PARENT)["error"]
    assert [c[1] for c in cloud.calls] == [LIST]


def test_one_run_is_scheduled_at_a_date(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed(entry(cron="5 3 1 12 ? 2026")))
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID,
                      run_at="2026-12-01T03:05")
    assert cloud.calls[1][2] == {"profileId": NAMED_ID, "runName": "MCP schedule",
                                 "trigger": {"cron": "5 3 1 12 ? 2026", "timezone": "UTC"}}
    assert result["schedule"]["profiles"][0]["runAt"] == "2026-12-01T03:05"


def test_several_profiles_form_one_schedule(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", ALL, json_body=profiles_answer(profile(OTHER_ID, "Weekend")))
    cloud.on("POST", MULTIPLE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed({"operationId": PARENT, "profiles": [
        entry(CHILD_A), entry(CHILD_B, OTHER_ID, OTHER_SET)]}))
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *",
                      more_profiles=[{"fix_session_set_id": OTHER_SET, "profile_id": OTHER_ID}])
    trigger = {"cron": "0 3 * * *", "timezone": "UTC"}
    assert cloud.calls == [
        ("POST", ALL, {"fixSessionSetId": SET}),
        ("POST", ALL, {"fixSessionSetId": OTHER_SET}),
        ("POST", MULTIPLE, {"profiles": [
            {"profileId": NAMED_ID, "runName": "MCP schedule", "trigger": trigger},
            {"profileId": OTHER_ID, "runName": "MCP schedule", "trigger": trigger}]}),
        ("POST", LIST, WHOLE_LIST)]
    assert [e["fixSessionSetId"] for e in result["schedule"]["profiles"]] == [SET, OTHER_SET]


def test_the_default_profile_is_not_scheduled_by_either_route(cloud, run_tool):
    # schedule refuses it with a 400; schedule-multiple has no such check.
    cloud.on("POST", ALL, json_body=profiles_answer())
    alone = run_tool(server.schedule_fix_session_set_profile, SET, DEFAULT_ID, cron="0 3 * * *")
    assert "cannot be scheduled" in alone["error"]
    among = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *",
                     more_profiles=[{"fix_session_set_id": SET, "profile_id": DEFAULT_ID}])
    assert "cannot be scheduled" in among["error"]
    assert {c[1] for c in cloud.calls} == {ALL}


def test_what_the_schedule_tool_refuses_before_any_request(cloud, run_tool):
    run = server.schedule_fix_session_set_profile
    assert "one of the two" in run_tool(run, SET, NAMED_ID)["error"]
    assert "five fields" in run_tool(run, SET, NAMED_ID, cron="0 0 3 * * *")["error"]
    assert "not in the future" in run_tool(run, SET, NAMED_ID, run_at="2026-11-01T03:00")["error"]
    assert "run_name is empty" in run_tool(run, SET, NAMED_ID, cron="0 3 * * *",
                                           run_name="  ")["error"]
    assert "exactly" in run_tool(run, SET, NAMED_ID, cron="0 3 * * *",
                                 more_profiles=[{"profile_id": OTHER_ID}])["error"]
    assert "named twice" in run_tool(run, SET, NAMED_ID, cron="0 3 * * *", more_profiles=[
        {"fix_session_set_id": SET, "profile_id": NAMED_ID}])["error"]
    assert cloud.calls == []


def test_a_profile_of_another_set_is_not_scheduled(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    result = run_tool(server.schedule_fix_session_set_profile, SET, 999, cron="0 3 * * *")
    assert "is not a profile of session set 430" in result["error"] and len(cloud.calls) == 1


def test_staged_edits_are_named_because_a_firing_leaves_them_out(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer(profile(last=10905, saved=10900)))
    cloud.on("POST", SCHEDULE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed(entry()))
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *")
    assert "saved revision of that moment" in result["notes"][0]


def test_a_refused_schedule_reports_what_the_cloud_left_behind(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, status=500, json_body={"status": 500, "traceId": "t"})
    cloud.on("POST", LIST, json_body=listed(entry(), entry(CHILD_A, runName="another")))
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *",
                      run_name="weekend")
    assert result["httpStatus"] == 500 and "refused the schedule" in result["error"]
    assert [g["operationId"] for g in result["leftBehind"]] == [PARENT]
    assert cloud.calls[-1] == ("POST", LIST, {"profiles": [NAMED_ID], "skip": 0, "take": 1000})


def test_a_zone_outside_the_clouds_list_is_never_sent(cloud, run_tool):
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *",
                      timezone="Mars/Olympus")
    assert "zones the Cloud supports" in result["error"] and "Nothing was sent" in result["error"]
    assert "UTC" in result["zones"] and "Europe/London" in result["zones"]
    assert cloud.calls == []


def test_a_refused_schedule_says_when_the_list_cannot_be_read_afterwards(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, status=500, json_body={"status": 500, "traceId": "t"})
    cloud.on("POST", LIST, status=500, json_body={"status": 500, "traceId": "u"})
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *")
    assert "could not be read afterwards" in result["listNotRead"]
    assert "leftBehind" not in result


def test_a_schedule_not_listed_yet_is_said_so(cloud, run_tool):
    cloud.on("POST", ALL, json_body=profiles_answer())
    cloud.on("POST", SCHEDULE, json_body=accepted())
    cloud.on("POST", LIST, json_body=listed())
    result = run_tool(server.schedule_fix_session_set_profile, SET, NAMED_ID, cron="0 3 * * *")
    assert result["schedule"] is None and "not in get_fix_session_set_schedules" in result["notes"][0]


# --- get_fix_session_set_schedules ----------------------------------------------------------

def test_the_list_names_each_entry_and_returns_no_refs(cloud, run_tool):
    cloud.on("POST", LIST, json_body={**listed(
        entry(), entry(CHILD_A, OTHER_ID, OTHER_SET, status="Disabled", cron="5 3 1 12 ? 2026")),
        "metaData": {"total": 5, "hasMore": False}})
    result = run_tool(server.get_fix_session_set_schedules, fix_session_set_id=SET,
                      profile_id=NAMED_ID, skip=-3, take=5000)
    assert cloud.calls == [("POST", LIST, {"skip": 0, "take": 1000, "components": [SET],
                                           "profiles": [NAMED_ID]})]
    first, second = (g["profiles"][0] for g in result["items"])
    assert first == {
        "operationId": PARENT, "profileId": NAMED_ID, "profileName": "Night",
        "fixSessionSetId": SET, "sessions": "DEMO1_q / DEMO1_t", "runName": "weekend",
        "status": "Pending", "cron": "30 23 * * 5", "timezone": "UTC",
        "scheduleInterval": "At 11:30 PM, only on Friday",
        "created": "2026-11-24T09:00:00+00:00", "createdBy": "alice@example.test"}
    assert second["status"] == "Disabled" and second["runAt"] == "2026-12-01T03:05"
    assert second["profileName"] == "Weekend" and second["sessions"] == "DEMO2_q / DEMO2_t"
    assert result["metaData"] == {"total": 5, "hasMore": True}       # the Cloud said false
    # Only the listed entries are named; the refs are left out.
    assert "refs" not in result and "Unlisted" not in str(result)


def test_the_list_without_filters_sends_the_page_only(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed())
    result = run_tool(server.get_fix_session_set_schedules)
    assert cloud.calls == [("POST", LIST, {"skip": 0, "take": 100})]
    assert result == {"items": [], "metaData": {"total": 0, "hasMore": False}}


# --- set_fix_session_set_schedule_enabled ---------------------------------------------------

def test_a_schedule_is_switched_off_and_read_back(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("POST", LIST, json_body=listed(entry(status="Disabled")))
    cloud.on("POST", DISABLE, status=202)
    result = run_tool(server.set_fix_session_set_schedule_enabled, PARENT.upper(), False)
    assert cloud.calls == [("POST", LIST, WHOLE_LIST),
                           ("POST", DISABLE, {"operationId": PARENT.upper()}),
                           ("POST", LIST, WHOLE_LIST)]
    assert result["changed"] is True and result["enabled"] is False
    assert result["before"]["profiles"][0]["status"] == "Pending"
    assert result["schedule"]["profiles"][0]["status"] == "Disabled"
    assert "warning" not in result


def test_a_schedule_is_switched_on(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry(status="Disabled")))
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("POST", ENABLE, status=202)
    result = run_tool(server.set_fix_session_set_schedule_enabled, PARENT, True)
    assert ("POST", ENABLE, {"operationId": PARENT}) in cloud.calls
    assert result["changed"] is True and result["schedule"]["profiles"][0]["status"] == "Pending"


def test_a_schedule_already_so_sends_nothing(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry(status="Disabled")))
    result = run_tool(server.set_fix_session_set_schedule_enabled, PARENT, False)
    assert result["changed"] is False and "Nothing was sent" in result["note"]
    assert cloud.calls == [("POST", LIST, WHOLE_LIST)]


def test_an_id_the_schedule_list_lacks_is_never_sent(cloud, run_tool):
    # The id can be a finished apply's: only a schedule may be changed here.
    cloud.on("POST", LIST, json_body=listed(entry()))
    for tool, args in ((server.set_fix_session_set_schedule_enabled, (CHILD_B, True)),
                       (server.set_fix_session_set_schedule_enabled, (CHILD_B, False)),
                       (server.delete_fix_session_set_schedule, (CHILD_B,))):
        result = run_tool(tool, *args)
        assert "not among the schedules this PAT sees" in result["error"]
        assert "Nothing was sent" in result["error"]
    assert {c[1] for c in cloud.calls} == {LIST}


def test_what_is_no_schedule_id_is_refused_before_any_request(cloud, run_tool):
    for bad in ("", "12", "not-a-guid", None, 42):
        assert "not a schedule id" in run_tool(server.set_fix_session_set_schedule_enabled,
                                               bad, True)["error"]
        assert "not a schedule id" in run_tool(server.delete_fix_session_set_schedule,
                                               bad)["error"]
    assert "true or false" in run_tool(server.set_fix_session_set_schedule_enabled,
                                       PARENT, "yes")["error"]
    assert cloud.calls == []


def test_one_run_whose_date_has_passed_is_not_switched_on(cloud, run_tool):
    # Switched on, the Cloud would set a timer for a past time.
    cloud.on("POST", LIST, json_body=listed(entry(status="Disabled", cron="5 3 1 11 ? 2026")))
    result = run_tool(server.set_fix_session_set_schedule_enabled, PARENT, True)
    assert "2026-11-01T03:05" in result["error"] and "Delete it" in result["error"]
    assert cloud.calls == [("POST", LIST, WHOLE_LIST)]


def test_the_id_of_one_entry_switches_that_entry_alone(cloud, run_tool):
    both = {"operationId": PARENT, "profiles": [entry(CHILD_A),
                                                entry(CHILD_B, OTHER_ID, OTHER_SET)]}
    after = {"operationId": PARENT, "profiles": [
        entry(CHILD_A), entry(CHILD_B, OTHER_ID, OTHER_SET, status="Disabled")]}
    cloud.on("POST", LIST, json_body=listed(both))
    cloud.on("POST", LIST, json_body=listed(after))
    cloud.on("POST", DISABLE, status=202)
    result = run_tool(server.set_fix_session_set_schedule_enabled, CHILD_B, False)
    assert ("POST", DISABLE, {"operationId": CHILD_B}) in cloud.calls
    assert result["changed"] is True and "warning" not in result      # the other entry stays on


def test_a_switch_the_cloud_refuses_and_one_that_did_not_take(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("POST", DISABLE, status=404, json_body={"title": "Operation not found"})
    cloud.on("POST", DISABLE, status=202)
    refused = run_tool(server.set_fix_session_set_schedule_enabled, PARENT, False)
    assert refused["httpStatus"] == 404 and "refused the switch" in refused["error"]
    stuck = run_tool(server.set_fix_session_set_schedule_enabled, PARENT, False)
    assert stuck["changed"] is True and "does not read Disabled" in stuck["warning"]


# --- delete_fix_session_set_schedule --------------------------------------------------------

def test_a_schedule_is_deleted_and_returned_as_it_was(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("POST", LIST, json_body=listed())
    cloud.on("DELETE", SCHEDULE, status=202)
    result = run_tool(server.delete_fix_session_set_schedule, PARENT)
    assert cloud.calls == [("POST", LIST, WHOLE_LIST),
                           ("DELETE", SCHEDULE, {"operationId": PARENT}),
                           ("POST", LIST, WHOLE_LIST)]
    assert result["deleted"] is True and "warning" not in result and "note" not in result
    assert result["schedule"]["profiles"][0]["cron"] == "30 23 * * 5"


def test_deleting_one_entry_leaves_the_rest_of_its_schedule(cloud, run_tool):
    both = {"operationId": PARENT, "profiles": [entry(CHILD_A),
                                                entry(CHILD_B, OTHER_ID, OTHER_SET)]}
    cloud.on("POST", LIST, json_body=listed(both))
    cloud.on("POST", LIST, json_body=listed({"operationId": PARENT, "profiles": [entry(CHILD_A)]}))
    cloud.on("DELETE", SCHEDULE, status=202)
    result = run_tool(server.delete_fix_session_set_schedule, CHILD_B)
    assert ("DELETE", SCHEDULE, {"operationId": CHILD_B}) in cloud.calls
    assert result["deleted"] is True and "rest of its schedule stays" in result["note"]


def test_a_delete_the_cloud_refuses_and_one_that_left_it_listed(cloud, run_tool):
    cloud.on("POST", LIST, json_body=listed(entry()))
    cloud.on("DELETE", SCHEDULE, status=404, json_body={"title": "Operation not found"})
    cloud.on("DELETE", SCHEDULE, status=202)
    refused = run_tool(server.delete_fix_session_set_schedule, PARENT)
    assert refused["httpStatus"] == 404 and refused["schedule"]["operationId"] == PARENT
    listed_still = run_tool(server.delete_fix_session_set_schedule, PARENT)
    assert listed_still["deleted"] is True and "still listed" in listed_still["warning"]
