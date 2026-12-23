"""Test harness for server.py: the Cloud is replaced by an httpx mock transport.

Nothing here reaches the network or needs a real PAT. A test queues the Cloud's answers
on the `cloud` fixture, calls a tool through `run_tool`, and asserts on the requests the
tool sent (`cloud.calls`) and on what it returned.
"""

import asyncio
import base64
import json
import os
from typing import Any

# server.py reads its configuration from the environment at import, so these are set
# first. Fixed values: a developer's real PAT or base URL never takes part in a run.
os.environ["YB_CLOUD_BASE_URL"] = "https://cloud.example.test"
os.environ["YB_CLOUD_PAT_TOKEN"] = "test-pat"
os.environ["YB_CLOUD_PAT_TOKEN_LP"] = ""
os.environ["YB_CLOUD_PAT_TOKEN_ME"] = ""
os.environ["YB_CLOUD_PERMISSION_TESTS"] = ""
os.environ["YB_CLOUD_FILES_DIR"] = ""
os.environ["YB_CLOUD_FILES_DIR_DEFAULT"] = ""

import httpx  # noqa: E402
import pytest  # noqa: E402

import contract  # noqa: E402
import route_map  # noqa: E402
import server  # noqa: E402

# Every route a tool sends to the fake Cloud, checked against tests/route_map.json at the end.
# With the permission-test tool, which is not registered here: its route belongs in the map too.
ROUTES = route_map.RouteMap(server.__file__, {t.name for t in asyncio.run(server.mcp.list_tools())}
                            | {"create_personal_access_token"})
_deselected = False


def pytest_deselected(items: list[pytest.Item]) -> None:
    global _deselected
    _deselected = _deselected or bool(items)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    route_map.finish(session, ROUTES, _deselected)


# A profile write first reads the profile it is about to change, by its id, to know which
# revision it starts from (server._profile_now). A test that queues no answer for that read
# gets a profile that cannot be read, and the read is kept in `side_reads`, out of `requests`
# and `calls`: such a test is about what the write sends.
PROFILE_READS = frozenset({("POST", "/api/v1/config/bridge/profile/details"),
                           ("POST", "/api/v1/config/fix-session-set/profile/details")})


class FakeCloud:
    """Answers queued responses and records every request the server makes."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.side_reads: list[httpx.Request] = []
        self._answers: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def on(self, method: str, path: str, status: int = 200, json_body: Any = None,
           text: str | None = None, headers: dict[str, str] | None = None,
           content: bytes | None = None) -> None:
        """Queue an answer for `method path`. Several answers are given in order; the
        last one repeats. No json_body and no text = an empty body (the Cloud's 202);
        content = a binary body (a downloaded file)."""
        self._answers.setdefault((method, path), []).append(
            {"status": status, "json_body": json_body, "text": text, "headers": headers or {},
             "content": content})

    def now(self, method: str, path: str, **answer: Any) -> None:
        """Answer `method path` with this from now on, dropping what was queued for it: for
        a test that calls several tools one after another."""
        self._answers.pop((method, path), None)
        self.on(method, path, **answer)

    def serve_spec(self, document: str, *routes: str) -> None:
        """Answer GET /api/v2.0/<document>.json ("configuration" / "reporting") with an API
        spec that lists `routes`, each "METHOD /api/...", and nothing else. The error
        classifier reads it to tell a route this Cloud lacks from a PAT it refused."""
        paths: dict[str, dict[str, Any]] = {}
        for route in routes:
            method, path = route.split(" ", 1)
            paths.setdefault(path, {})[method.lower()] = {}
        self.on("GET", f"/api/v2.0/{document}.json", json_body={"paths": paths})

    def handler(self, request: httpx.Request) -> httpx.Response:
        queue = self._answers.get((request.method, request.url.path))
        if not queue and (request.method, request.url.path) in PROFILE_READS \
                and "revision" not in json.loads(request.content):
            self.side_reads.append(request)
            ROUTES.record(request.method, request.url.path)
            return httpx.Response(200, json={"profile": {}})
        self.requests.append(request)
        ROUTES.record(request.method, request.url.path)
        if not queue:
            raise AssertionError(f"unexpected request: {request.method} {request.url.path}")
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if answer["json_body"] is not None:
            return httpx.Response(answer["status"], json=answer["json_body"],
                                  headers=answer["headers"])
        if answer["content"] is not None:
            return httpx.Response(answer["status"], content=answer["content"],
                                  headers=answer["headers"])
        return httpx.Response(answer["status"], text=answer["text"] or "",
                              headers=answer["headers"])

    @property
    def calls(self) -> list[tuple[str, str, Any]]:
        """Every request so far as (method, path, parsed JSON body or None)."""
        return [(r.method, r.url.path, json.loads(r.content) if r.content else None)
                for r in self.requests]


@pytest.fixture(autouse=True)
def fresh_caches():
    """Every test starts with no cached spec and no cached token probe: the error classifier
    reads both, so one test's Cloud must not answer for another's. And with no profile write
    remembered as the server's own: a discard decides by them."""
    server._spec_cache.clear()
    server._probe_cache.clear()
    server._OWN_WRITES.clear()
    yield
    server._spec_cache.clear()
    server._probe_cache.clear()
    server._OWN_WRITES.clear()


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """The fake Cloud, wired into every httpx.AsyncClient server.py opens.

    After the test, every request it made to a path a spec snapshot covers is checked
    against the spec (tests/contract.py, snapshots in tests/spec/): a field the endpoint
    does not have, a missing required one or a wrong type is an error of the test. A test
    that sends a malformed body on purpose is marked `contract_exempt`.
    """
    fake = FakeCloud()
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(fake.handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", client)
    yield fake
    if request.node.get_closest_marker("contract_exempt") is None:
        problems = contract.check_requests(fake.requests + fake.side_reads)
        if problems:
            pytest.fail("request body does not fit the Cloud's spec:\n" + "\n".join(problems),
                        pytrace=False)


@pytest.fixture
def use_address(monkeypatch: pytest.MonkeyPatch):
    """Read an entered YB_CLOUD_BASE_URL as the server does at import: ADDRESS and
    BASE_URL both follow it for the test. Returns the server's _Address."""
    def use(entered: str) -> Any:
        address = server._read_address(entered)
        monkeypatch.setattr(server, "ADDRESS", address)
        monkeypatch.setattr(server, "BASE_URL", address.used)
        return address
    return use


@pytest.fixture
def run_tool():
    """Call a tool and parse the JSON string it returns."""
    def run(tool, *args: Any, **kwargs: Any) -> Any:
        return json.loads(asyncio.run(tool(*args, **kwargs)))
    return run


@pytest.fixture
def make_jwt():
    """A JWT-shaped token with the given claims. Unsigned: the server reads exp only."""
    def make(**claims: Any) -> str:
        def part(obj: dict[str, Any]) -> str:
            return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
        return f"{part({'alg': 'none'})}.{part(claims)}.signature"
    return make
