"""The Cloud's address: what the server makes of YB_CLOUD_BASE_URL as a person entered it.

Every value ends in one outcome - silent (the same site, nothing said), corrected (each
change named) or refused (the reason named, nothing sent) - and every row of the contract
below is a test. The server always talks https: the address used is https://host[:port].
"""

import asyncio
from collections import Counter

import httpx
import pytest

import server

H = "https://cloud.example.test"
BRIDGES = "/api/v1/config/bridge/all"
PAGE = "<!DOCTYPE html><html><body>Not Found</body></html>"

# (row, entered, address used)
SILENT = [
    (1, "https://cloud.example.test", H),
    (2, "  https://cloud.example.test/  ", H),
    (3, "HTTPS://Cloud.Example.TEST", H),
    (4, "https://cloud.example.test:443", H),
    (5, "https://10.0.0.1:8443", "https://10.0.0.1:8443"),
]

# (row, entered, address used, what the changes name)
CORRECTED = [
    (6, "cloud.example.test", H, ["https:// added"]),
    (7, "cloud.example.test/dashboard", H, ["https:// added", "the path dropped"]),
    (8, "//cloud.example.test", H, ["https: added"]),
    (9, "http://cloud.example.test", H, ["http:// changed to https://"]),
    (10, "http://cloud.example.test:80", H, ["http:// changed to https://", "port 80"]),
    (11, "http://cloud.example.test:8080", H + ":8080", ["http:// changed to https://"]),
    (12, "https:/cloud.example.test", H, ["'https:/' repaired to https://"]),
    (13, "https//cloud.example.test", H, ["'https//' repaired to https://"]),
    (14, "https:///cloud.example.test", H, ["'https:///' repaired to https://"]),
    (15, "htps://cloud.example.test", H, ["'htps://' repaired to https://"]),
    (16, "ttps://cloud.example.test", H, ["'ttps://' repaired to https://"]),
    # Cut off further by a selection that began late, down to the bare "://".
    (16, "tps://cloud.example.test", H, ["'tps://' repaired to https://"]),
    (16, "ps://cloud.example.test", H, ["'ps://' repaired to https://"]),
    (16, "s://cloud.example.test", H, ["'s://' repaired to https://"]),
    (16, "://cloud.example.test", H, ["'://' repaired to https://"]),
    (16, "ttp://cloud.example.test", H, ["'ttp://' repaired to https://"]),
    (16, "p://cloud.example.test", H, ["'p://' repaired to https://"]),
    (16, "ps://qa3.cloud. example.test/account/pat/list", "https://qa3.cloud.example.test",
     ["spaces and line breaks inside it removed", "'ps://' repaired to https://",
      "the path dropped"]),
    (17, "hxxps://cloud.example.test", H, ["'hxxps://' repaired to https://"]),
    (18, "https:\\\\cloud.example.test\\dashboard", H,
     ["backslashes turned into slashes", "the path dropped"]),
    (19, "https://https://cloud.example.test", H, ["the repeated scheme removed"]),
    (20, '"https://cloud.example.test"', H, ['the " " around it removed']),
    (20, "'https://cloud.example.test'", H, ["the ' ' around it removed"]),
    (20, "`https://cloud.example.test`", H, ["the ` ` around it removed"]),
    (20, "«https://cloud.example.test»", H, ["the « » around it removed"]),
    (20, "“https://cloud.example.test”", H, ["the “ ” around it removed"]),
    (20, "<https://cloud.example.test>", H, ["the < > around it removed"]),
    (21, "[portal](https://cloud.example.test/dashboard)", H,
     ["the link's target taken", "the path dropped"]),
    (22, "https://cloud. example.test", H, ["spaces and line breaks inside it removed"]),
    (22, "https://cloud.\texample.test", H, ["spaces and line breaks inside it removed"]),
    (22, "https://cloud.\r\nexample.test", H, ["spaces and line breaks inside it removed"]),
    (22, "https://cloud. example.test", H, ["spaces and line breaks inside it removed"]),
    (23, "https://cloud.example.test.", H, ["the dot at its end removed"]),
    (24, "https://alice:secret@cloud.example.test", H, ["the user name and password dropped"]),
    (25, "https://cloud.example.test/a,b?token=abc;x=1#z", H,
     ["the path, query and fragment dropped"]),
    (26, "cloud.example.test:8443", H + ":8443", ["https:// added"]),
    # Invisible characters a copy from a chat, a mail or a document brings along.
    (27, "​https://cloud.example.test/dashboard", H,
     ["invisible characters copied with it dropped", "the path dropped"]),
    (27, "﻿https://cloud.example.test", H, ["invisible characters"]),
    (27, "‎ https://cloud.example.test", H, ["invisible characters"]),
    (27, "https://cloud‍.example.test⁠", H, ["invisible characters"]),
    (27, "​cloud.example.test", H, ["invisible characters", "https:// added"]),
]

# (row, entered, what the refusal names). Row 28, the empty value, is
# test_an_empty_value_is_no_address.
REFUSED = [
    (29, "ftp://cloud.example.test", ["it starts with ftp://", "https:// only"]),
    (29, "ws://cloud.example.test", ["it starts with ws://"]),
    (29, "file://cloud.example.test", ["it starts with file://"]),
    (30, "https://сloud.example.test", ["'с' (U+0441 CYRILLIC SMALL LETTER ES)"]),
    (30, "https://clοud.example.test", ["(U+03BF GREEK SMALL LETTER OMICRON)"]),
    (30, "https://clöud.example.test", ["(U+00F6 LATIN SMALL LETTER O WITH DIAERESIS)"]),
    (30, "ｈｔｔｐｓ://cloud.example.test",
     ["(U+FF48 FULLWIDTH LATIN SMALL LETTER H)"]),
    (31, "https://cloud,example.test", ["',' (U+002C COMMA) cannot be in a host name"]),
    (32, "https://cloud.example.test).", ["')' (U+0029 RIGHT PARENTHESIS)"]),
    (33, '"https://cloud.example.test', ["'\"' (U+0022 QUOTATION MARK)"]),
    (34, "cloud", ["'cloud' has no domain: copy the whole address from the browser"]),
    (35, "https://cloud.example.test:99999", ["the port 99999 is not between 1 and 65535"]),
    (35, "https://cloud.example.test:abc", ["the port has 'a' (U+0061 LATIN SMALL LETTER A)"]),
    (36, "https://", ["it has no host"]),
    (37, "https://a.example.test https://b.example.test", ["it holds two addresses"]),
]


def rows(table):
    seen = Counter()
    params = []
    for row in table:
        seen[row[0]] += 1
        params.append(pytest.param(*row[1:], id=f"row{row[0]}-{seen[row[0]]}"))
    return params


@pytest.mark.parametrize("entered, used", rows(SILENT))
def test_a_cosmetic_difference_is_corrected_without_a_word(entered, used):
    address = server._read_address(entered)
    assert (address.used, address.changes, address.refusal) == (used, (), "")


@pytest.mark.parametrize("entered, used, named", rows(CORRECTED))
def test_a_copy_artifact_is_corrected_and_each_change_named(entered, used, named):
    address = server._read_address(entered)
    assert (address.used, address.refusal) == (used, "")
    changes = "; ".join(address.changes)
    assert all(part in changes for part in named), changes


@pytest.mark.parametrize("entered, named", rows(REFUSED))
def test_a_typo_is_refused_naming_it(entered, named):
    address = server._read_address(entered)
    assert (address.used, address.changes) == ("", ())
    assert all(part in address.refusal for part in named), address.refusal


@pytest.mark.parametrize("entered", ["", "   ", "​", "\r\n"])
def test_an_empty_value_is_no_address(cloud, use_address, entered):
    assert use_address(entered)[1:] == ("", (), "")
    with pytest.raises(RuntimeError, match="No YB Cloud address configured.*YB_CLOUD_BASE_URL"):
        asyncio.run(server.get_bridges())
    assert cloud.requests == []


@pytest.mark.parametrize("entered", [row[1] for row in SILENT + CORRECTED + REFUSED] + [""])
def test_the_address_used_reads_as_itself(entered):
    used = server._read_address(entered).used
    assert server._read_address(used) == (used, used, (), "")


# --- the character check ---------------------------------------------------------------

def test_the_path_query_and_fragment_are_dropped_unread():
    address = server._read_address('https://cloud.example.test/с,"x"?q=ö#ｈ')
    assert (address.used, address.refusal) == (H, "")


@pytest.mark.parametrize("entered, named", [
    ("https://cloud.example.test:８４４３", "U+FF18 FULLWIDTH DIGIT EIGHT"),
    ("https://alice:secret＠cloud.example.test", "U+FF20 FULLWIDTH COMMERCIAL AT"),
    ("https://cloud_1.example.test", "U+005F LOW LINE"),
    ("https://[2001:db8::g]", "U+0067 LATIN SMALL LETTER G"),
])
def test_full_width_and_other_characters_are_not_normalised_but_named(entered, named):
    address = server._read_address(entered)
    assert address.used == "" and named in address.refusal
    assert "secret" not in address.refusal


@pytest.mark.parametrize("entered, used", [
    ("https://[2001:DB8::1]:8443", "https://[2001:db8::1]:8443"),
    ("[::1]", "https://[::1]"),
])
def test_an_ipv6_literal_is_kept(entered, used):
    assert server._read_address(entered).used == used


@pytest.mark.parametrize("entered", [
    "[", "[]", "@", "://", ":", "https://[", "https://:", "http://:80", "\x00", "[x](",
    "%", "https://%41.example.test", "https://10.0.0.999", "https://cloud..example.test",
    "https://cloud.example.test:" + "9" * 5000, "a" * 5000, "https://" + "a." * 300 + "test",
], ids=lambda entered: repr(entered)[:30])
def test_any_value_gives_an_address_or_a_reason_and_never_raises(entered):
    address = server._read_address(entered)
    assert bool(address.used) != bool(address.refusal)
    assert "could not be read" not in address.refusal


# --- where the outcome is shown ------------------------------------------------------------

@pytest.fixture
def no_folder_note(monkeypatch):
    monkeypatch.setattr(server, "FILES_DIR", "")


@pytest.mark.parametrize("entered", [row[1] for row in SILENT] + [""])
def test_the_expected_case_says_nothing_at_startup(use_address, no_folder_note, entered):
    use_address(entered)
    assert server._startup_notes() == []


def test_a_corrected_address_is_named_at_startup(use_address, no_folder_note):
    use_address("cloud.example.test/dashboard")
    assert server._startup_notes() == [
        "MCP-YBCloud: YB_CLOUD_BASE_URL is 'cloud.example.test/dashboard': https:// added; "
        "the path dropped. The server uses https://cloud.example.test."]


def test_invisible_characters_show_in_the_startup_line(use_address, no_folder_note):
    use_address("​ https://cloud.example.test/")
    [line] = server._startup_notes()
    assert "'\\u200b https://cloud.example.test/'" in line
    assert "invisible characters copied with it dropped. The server uses" in line


def test_a_refused_address_is_a_startup_warning(use_address, no_folder_note):
    use_address("https://cloud,example.test")
    assert server._startup_notes() == [
        "MCP-YBCloud WARNING: YB_CLOUD_BASE_URL is 'https://cloud,example.test' and cannot be "
        "used: ',' (U+002C COMMA) cannot be in a host name - retype it: a host has only the "
        "Latin letters a-z, the digits 0-9, '-' and '.'. Every call to the Cloud fails until "
        "it is corrected."]


CALLS = {
    "post": lambda sheet: server._post("/x"),
    "post_status": lambda sheet: server._post_status("/x"),
    "put": lambda sheet: server._put("/x"),
    "put_status": lambda sheet: server._put_status("/x"),
    "delete": lambda sheet: server._delete("/x"),
    "delete_status": lambda sheet: server._delete_status("/x"),
    "get_json": lambda sheet: server._get_json("/x"),
    "post_file": lambda sheet: server._post_file("/x", sheet, {}),
}


@pytest.fixture
def sheet(tmp_path):
    path = tmp_path / "sheet.xlsx"
    path.write_bytes(b"PK\x03\x04xlsx")
    return str(path)


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_every_helper_refuses_a_refused_address_and_sends_nothing(cloud, use_address, sheet,
                                                                   call):
    use_address("cloud")
    with pytest.raises(RuntimeError, match="^The YB Cloud address 'cloud' cannot be used - "
                                           "nothing was sent: 'cloud' has no domain"):
        asyncio.run(call(sheet))
    assert cloud.requests == []


def test_the_client_sees_the_reason_in_the_tool_error(cloud, use_address):
    use_address("https://сloud.example.test")
    with pytest.raises(Exception, match=r"U\+0441 CYRILLIC SMALL LETTER ES"):
        asyncio.run(server.mcp.call_tool("get_bridges", {}))
    assert cloud.requests == []


@pytest.mark.parametrize("entered", [
    "cloud.example.test/dashboard", "http://cloud.example.test", "hxxps://cloud.example.test",
    "[portal](https://cloud.example.test/dashboard)", "HTTPS://Cloud.Example.TEST:443/",
])
def test_the_request_goes_to_the_address_used(cloud, run_tool, use_address, entered):
    use_address(entered)
    cloud.on("POST", BRIDGES, json_body={"items": []})
    run_tool(server.get_bridges)
    assert str(cloud.requests[0].url) == H + BRIDGES


@pytest.fixture
def unreachable(monkeypatch):
    """Every client the server opens fails to connect, as to a host that does not resolve."""
    real_client = httpx.AsyncClient
    raised = {"error": httpx.ConnectError, "text": "[Errno 11001] getaddrinfo failed"}

    def fail(request: httpx.Request) -> httpx.Response:
        raise raised["error"](raised["text"], request=request)

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fail)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    return raised


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_no_answer_names_the_address_used(unreachable, use_address, sheet, call):
    use_address("https://cloud.example.test")
    with pytest.raises(httpx.ConnectError) as raised:
        asyncio.run(call(sheet))
    assert str(raised.value) == ("[Errno 11001] getaddrinfo failed - address used: "
                                 "https://cloud.example.test")
    assert raised.value.request.url.host == "cloud.example.test"


def test_no_answer_from_a_corrected_address_names_what_was_entered(unreachable, use_address):
    use_address("http://cloud.example.test/dashboard")
    with pytest.raises(httpx.ConnectError) as raised:
        asyncio.run(server.get_bridges())
    assert str(raised.value).endswith(
        "address used: https://cloud.example.test, made from YB_CLOUD_BASE_URL "
        "'http://cloud.example.test/dashboard': http:// changed to https://; the path dropped")


def test_a_timeout_without_text_is_named_by_its_class(unreachable, use_address):
    use_address("cloud.example.test")
    unreachable.update(error=httpx.ReadTimeout, text="")
    with pytest.raises(httpx.ReadTimeout, match="^ReadTimeout - address used: https://cloud"):
        asyncio.run(server.get_bridges())


def test_a_tool_that_catches_no_answer_still_does(unreachable, run_tool):
    result = run_tool(server.start_liquidity_provider, 7)
    assert result["ok"] is False and result["httpStatus"] is None
    assert "no answer from the Cloud (ConnectError)" in result["error"]


def test_an_error_page_names_the_address(cloud, use_address):
    use_address("cloud.example.test")
    cloud.on("POST", BRIDGES, status=404, text=PAGE, headers={"content-type": "text/html"})
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(server.get_bridges())
    assert str(raised.value).endswith(
        " | note: a web page answered - address used: https://cloud.example.test, made from "
        "YB_CLOUD_BASE_URL 'cloud.example.test': https:// added")


def test_an_error_page_is_named_in_a_status_result(cloud):
    cloud.on("POST", "/x", status=405, text=PAGE)  # no content type: known by its text
    result = asyncio.run(server._post_status("/x"))
    assert result["note"] == "a web page answered - address used: https://cloud.example.test"


@pytest.mark.parametrize("status, answer", [
    (404, {"json_body": {"title": "Not Found"}}),
    (500, {"text": "Internal error"}),
    (200, {"text": PAGE}),
])
def test_an_answer_that_is_no_error_page_gets_no_note(cloud, status, answer):
    cloud.on("POST", "/x", status=status, **answer)
    assert "note" not in asyncio.run(server._post_status("/x"))


# --- the echo rule -------------------------------------------------------------------------

@pytest.mark.parametrize("entered", [
    "https://alice:secret@cloud.example.test/a,b?token=abc;x=1#z",
    "alice:secret@cloud.example.test?token=abc",
    "https://cloud.example.test/x？token=abc",
    "https://cloud.example.test#abc",
    "https://alice:secret@cloud,example.test/?token=abc",
    "https://alice:secret＠cloud.example.test",
    "<https://alice:secret@cloud.example.test>",
])
def test_no_user_name_password_query_or_fragment_is_shown(cloud, use_address, no_folder_note,
                                                         entered):
    address = use_address(entered)
    shown = server._startup_notes()
    if address.used:
        shown.append(server._address_note())
    else:
        with pytest.raises(RuntimeError) as raised:
            asyncio.run(server.get_bridges())
        shown.append(str(raised.value))
    assert shown
    for line in shown:
        assert "alice" not in line and "secret" not in line and "abc" not in line, line
