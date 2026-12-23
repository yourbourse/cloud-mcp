"""Contract check: a request body the server sends must fit the Cloud's OpenAPI spec.

The Cloud ignores a request field it does not know, without an error. A tool that names a
field the way a sibling contract does (`coreSymbol` where the command reads `fixSymbol`)
is answered 200 and does something else. Every
schema of the spec says `additionalProperties: false`, so the spec itself tells which
names are right. This module checks a body against it:

- every field must be one the schema names - letter case aside, as the Cloud reads them;
- every required field must be there;
- types, enums, minimum / maximum, minLength and minItems hold, at every level;
- the path and the method must be in the spec when the path is one a snapshot covers;
- the operation must not be a stub: the spec marks those "(BETA)" and the Cloud answers 501.

An Excel upload is a multipart form, not JSON: its fields are checked against the form the
spec gives the path - every field one the form names (letter case aside), the required
ones there, a file only where the form takes one, and a value of the type, minimum and
maximum the form gives it.

Three gaps of the spec itself are allowed: the record
key `__hash` of a model built on ObjectHashBase - every read carries it, the spec does not
list it and the Cloud ignores it in a request; a field a command takes that the spec does not
list, named in _HIDDEN_FIELDS; and a name where the spec has an integer enum of format
"Enumeration" - the Cloud reads and writes the name, while the spec lists the numbers only
(the floating-leverage rule's `calculationType` and `positionRangeType`).

The Cloud serves its API as two documents, configuration and reporting; each has a saved
snapshot in tests/spec/ (made by scripts/snapshot_spec.py) with the paths it covers in
`x-snapshot.prefixes`. A request to a path no snapshot covers is not checked, nor one of
NOT_IN_SPEC while the snapshot lacks it. The `cloud` fixture runs the check on every request
a test makes; a test that sends a malformed body on purpose is marked `contract_exempt`.
"""

import json
import pathlib
import re
from functools import lru_cache
from typing import Any

SPEC_DIR = pathlib.Path(__file__).resolve().parent / "spec"
_REF = "#/components/schemas/"
_JSON_TYPES = ("application/json", "text/json")
_FORM = "multipart/form-data"
_HASH_BASE = "Common.Model.ObjectHashBase"
_HASH_KEY = "__hash"
_NAMED_ENUM = "Enumeration"
# Fields a command takes that the spec does not list, by schema, lower case.
_HIDDEN_FIELDS: dict[str, set[str]] = {
    # Skips the checks across rules and groups.
    "FloatingLeverage.Commands.SetFloatingLeverageConfigCommand": {"__skipvalidation"},
}

# Operations a tool calls that no Cloud's spec has yet, and why. The check skips one only
# while the snapshot lacks it; test_contract fails once a snapshot has it, so that the entry
# is taken out and the tool's bodies are checked from then on.
NOT_IN_SPEC: dict[tuple[str, str], str] = {}


@lru_cache(maxsize=1)
def load_specs() -> tuple[dict[str, Any], ...]:
    """Every snapshot of tests/spec/, one per document of the Cloud's API."""
    return tuple(json.loads(path.read_text(encoding="utf-8"))
                 for path in sorted(SPEC_DIR.glob("*.json")))


def spec_for(path: str, specs: tuple[dict[str, Any], ...] | None = None) -> dict[str, Any] | None:
    """The snapshot that covers path, or None."""
    return next((spec for spec in (load_specs() if specs is None else specs)
                 if covered(path, spec)), None)


@lru_cache(maxsize=1024)
def _template_re(template: str) -> re.Pattern[str]:
    """A spec path with {name} segments as a pattern for a path a request sends."""
    return re.compile(re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(template)))


def spec_path(spec: dict[str, Any], path: str) -> str | None:
    """The key of spec["paths"] a request's path is: the path itself, or a template whose
    {name} segments it fills (DELETE liquidity-provider/4101 is
    liquidity-provider/{liquidityProviderId}). None when the spec has neither."""
    if path in spec["paths"]:
        return path
    return next((template for template in spec["paths"]
                 if "{" in template and _template_re(template).fullmatch(path)), None)


def _flat(spec: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """schema with its $ref and allOf parts folded into one: the properties and the required
    names of every part, closed when any object part says additionalProperties: false, and
    the names of the schemas it is built from (`refs`)."""
    out: dict[str, Any] = {"properties": {}, "required": set(), "closed": False,
                           "refs": set()}

    def merge(part: dict[str, Any], depth: int) -> None:
        if depth > 40:
            raise ValueError("schema nesting too deep - a $ref cycle?")
        ref = part.get("$ref")
        if isinstance(ref, str):
            name = ref[len(_REF):] if ref.startswith(_REF) else ref
            target = spec["components"]["schemas"].get(name)
            if target is None:
                raise KeyError(f"the snapshot has no schema {name!r}")
            out["refs"].add(name)
            merge(target, depth + 1)
        for sub in part.get("allOf") or []:
            merge(sub, depth + 1)
        for key, value in part.items():
            if key in ("$ref", "allOf"):
                continue
            if key == "properties":
                out["properties"].update(value)
            elif key == "required":
                out["required"] |= set(value)
            elif key == "additionalProperties":
                if value is False:
                    out["closed"] = True
                elif isinstance(value, dict):
                    out["values"] = value
            elif key == "nullable":
                out["nullable"] = bool(out.get("nullable")) or bool(value)
            else:
                out.setdefault(key, value)

    merge(schema, 0)
    return out


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def check_value(spec: dict[str, Any], schema: dict[str, Any], value: Any,
                where: str = "body") -> list[str]:
    """Every way value breaks schema, one line each, prefixed with where it is."""
    flat = _flat(spec, schema)
    if value is None:
        return [] if flat.get("nullable") or not flat.get("type") else [f"{where}: null"]
    kind = flat.get("type") or ("object" if flat["properties"] or flat["closed"] else None)
    got = _type_name(value)
    problems: list[str] = []
    if kind == "integer" and flat.get("format") == _NAMED_ENUM and got == "string":
        # A property-level JsonStringEnumConverter: the wire takes the name, the spec lists
        # only the numbers (see the module docstring), so the name itself is not checked.
        return [] if value.strip() else [f"{where}: an empty enum name"]
    if kind == "integer" and got != "integer":
        return [f"{where}: expected an integer, got {got} {value!r}"]
    if kind == "number" and got not in ("integer", "number"):
        return [f"{where}: expected a number, got {got} {value!r}"]
    if kind in ("string", "boolean", "array", "object") and got != kind:
        return [f"{where}: expected {kind}, got {got} {value!r}"[:200]]
    enum = flat.get("enum")
    if enum is not None:
        allowed = [str(e).lower() for e in enum] if got == "string" else enum
        if (str(value).lower() if got == "string" else value) not in allowed:
            problems.append(f"{where}: {value!r} is not one of {enum}")
    if got in ("integer", "number") and enum is None:
        if "minimum" in flat and value < flat["minimum"]:
            problems.append(f"{where}: {value} is below the minimum {flat['minimum']}")
        if "maximum" in flat and value > flat["maximum"]:
            problems.append(f"{where}: {value} is above the maximum {flat['maximum']}")
    if got == "string" and "minLength" in flat and len(value) < flat["minLength"]:
        problems.append(f"{where}: shorter than {flat['minLength']} characters")
    if got == "array":
        if "minItems" in flat and len(value) < flat["minItems"]:
            problems.append(f"{where}: fewer than {flat['minItems']} items")
        if isinstance(flat.get("items"), dict):
            for index, item in enumerate(value):
                problems += check_value(spec, flat["items"], item, f"{where}[{index}]")
    if got == "object":
        known = {name.lower(): name for name in flat["properties"]}
        sent = {key.lower(): key for key in value}
        for name in sorted(flat["required"]):
            if name.lower() not in sent:
                problems.append(f"{where}: the required field {name!r} is missing")
        # Allowed although not declared: the record key of a model built on ObjectHashBase,
        # and a field the spec does not list (see the module docstring).
        undeclared: set[str] = set()
        if _HASH_BASE in flat["refs"]:
            undeclared.add(_HASH_KEY)
        for schema_name in flat["refs"]:
            undeclared |= _HIDDEN_FIELDS.get(schema_name, set())
        for key, item in value.items():
            name = known.get(key.lower())
            if name is not None:
                problems += check_value(spec, flat["properties"][name], item, f"{where}.{key}")
            elif isinstance(flat.get("values"), dict):
                problems += check_value(spec, flat["values"], item, f"{where}.{key}")
            elif flat["closed"] and key.lower() not in undeclared:
                problems.append(f"{where}: unknown field {key!r} - the schema has "
                                f"{sorted(flat['properties'])}")
    return problems


def covered(path: str, spec: dict[str, Any]) -> bool:
    """Whether the snapshot covers path (it starts with one of the snapshot's prefixes)."""
    return any(path.startswith(p) for p in spec.get("x-snapshot", {}).get("prefixes", []))


def form_parts(content_type: str, body: bytes) -> list[tuple[str, bool, bytes]]:
    """The parts of a multipart/form-data body as (field name, whether it is a file, data)."""
    match = re.search(r'boundary="?([^";]+)"?', content_type)
    if not match:
        return []
    parts: list[tuple[str, bool, bytes]] = []
    for chunk in body.split(b"--" + match.group(1).encode()):
        head, separator, data = chunk.partition(b"\r\n\r\n")
        name = re.search(rb'\bname="([^"]*)"', head)
        if separator and name:
            parts.append((name.group(1).decode(), b"filename=" in head,
                          data[:-2] if data.endswith(b"\r\n") else data))
    return parts


def _form_value(schema: dict[str, Any], text: str) -> Any:
    """The text of a form field as the type its schema names, where it reads as one - so
    that check_value judges it as the Cloud's form binding would."""
    kind = schema.get("type")
    if kind == "integer" and re.fullmatch(r"[+-]?\d+", text.strip()):
        return int(text)
    if kind == "number" and re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)", text.strip()):
        return float(text)
    if kind == "boolean" and text.strip().lower() in ("true", "false"):
        return text.strip().lower() == "true"
    return text


def check_form(spec: dict[str, Any], schema: dict[str, Any],
               parts: list[tuple[str, bool, bytes]], where: str) -> list[str]:
    """Every way the fields of a multipart form break the form's schema."""
    flat = _flat(spec, schema)
    known = {name.lower(): name for name in flat["properties"]}
    sent: set[str] = set()
    problems: list[str] = []
    for field, is_file, data in parts:
        name = known.get(field.lower())
        if name is None:
            problems.append(f"{where}: unknown form field {field!r} - the form has "
                            f"{sorted(flat['properties'])}")
            continue
        sent.add(name.lower())
        prop = _flat(spec, flat["properties"][name])
        if is_file != (prop.get("format") == "binary"):
            problems.append(f"{where}: {field!r} is sent as a "
                            f"{'file' if is_file else 'value'}, the form takes a "
                            f"{'value' if is_file else 'file'}")
        elif not is_file:
            text = data.decode("utf-8", "replace")
            problems += check_value(spec, flat["properties"][name], _form_value(prop, text),
                                    f"{where}.{field}")
    for name in sorted(flat["required"]):
        if name.lower() not in sent:
            problems.append(f"{where}: the required form field {name!r} is missing")
    return problems


def check_request(method: str, path: str, content_type: str, body: bytes,
                  spec: dict[str, Any] | None = None) -> list[str]:
    """The problems of one request, or [] - also [] for a path no snapshot covers."""
    spec = spec_for(path) if spec is None else spec
    if spec is None or not covered(path, spec):
        return []
    where = f"{method} {path}"
    operations = spec["paths"].get(spec_path(spec, path) or path)
    operation = (operations or {}).get(method.lower())
    if operation is None and (method.upper(), path) in NOT_IN_SPEC:
        return []
    if operations is None:
        return [f"{where}: the spec has no such path"]
    if operation is None:
        return [f"{where}: the spec has no {method} here, only {sorted(operations)}"]
    if operation.get("x-beta"):
        return [f"{where}: the spec marks it BETA - a stub, the Cloud answers 501"]
    content = (operation.get("requestBody") or {}).get("content") or {}
    if not body:
        return [] if not operation.get("requestBody", {}).get("required") else \
            [f"{where}: the request has no body"]
    if not content:
        return [f"{where}: a body was sent, the endpoint takes none"]
    if _FORM in content_type:
        if _FORM not in content:
            return [f"{where}: a multipart form was sent, the endpoint takes {sorted(content)}"]
        return check_form(spec, content[_FORM]["schema"], form_parts(content_type, body),
                          f"{where} form")
    if not any(t in content_type for t in _JSON_TYPES):
        return [f"{where}: a body of type {content_type!r} was sent, the endpoint takes "
                f"{sorted(content)}"]
    schema = next((content[t]["schema"] for t in _JSON_TYPES if t in content), None)
    if schema is None:
        return [f"{where}: a JSON body was sent, the endpoint takes {sorted(content)}"]
    return [f"{where} {p}" for p in check_value(spec, schema, json.loads(body))]


def check_requests(requests) -> list[str]:
    """The problems of a list of httpx.Request, in order."""
    problems: list[str] = []
    for request in requests:
        problems += check_request(request.method, request.url.path,
                                  request.headers.get("content-type", ""), request.content)
    return problems
