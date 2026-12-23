"""Save the part of a stand's OpenAPI spec that the contract check reads.

    python scripts/snapshot_spec.py [--document configuration|reporting] <base-url> <out.json>
                                    <path-prefix> [<path-prefix> ...]

The documents are public, so no PAT is needed; one in YB_CLOUD_PAT_TOKEN is sent along, so leave
it unset for a stand it does not belong to. The Cloud serves its API as two
documents: `configuration` (the default; /api/v1/config and /api/v2/config) and `reporting`
(/api/v1/report). The document is read from <base-url>/api/v2.0/<document>.json, or from
/api/v1.0/ when a stand has no v2.0 of it (the two are the same document where both exist).
The snapshot keeps the paths that start with one of the prefixes (each starts with /api/;
in Git Bash set MSYS_NO_PATHCONV=1, or it rewrites them into Windows paths), every schema
they reference (directly or through other schemas), and nothing else. Descriptions and examples
are dropped: the check reads names, types and enums only. An operation the spec marks
"(BETA)" is kept with `x-beta: true` - the Cloud answers 501 there. The prefixes are written
into the snapshot, so the check knows which paths it covers - a request to such a path that
the spec does not have is an error, not a skip.

tests/contract.py holds the check; docs/CONTRIBUTING.md, "Contract check", says when to run this.
"""

import argparse
import datetime
import json
import os
import sys
from typing import Any

_DROPPED_KEYS = ("description", "example", "examples", "summary", "tags", "responses",
                 "operationId")
_METHODS = ("get", "put", "post", "delete", "patch")
DOCUMENTS = ("configuration", "reporting")


def _strip(node: Any, names: bool = False) -> Any:
    """node without the keys the check never reads, recursively.

    names: node is a `properties` map - its keys are field names, not keywords of the spec,
    so every one stays. A field named `operationId` or `description` was dropped with the
    keywords until 2026-11-24, and the check then took the field for one the endpoint lacks.
    """
    if isinstance(node, dict):
        return {k: _strip(v, names=k == "properties" and not names)
                for k, v in node.items() if names or k not in _DROPPED_KEYS}
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def _refs(node: Any) -> set[str]:
    """Names of the component schemas node refers to."""
    found: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            found.add(ref.rsplit("/", 1)[1])
        for value in node.values():
            found |= _refs(value)
    elif isinstance(node, list):
        for value in node:
            found |= _refs(value)
    return found


def _is_beta(operation: Any) -> bool:
    """Whether the spec marks the operation "(BETA)": a stub that answers 501."""
    return isinstance(operation, dict) and "(BETA)" in str(operation.get("summary") or "")


def _operations(item: dict[str, Any]) -> dict[str, Any]:
    """The operations of one path, stripped; a BETA one carries `x-beta: true`."""
    out = {}
    for method, operation in item.items():
        kept = _strip(operation)
        if method in _METHODS and _is_beta(operation):
            kept = {"x-beta": True, **kept}
        out[method] = kept
    return out


def trim_spec(spec: dict[str, Any], prefixes: list[str], taken: str = "",
              document: str = "configuration", version: str = "") -> dict[str, Any]:
    """The snapshot of spec for the paths under prefixes (see the module docstring)."""
    paths = {p: _operations(ops) for p, ops in (spec.get("paths") or {}).items()
             if any(p.startswith(prefix) for prefix in prefixes)}
    schemas = (spec.get("components") or {}).get("schemas") or {}
    wanted: set[str] = set()
    todo = _refs(paths)
    while todo:
        name = todo.pop()
        if name in wanted or name not in schemas:
            continue
        wanted.add(name)
        todo |= _refs(schemas[name]) - wanted
    return {
        "x-snapshot": {"document": document, "version": version, "taken": taken,
                       "prefixes": sorted(prefixes), "title": (spec.get("info") or {}).get("title")},
        "paths": dict(sorted(paths.items())),
        "components": {"schemas": {n: _strip(schemas[n]) for n in sorted(wanted)}},
    }


def fetch(base: str, document: str, token: str = "") -> tuple[dict[str, Any], str]:
    """(the document, the version it was read at): v2.0, or v1.0 when v2.0 is not there.
    The documents are public: a token is sent only when one is given."""
    import httpx

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    for version in ("v2.0", "v1.0"):
        resp = httpx.get(f"{base}/api/{version}/{document}.json", headers=headers, timeout=60.0)
        if resp.status_code == 404:
            continue
        resp.raise_for_status()
        return resp.json(), version
    raise SystemExit(f"the stand has no {document} document at /api/v2.0/ or /api/v1.0/")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     usage=__doc__.split("\n\n")[1].strip())
    parser.add_argument("--document", choices=DOCUMENTS, default="configuration")
    parser.add_argument("base")
    parser.add_argument("out")
    parser.add_argument("prefixes", nargs="+")
    args = parser.parse_args(argv[1:])
    not_api = [p for p in args.prefixes if not p.startswith("/api/")]
    if not_api:
        # Git Bash turns an argument that starts with / into a Windows path
        # (C:/Program Files/Git/api/...): the snapshot would hold no path at all.
        print(f"a prefix starts with /api/, got {not_api} - in Git Bash run with "
              "MSYS_NO_PATHCONV=1", file=sys.stderr)
        return 2
    # The documents are public; a PAT, when set, is sent along. Leave it
    # unset for a stand it was not issued by: it is not needed, and it should not travel there.
    token = os.environ.get("YB_CLOUD_PAT_TOKEN", "")
    spec, version = fetch(args.base.rstrip("/"), args.document, token)
    # The stand is not recorded: no host name of ours goes into a tracked file.
    snapshot = trim_spec(spec, args.prefixes, taken=datetime.date.today().isoformat(),
                         document=args.document, version=version)
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(snapshot, fh, indent=1, sort_keys=False)
        fh.write("\n")
    beta = sum(1 for ops in snapshot["paths"].values() for op in ops.values()
               if isinstance(op, dict) and op.get("x-beta"))
    print(f"{args.out}: {args.document} {version}, {len(snapshot['paths'])} paths, "
          f"{len(snapshot['components']['schemas'])} schemas, {beta} BETA operations")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
