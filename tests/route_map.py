"""The route map: every Cloud API route a tool calls, recorded from the tests.

The `cloud` fixture hands every request a test makes to `RouteMap.record`, which notes its
method and path with each tool on the call stack - the tool the test called, and any tool that
one calls in turn. Two kinds of request are not recorded: those the error classifier makes for
itself (the Cloud's spec, the token probe), which are not routes of the tool, and those to a path
no spec snapshot covers (a signed download URL, the spec documents), which are not the Cloud's API.

At the end of a run `finish` compares what was recorded with tests/route_map.json:
- a route, or a tool of a route, that the file lacks fails any run;
- after a whole run (every test selected, none failed), any difference at all fails it.
`YB_UPDATE_ROUTE_MAP=1 python -m pytest` writes the file instead.
"""

import json
import os
import pathlib
import sys
from typing import Any

import pytest

import contract

MAP_FILE = pathlib.Path(__file__).resolve().parent / "route_map.json"
UPDATE = "YB_UPDATE_ROUTE_MAP"
ABOUT = ("Every Cloud API route a tool calls, recorded from the tests (tests/route_map.py). "
         f"Do not edit: {UPDATE}=1 python -m pytest writes it.")

# The error classifier's own requests (the spec, the token probe) run under this function.
_NOT_THE_TOOLS = frozenset({"_error_hint"})


def _api_route(method: str, path: str) -> str | None:
    """The route as the map keeps it - the spec's path, so a path with an id in it is kept
    as its template - when a snapshot of the Cloud's spec has it or lists it as not there
    yet; None otherwise."""
    spec = contract.spec_for(path)
    if spec is None:
        return None
    route = contract.spec_path(spec, path) or path
    if (method.lower() in (spec["paths"].get(route) or {})
            or (method, path) in contract.NOT_IN_SPEC):
        return route
    return None


class RouteMap:
    """The routes seen in this run, each with the tools that called it."""

    def __init__(self, server_file: str, tools: set[str]) -> None:
        self._server_file = server_file
        self._tools = tools
        self.routes: dict[tuple[str, str], set[str]] = {}

    def record(self, method: str, path: str) -> None:
        """Note one request, with every tool on the call stack."""
        called: set[str] = set()
        frame = sys._getframe(1)
        while frame is not None:
            code = frame.f_code
            if code.co_filename == self._server_file:
                if code.co_name in _NOT_THE_TOOLS:
                    return
                if code.co_name in self._tools:
                    called.add(code.co_name)
            frame = frame.f_back
        route = _api_route(method, path) if called else None
        if route:
            self.routes.setdefault((method, route), set()).update(called)

    def document(self) -> dict[str, Any]:
        """The file's content for the routes seen: ordered by path, then method."""
        rows = []
        for (method, path), tools in sorted(self.routes.items(), key=lambda kv: (kv[0][1], kv[0][0])):
            row: dict[str, Any] = {"method": method, "path": path, "tools": sorted(tools)}
            waiting = contract.NOT_IN_SPEC.get((method, path))
            if waiting:
                row["notInSpec"] = waiting
            rows.append(row)
        return {"about": ABOUT, "routes": rows}


def load(path: pathlib.Path = MAP_FILE) -> dict[tuple[str, str], set[str]]:
    """The saved map: (method, path) -> tools. Empty when there is no file."""
    if not path.exists():
        return {}
    saved = json.loads(path.read_text(encoding="utf-8"))
    return {(row["method"], row["path"]): set(row["tools"]) for row in saved["routes"]}


def problems(seen: RouteMap, whole_run: bool, path: pathlib.Path = MAP_FILE) -> list[str]:
    """Every way the saved map differs from the routes seen, one line each."""
    saved = load(path)
    out = []
    for (method, route), tools in sorted(seen.routes.items()):
        have = saved.get((method, route))
        if have is None:
            out.append(f"{method} {route}: not in the map (called by {', '.join(sorted(tools))})")
        elif tools - have:
            out.append(f"{method} {route}: the map lacks the tools "
                       f"{', '.join(sorted(tools - have))}")
    if out or not whole_run:
        return out
    for (method, route), tools in sorted(saved.items()):
        now = seen.routes.get((method, route))
        if now is None:
            out.append(f"{method} {route}: in the map, but no test calls it any more")
        elif tools - now:
            out.append(f"{method} {route}: the map names tools no test sees calling it: "
                       f"{', '.join(sorted(tools - now))}")
    if not out and json.loads(path.read_text(encoding="utf-8")) != seen.document():
        out.append("the map's other fields differ from this run's (its notes on routes not in "
                   "the spec, its order or its `about` line)")
    return out


def _whole_run(session: pytest.Session, deselected: bool) -> bool:
    """Whether every test of the suite ran and none failed."""
    config = session.config
    return (not deselected and session.testsfailed == 0 and session.testscollected > 0
            and config.args_source == pytest.Config.ArgsSource.TESTPATHS
            and not config.option.keyword and not config.option.markexpr)


def finish(session: pytest.Session, seen: RouteMap, deselected: bool) -> None:
    """At the end of a run: write the map (YB_UPDATE_ROUTE_MAP=1) or check it."""
    whole = _whole_run(session, deselected)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")

    def say(lines: list[str], red: bool = True) -> None:
        if reporter is None:
            print("\n".join(lines), file=sys.stderr)
            return
        reporter.write_sep("=", "route map", red=red, green=not red)
        for line in lines:
            reporter.write_line(line)

    if os.environ.get(UPDATE):
        if not whole:
            say([f"tests/route_map.json not written: {UPDATE}=1 needs the whole suite, "
                 "passing"])
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            return
        with MAP_FILE.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(seen.document(), fh, indent=1)
            fh.write("\n")
        say([f"wrote tests/route_map.json: {len(seen.routes)} routes"], red=False)
        return
    found = problems(seen, whole)
    if found:
        say([f"tests/route_map.json does not match the routes the tools call "
             f"(run {UPDATE}=1 python -m pytest):", *found])
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
