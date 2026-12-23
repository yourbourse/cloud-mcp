"""Your Bourse Cloud MCP server

Transport: the Cloud PAT REST API, and nothing else. Authentication is a Bearer PAT
from YB_CLOUD_PAT_TOKEN (env-only — never hardcode one here).

Provides tools to interact with YourBourse Cloud API:
- MT5 Gateway / MT4 Bridge configuration (read/write parameters, profiles, hedging)
- Floating Leverage plugin configuration
- MT5 Coverage plugin: register / link to a gateway / configure / export and import
- FIX Session parameters and configuration:
    * FIX-SERVER (taker-side) sessions -> get/update/delete_fix_session_parameter
      (PAT API /config/fix-session/parameter, keyed by FixServerId + SenderCompId).
    * LP-CONNECTOR (maker-side) sessions -> update_lp_session_parameters, through the
      Excel export / import: the API has no call for a single parameter.
- Liquidity providers / pools / matching engines, component validation
- Core symbols: search, export, create, change, delete (the Excel round trip)
- Trade Blotter, Order Blotter, FIX Messages, Markouts reports
- Operation status tracking
- Recipes: the order of the steps of a task that takes several tools (get_recipe)

Not possible here (the API has no call for it):
  creating a FIX session, creating a bridge/MT5 gateway, reading a FIX session password.
  Creating an LP connector has a tool, create_liquidity_provider, for a Cloud release
  after v26.12.3.

Usage / discovery:
  Each @mcp.tool() docstring IS its documentation (it becomes the tool description
  shown to the MCP client). List the tools to see them all, or read the generated
  reference in docs/TOOLS.md.

Docs:
  README.md, docs/       - install, configuration, troubleshooting, security
  docs/CONTRIBUTING.md   - dev & test workflow, adding a tool, building the .mcpb
  docs/TOOLS.md          - generated reference for every tool
  docs/RECIPES.md        - generated: the recipes get_recipe returns (_RECIPES below)

API specs (authoritative and public - read without the PAT; swap the host per environment):
  Config: {BASE_URL}/api/v2.0/configuration.json
  Report: {BASE_URL}/api/v2.0/reporting.json
  (the same documents are at /api/v1.0/...; an older build serves only those)
  Swagger UI: {BASE_URL}/api/v1/config/docs/index.html
"""

import os
import re
import sys
import json
import math
import logging
import decimal
import time
import base64
import hashlib
import asyncio
import inspect
import functools
import contextlib
import ipaddress
import tomllib
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# Configuration
def _visible(text: str) -> str:
    """text without its invisible format characters (Unicode category Cf): zero-width
    spaces and joiners, direction marks, the byte-order mark. An address copied from a
    chat, a mail or a document can carry one that no form shows and str.strip() keeps;
    in front of the scheme it turned every call into httpx's "missing an 'http://' or
    'https://' protocol"."""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


class _Address(NamedTuple):
    """What _read_address made of the YB_CLOUD_BASE_URL a person entered."""
    shown: str                  # the entered value as a line or an error may show it (_shown_address)
    used: str                   # https://host[:port]; "" when refused or nothing was entered
    changes: tuple[str, ...]    # each correction in words; () for the same site, said quietly
    refusal: str                # why the value cannot be used; "" when it can, or is empty


class _AddressRefused(ValueError):
    """A value _read_address refuses; the message is the reason."""


# A pair a copy leaves around the whole value: quotes, backticks, guillemets, angle brackets.
_ADDRESS_WRAPPERS = {'"': '"', "'": "'", "`": "`", "«": "»", "“": "”", "<": ">"}
# A Markdown link, [text](target): the target is the address.
_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\((.*)\)", re.DOTALL)
# The http family as typed, misspelt, defanged by a mail filter or cut off at its start by a
# selection that began late, with whatever separator follows it: https:// http:// https:/
# https// https:/// htps:// ttps:// hxxps:// tps:// ps:// s:// ://. A cut-off form shorter
# than "tps" counts only with "://": "s:443" stays a host and its port. ASCII only: a
# full-width "ｈｔｔｐｓ" is a typo for the character check, not a scheme to repair.
_HTTP_SCHEME = re.compile(r"h?[tx]{1,3}ps?(?::/*|//+)|p?s?:/{2,3}", re.IGNORECASE | re.ASCII)
# Any other scheme, ftp:// ws:// file://. Only with "://": urlsplit reads the host of
# "cloud.example.test:8443" as a scheme.
_OTHER_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*://", re.IGNORECASE | re.ASCII)


def _character(ch: str) -> str:
    """A character as a refusal names it: 'с' (U+0441 CYRILLIC SMALL LETTER ES)."""
    name = unicodedata.name(ch, "")
    return f"{ch!r} (U+{ord(ch):04X}{' ' + name if name else ''})"


def _shown_address(entered: str) -> str:
    """The entered address without its query, fragment, user name and password - their
    full-width marks included - so that no line or error repeats a token or a password
    pasted with it. Invisible characters stay: repr() shows them."""
    cut = min([i for i in map(entered.find, "?#？＃﹖﹟") if i >= 0], default=len(entered))
    shown = entered[:cut]
    at = max(map(shown.rfind, "@＠﹫"))
    if at >= 0:
        start = max(shown.rfind("/", 0, at), shown.rfind("\\", 0, at)) + 1
        shown = shown[:start] + shown[at + 1:]
    return shown.strip()


def _split_schemes(text: str) -> tuple[list[str], str]:
    """(the http-family schemes at the start of text as typed, what follows them). A
    leading // counts as one: a protocol-relative address."""
    schemes = []
    while match := _HTTP_SCHEME.match(text):
        schemes.append(match.group(0))
        text = text[match.end():]
    if not schemes and text.startswith("//"):
        schemes.append("//")
        text = text.lstrip("/")
    return schemes, text


def _correct_address(value: str) -> tuple[str, list[str]]:
    """(https://host[:port], the changes made) for an entered address; ("", []) for an
    empty one. Raises _AddressRefused with the reason. The order is the contract's: copy
    artifacts, the scheme, then the host's characters."""
    changes: list[str] = []
    clean = _visible(value)
    if clean != value:
        changes.append("invisible characters copied with it dropped")
    value = clean.strip()
    if not value:
        return "", []
    while value:  # a Markdown link, or a pair around the whole value, maybe nested
        if link := _MARKDOWN_LINK.fullmatch(value):
            value = link.group(1).strip()
            changes.append("the link's target taken")
        elif len(value) > 1 and _ADDRESS_WRAPPERS.get(value[0]) == value[-1]:
            changes.append(f"the {value[0]} {value[-1]} around it removed")
            value = value[1:-1].strip()
        else:
            break
    if "\\" in value:
        value = value.replace("\\", "/")
        changes.append("backslashes turned into slashes")
    parts = value.split()
    if len(parts) > 1:
        # Two addresses: a second part that starts with a scheme and has a host after it,
        # or one that follows a part with no scheme. "https:// https://x" is one address.
        addresses, plain = 0, False
        for part in parts:
            schemes, rest = _split_schemes(part)
            if not (schemes or _OTHER_SCHEME.match(part)):
                plain = True
            elif rest or not schemes:
                addresses += 1
                if addresses > 1 or plain:
                    raise _AddressRefused("it holds two addresses - keep only the address of "
                                          "the Cloud your PAT belongs to")
        value = "".join(parts)
        changes.append("spaces and line breaks inside it removed")

    schemes, rest = _split_schemes(value)
    if not schemes:
        if other := _OTHER_SCHEME.match(value):
            raise _AddressRefused(f"it starts with {other.group(0)}, and the server talks to "
                                  "the Cloud over https:// only")
        changes.append("https:// added")
    elif schemes[0] == "//":
        changes.append("https: added")
    else:
        typed = schemes[0].lower()
        if typed == "http://":
            changes.append("http:// changed to https://")
        elif typed != "https://":
            changes.append(f"the scheme {schemes[0]!r} repaired to https://")
        if len(schemes) > 1:
            changes.append("the repeated scheme removed")
    http = bool(schemes) and schemes[0].lower() == "http://"

    # The API is at the root of the host: a path, query or fragment is dropped unread.
    cut = min([i for i in map(rest.find, "/?#") if i >= 0], default=len(rest))
    authority, tail = rest[:cut], rest[cut:]
    before_fragment = tail.partition("#")[0]
    path = before_fragment.partition("?")[0]
    dropped = [name for name, there in (("path", path not in ("", "/")),
                                        ("query", "?" in before_fragment),
                                        ("fragment", "#" in tail)) if there]
    if dropped:
        names = ", ".join(dropped[:-1]) + (" and " if len(dropped) > 1 else "") + dropped[-1]
        changes.append(f"the {names} dropped")
    if "@" in authority:
        authority = authority.rpartition("@")[2]
        changes.append("the user name and password dropped")

    # The character check, over the host and the port at once: a full-width "＠" is named
    # here, not read as a host "alice" with a port "secret＠...".
    for ch in authority:
        if not (ch.isascii() and (ch.isalnum() or ch in "-.:[]")):
            raise _AddressRefused(f"{_character(ch)} cannot be in a host name - retype it: "
                                  "a host has only the Latin letters a-z, the digits 0-9, "
                                  "'-' and '.'")
    if authority.startswith("["):  # an IPv6 literal
        end = authority.find("]")
        host, port = authority[1:end], authority[end + 2:]
        if end < 0 or authority[end + 1:end + 2] not in ("", ":"):
            raise _AddressRefused("the IPv6 address in it is not closed with ']'")
        for ch in host:
            if ch not in "0123456789abcdefABCDEF:.":
                raise _AddressRefused(f"{_character(ch)} cannot be in an IPv6 address")
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise _AddressRefused(f"[{host}] is not an IPv6 address") from None
        host = f"[{host.lower()}]"
    else:
        host, _, port = authority.partition(":")
        if host.endswith(".") and host.strip("."):
            host = host.rstrip(".")
            changes.append("the dot at its end removed")
        if not host:
            raise _AddressRefused("it has no host - enter the portal's address as your "
                                  "browser shows it")
        for ch in host:
            if not (ch.isascii() and (ch.isalnum() or ch in "-.")):
                raise _AddressRefused(f"{_character(ch)} cannot be in a host name - retype "
                                      "it: a host has only the Latin letters a-z, the digits "
                                      "0-9, '-' and '.'")
        host = host.lower()
        labels = host.split(".")
        if "" in labels:
            raise _AddressRefused(f"{host!r} has an empty part between two dots")
        if all(label.isdigit() for label in labels):
            try:
                ipaddress.IPv4Address(host)
            except ValueError:
                raise _AddressRefused(f"{host!r} is not an IP address") from None
        elif len(labels) == 1:
            raise _AddressRefused(f"{host!r} has no domain: copy the whole address from the "
                                  "browser")
    if port:
        for ch in port:
            if not "0" <= ch <= "9":  # the port itself is not shown: it may be a password
                raise _AddressRefused(f"the port has {_character(ch)} - a port is digits "
                                      "only")
        if len(port) > 5 or not 1 <= int(port) <= 65535:
            raise _AddressRefused(f"the port {port[:6] + ('…' if len(port) > 6 else '')} "
                                  "is not between 1 and 65535")
        port = str(int(port))
        if port == "443":
            port = ""
        elif port == "80" and http:
            port = ""
            changes.append("http's port 80 dropped with it")
    return f"https://{host}" + (f":{port}" if port else ""), changes


def _read_address(entered: str) -> _Address:
    """The Cloud's address to use, made from YB_CLOUD_BASE_URL as the person entered it.

    A person types the address in whatever shape the clipboard holds. The API is at the
    root of the host and the server talks https only, so the result is https://host[:port]:
    a copy artifact around a readable address is corrected and each change named (the
    startup line, _address_note); case, a trailing slash and port 443 are corrected without
    a word; a typo is refused with its reason - a host keeps only a-z, 0-9, '-' and '.', so
    a Cyrillic or full-width letter, a comma or a quote left unpaired is named. A host's own
    letters are never guessed at. Runs at import: never raises.
    """
    shown = _shown_address(entered)
    try:
        used, changes = _correct_address(entered)
    except _AddressRefused as exc:
        return _Address(shown, "", (), str(exc))
    except Exception as exc:  # noqa: BLE001 - the server must start whatever was entered
        return _Address(shown, "", (), f"it could not be read ({type(exc).__name__})")
    return _Address(shown, used, tuple(changes), "")


# The Cloud's address has no default: the Cloud a PAT belongs to differs per customer and
# per environment, and no address of ours is written in this repository. Without it every
# API tool fails naming the variable (_url), as it does without a PAT. BASE_URL, the
# startup line, the refusal in _url and the error notes all read ADDRESS.
ADDRESS = _read_address(os.environ.get("YB_CLOUD_BASE_URL", ""))
BASE_URL = ADDRESS.used
# Tokens are env-only by design — never hardcode a PAT here (it would be committed).
# See .env.example for every supported variable.
PAT_TOKEN = os.environ.get("YB_CLOUD_PAT_TOKEN", "")

# --- Permission testing, optional ---
# create_personal_access_token is offered to a client only with YB_CLOUD_PERMISSION_TESTS=1:
# it writes a working token to a file in plain text, and no tool revokes one. Nobody but a
# tester needs it - a user issues a PAT on the portal (get_faq("new_pat")).
PERMISSION_TESTS = os.environ.get("YB_CLOUD_PERMISSION_TESTS", "").strip() == "1"

# --- Read-only mode ---
# YB_CLOUD_READ_ONLY keeps every tool that can change the Cloud (annotations=_CLOUD_WRITE)
# unregistered: no client sees one, so neither the person nor text that reaches the model in a
# report (a counterparty's reject reason, a FIX Text tag) can have one called. The .mcpb
# form's checkbox passes "true" / "false". A value that is neither on nor off counts as on: a
# mistyped safety setting must not open the writes, and _startup_notes says so.
_READ_ONLY_OFF = {"", "0", "false", "no", "off"}
_READ_ONLY_ON = {"1", "true", "yes", "on"}
READ_ONLY_VALUE = os.environ.get("YB_CLOUD_READ_ONLY", "")
READ_ONLY = READ_ONLY_VALUE.strip().lower() not in _READ_ONLY_OFF
# Alternate PATs for permission tests, selected per call via the `as_role` argument of the LP
# and floating-leverage tools: "full" (default) -> PAT_TOKEN; "lp" / "me" -> PAT_TOKEN_LP /
# _ME, each with a narrower role. create_personal_access_token issues such a PAT to a local
# file. Unset unless you are running permission tests; `as_role` then fails with a clear error.
PAT_TOKEN_LP = os.environ.get("YB_CLOUD_PAT_TOKEN_LP", "")
PAT_TOKEN_ME = os.environ.get("YB_CLOUD_PAT_TOKEN_ME", "")

# The folder for files: a relative path given to a file tool (an export's save_to, an
# import's file_path, a backup_to ...) is taken inside it (_local_path). The .mcpb install
# form sets it, Downloads by default: Claude Desktop starts the server in the extension's
# own folder, which an update of the extension replaces. Unset - the stdio clients - a
# relative path stays relative to the working directory, as before.
FILES_DIR = os.environ.get("YB_CLOUD_FILES_DIR", "")
# Used when FILES_DIR is not an absolute path. Claude Desktop's form stores the field's
# default "${DOWNLOADS}" as typed (seen 2026-10-19), but expands "${DOWNLOADS}" in the
# manifest's env, so the .mcpb passes the real Downloads folder here.
FILES_DIR_DEFAULT = os.environ.get("YB_CLOUD_FILES_DIR_DEFAULT", "")

PAT_TOKENS = {"full": PAT_TOKEN, "lp": PAT_TOKEN_LP, "me": PAT_TOKEN_ME}
# Env var backing each role, for actionable error messages.
PAT_TOKEN_ENV_VARS = {
    "full": "YB_CLOUD_PAT_TOKEN",
    "lp": "YB_CLOUD_PAT_TOKEN_LP",
    "me": "YB_CLOUD_PAT_TOKEN_ME",
}

# --- PAT expiry ---
# An expired PAT is not answered 401 but 405 Method Not Allowed, which reads like an outage.
# The PAT is a JWT, so its `exp` claim can be read locally. Only `exp` is ever read; the
# token itself and its other claims are never printed, logged or returned.
_PAT_WARN_DAYS = 14
_AUTH_HINT_STATUSES = (401, 403, 405)

_NEW_PAT = 'install a new PAT: get_faq("new_pat") says how'

# The Cloud checks the permission first, then the component: a missing right is named in the
# body ("User doesn't have required permission 'X'"), and "No access" is about the component.
# Neither is a bad PAT: the Cloud read it to get this far.
_NO_ACCESS = ('the PAT works: "No access" = this component is outside the PAT\'s role, or '
              'belongs to another client - get_faq("empty_list") says what the user does')
_NO_PERMISSION = ("the PAT works, its role lacks the permission named here: a user who may "
                  "manage roles adds it on the role's page in the Cloud portal, and no new PAT "
                  "is needed")


def _utc(ts: int) -> str:
    """Epoch seconds as "YYYY-MM-DD HH:MM:SS UTC"."""
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _pat_exp(token: str) -> int | None:
    """The `exp` claim (epoch seconds) of a JWT, read without a signature check.

    None for anything that is not a JWT with a numeric, datable exp — a non-JWT PAT
    just skips the expiry checks. Never raises: it runs at startup and on error paths.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        exp = claims["exp"]
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return None
        _utc(int(exp))  # an exp no date can show (inf, year 10000+) counts as unreadable
        return int(exp)
    except Exception:  # noqa: BLE001 - a diagnostic must never break startup or a call
        return None


def _pat_expiry_warnings(now: float | None = None) -> list[str]:
    """One line per configured PAT whose exp has passed or falls within 14 days."""
    now = time.time() if now is None else now
    lines = []
    for role, token in PAT_TOKENS.items():
        exp = _pat_exp(token) if token else None
        if exp is None or exp - now > _PAT_WARN_DAYS * 86400:
            continue
        var = PAT_TOKEN_ENV_VARS[role]
        if exp <= now:
            lines.append(f"MCP-YBCloud WARNING: {var} expired at {_utc(exp)} - the Cloud "
                         "answers every POST with 405, not 401; install a new PAT.")
        else:
            lines.append(f"MCP-YBCloud WARNING: {var} expires at {_utc(exp)} "
                         f"(in {(exp - now) / 86400:.1f} days) - renew it before then.")
    return lines


_CHALLENGE_PART_RE = re.compile(r'\b(error|error_description)="([^"]*)"')


def _bearer_refusal(response: httpx.Response) -> str:
    """Why the Cloud refused the bearer token, read from its WWW-Authenticate challenge, or ""
    when it sent none. The Cloud's texts (measured 2026-10-30): no error = no token it could
    use; error="invalid_token" alone = not a token; error_description "The signature key was
    not found" = signed by another Cloud, or damaged; a description with "expired" = expired."""
    challenge = response.headers.get("www-authenticate", "")
    if not challenge:
        return ""
    parts = dict(_CHALLENGE_PART_RE.findall(challenge))
    description = parts.get("error_description", "")
    if "signature key was not found" in description.lower():
        return (f"the PAT was not issued by the Cloud at {BASE_URL}, or was damaged when "
                "copied - copy a PAT of this Cloud again, whole")
    if "expired" in description.lower():
        return f"the Cloud says the PAT expired ({description[:120]}) - {_NEW_PAT}"
    if description:
        return f"the Cloud says: {description[:200]}"
    if parts.get("error"):
        return "the Cloud could not read it as a token - copy the PAT again, whole"
    return "no usable token reached the Cloud - check that the PAT setting holds the whole token"


def _auth_hint(response: httpx.Response) -> str:
    """One-line hint for a 401/403/405: name an expired PAT, or say why the Cloud refused it.

    Judged by the exp of the token this request carried, so an as_role PAT is judged
    by its own expiry. A 401, or a 405 that redirects to the login page, is a refused token:
    its WWW-Authenticate says why (_bearer_refusal). "" for any other status. Never raises:
    it must not hide the error it annotates.
    """
    try:
        status = response.status_code
        if status not in _AUTH_HINT_STATUSES:
            return ""
        auth = response.request.headers.get("authorization", "")
        exp = _pat_exp(auth.removeprefix("Bearer ").strip())
        if exp is not None and exp <= time.time():
            return (f"the YB Cloud PAT expired at {_utc(exp)} - an invalid bearer token is "
                    "answered 405 (Allow: GET, redirect to /account/login), not 401; "
                    + _NEW_PAT)
        if status == 403 and "No access" in response.text:
            return _NO_ACCESS
        if status == 403 and "have required permission" in response.text:
            return _NO_PERMISSION
        seen = f"exp {_utc(exp)}, not passed" if exp is not None else "no exp readable"
        login = "/account/login" in response.headers.get("location", "")
        if login or status == 401:
            lead = (f"{status} redirects to /account/login, so the Cloud did not accept the "
                    f"PAT ({seen})" if login else f"the Cloud did not accept the PAT ({seen})")
            reason = _bearer_refusal(response)
            return f"{lead} - {reason or f'check it is valid and meant for {BASE_URL}'}"
        return f"{status} can also mean an invalid or expired PAT - check its exp ({seen})"
    except Exception:  # noqa: BLE001
        return ""


def _files_dir() -> str:
    """The folder for files: FILES_DIR, else FILES_DIR_DEFAULT - the first absolute one."""
    for folder in (FILES_DIR, FILES_DIR_DEFAULT):
        if folder and os.path.isabs(folder):
            return folder
    return ""


def _startup_notes() -> list[str]:
    """One line for an address the server refuses or has corrected (ADDRESS: the entered
    value, each change, the address used), and one when YB_CLOUD_FILES_DIR is set but no
    folder for files can be used. An address used as entered, or only cosmetically changed,
    says nothing."""
    lines = []
    if ADDRESS.refusal:
        lines.append(f"MCP-YBCloud WARNING: YB_CLOUD_BASE_URL is {ADDRESS.shown!r} and cannot "
                     f"be used: {ADDRESS.refusal}. Every call to the Cloud fails until it is "
                     "corrected.")
    elif ADDRESS.changes:
        lines.append(f"MCP-YBCloud: YB_CLOUD_BASE_URL is {ADDRESS.shown!r}: "
                     f"{'; '.join(ADDRESS.changes)}. The server uses {ADDRESS.used}.")
    if FILES_DIR and not _files_dir():
        lines.append(f"MCP-YBCloud WARNING: YB_CLOUD_FILES_DIR is not an absolute path "
                     f"({FILES_DIR!r}) - ignored; a relative file path is taken in {os.getcwd()}.")
    if READ_ONLY and READ_ONLY_VALUE.strip().lower() not in _READ_ONLY_ON:
        lines.append(f"MCP-YBCloud WARNING: YB_CLOUD_READ_ONLY is {READ_ONLY_VALUE!r}, which is "
                     "neither on (1, true, yes, on) nor off (0, false, no, off, empty) - taken "
                     "as on: the server is read-only.")
    if READ_ONLY:
        lines.append("MCP-YBCloud: read-only mode - no tool that changes the Cloud is offered.")
    return lines


def _warn_pat_expiry() -> None:
    """Print the startup warnings - the PAT expiry, the address, the folder for files - to
    stderr (stdout is the MCP stdio channel)."""
    try:
        for line in _pat_expiry_warnings() + _startup_notes():
            print(line, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - a diagnostic must never stop the server
        pass


# At import, not under __main__, so every launch path runs it: `python server.py`,
# `python -m server` and the `cloud-mcp` script entry (server:mcp.run) alike.
_warn_pat_expiry()

# The Cloud PAT API is this server's only transport: no database driver and no browser
# automation, so an address and a PAT are all it needs.

class _DedentingMCP(FastMCP):
    """FastMCP that registers each tool with its docstring dedented.

    The description a client reads is the tool's docstring. Before Python 3.13 a
    docstring keeps its source indentation, so every line after the first arrived
    four spaces in: the descriptions were 6 % longer, and the longest one was over the
    client's 2 048-character cut on 3.11 and 3.12 while it fitted on 3.13.
    inspect.cleandoc gives the same text on every version.
    """

    def tool(self, *args: Any, **kwargs: Any):
        # Called first: it is what refuses `@mcp.tool` written without parentheses.
        plain = super().tool(*args, **kwargs)
        if READ_ONLY and kwargs.get("annotations") is _CLOUD_WRITE:
            return lambda fn: fn  # read-only mode: the function stays, unregistered
        if len(args) > 2 or kwargs.get("description") is not None:
            return plain  # an explicit description is taken as given

        def register(fn):
            if not fn.__doc__:
                return plain(fn)
            dedented = inspect.cleandoc(fn.__doc__)
            return FastMCP.tool(self, *args, **{**kwargs, "description": dedented})(fn)

        return register


# What a client is told once, when it connects (InitializeResult.instructions).
#   - A client that shows it to the model may cut it (Claude Code: at 2 048 characters)
#     and may load the tools' descriptions only later, on demand. So this text says what
#     the server is for and when to call get_recipe and get_faq, and says it early.
#   - Some clients do not pass it to the model at all. Nothing may rely on this text
#     alone: the same hint is in the docstrings of get_recipe and get_faq, of the tools
#     a recipe starts from, and of the tools whose result an FAQ entry explains.
#   - Claude Desktop's chat is one of them, and it shows the model only each tool's name
#     and the first line of its description, cut to 79 characters, until it loads the
#     tool. So a docstring's first line is one sentence of at most 79 characters with no
#     endpoint, any pointer in it whole; the first lines of get_recipe and get_faq say
#     when to call them; and a list that comes back empty names its FAQ entry in the
#     result (_FAQ_HINTS). tests/test_first_lines.py.
_SERVER_INSTRUCTIONS = (
    "YourBourse Cloud: configure and monitor MT4 bridges and MT5 gateways, liquidity "
    "providers and liquidity pools, core symbols, FIX sessions, floating leverage and the "
    "MT5 Coverage plugin; read the trade, order, FIX-message, tick and MiFIR reports. The "
    "EMIR report has no tool here yet: it is the portal page /report/emir.\n"
    "\n"
    "Before a task that takes more than one tool call - a symbol that must be quoted in "
    "MT5, for instance - call get_recipe() first. It lists the scenarios this server knows "
    "and returns for each one the steps in order, the tool for every step, how to see that "
    "the step worked, and what cannot be done through this server. Do the steps in the "
    "order given. Where a recipe says a step is not available here, tell the user; do not "
    "look for another way.\n"
    "\n"
    "A list that comes back empty, or a component missing from one, is usually the PAT's "
    "role: call get_faq(\"empty_list\") before looking further."
)
# Read-only mode: said first, so a client that cuts the text keeps it.
_READ_ONLY_INSTRUCTIONS = (
    "READ-ONLY MODE: this server offers no tool that changes the Cloud. When the user asks "
    "for a change, say that the connector is set to read-only, and that the change can be "
    "made in the Cloud portal, or here once read-only mode is turned off in the connector's "
    "settings. A recipe's steps that change something are not available in this mode.\n"
    "\n"
)
if READ_ONLY:
    _SERVER_INSTRUCTIONS = _READ_ONLY_INSTRUCTIONS + _SERVER_INSTRUCTIONS

mcp = _DedentingMCP(
    "MCP-YBCloud",
    instructions=_SERVER_INSTRUCTIONS,
)


class _NoQueryInLog(logging.Filter):
    """Drop the query string from the addresses httpx logs at INFO, one line per request.

    An export's answer is a signed download link whose query carries the signature
    (`sig=`): logged whole, anyone with the log could fetch the file for an hour. The
    method, host and path stay, so the log still shows which requests were sent.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_without_query(a) for a in record.args)
        return True


def _without_query(value: Any) -> Any:
    if isinstance(value, httpx.URL):
        value = str(value)
    if isinstance(value, str) and "://" in value and "?" in value:
        return value.split("?", 1)[0] + "?<query removed>"
    return value


logging.getLogger("httpx").addFilter(_NoQueryInLog())


def _write_secret_json(path: str, data: Any, indent: int | None = 2) -> None:
    """Write JSON that holds a secret to a file only its owner can read (0600 on POSIX).

    os.open's mode applies only when the file is created, so a file that already exists
    with a wider mode is narrowed with fchmod before anything is written. Windows has no
    POSIX modes: there the file inherits its folder's permissions.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        json.dump(data, fh, indent=indent)


def _own_version() -> str | None:
    """The version in the pyproject.toml beside this file, in a clone and in the .mcpb
    alike; None when there is none to read."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "pyproject.toml"),
                  "rb") as fh:
            return str(tomllib.load(fh)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return None


# What a client reads as serverInfo.version. FastMCP takes no version of its own, and the
# library's goes out in its place when none is set.
mcp._mcp_server.version = _own_version()


def _permission_test_tool(**kwargs: Any):
    """mcp.tool(...) when PERMISSION_TESTS is on; otherwise the function stays unregistered,
    and no client sees it."""
    return mcp.tool(**kwargs) if PERMISSION_TESTS else (lambda fn: fn)

# What every tool tells a client about itself beside its description: a title and what it
# can change (MCP tool annotations). A client lists the tools and sets their approval by
# these, so each constant says the most its tools can do:
#   _READ_ONLY   - changes nothing, in the Cloud or on the person's disk.
#   _CLOUD_WRITE - can change something in the Cloud; a staged edit and a tool whose
#                  default is a dry run count.
#   _FILE_WRITE  - leaves the Cloud as it is and writes a file on the person's disk. The
#                  file replaces one of the same name, so the write is not additive only.
# The title is the label a person reads in the client's list of tools and in its approval
# prompt: "<Area>: <what the tool does>". docs/CONTRIBUTING.md, "Adding a tool";
# tests/test_tool_annotations.py.
_READ_ONLY = ToolAnnotations(readOnlyHint=True)
_CLOUD_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)
_FILE_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True)


# --- HTTP Client (Bearer token auth) ---

def _url(path: str) -> str:
    """BASE_URL + path. Raises, naming YB_CLOUD_BASE_URL, when no address is set, and
    naming the entered address and the reason when _read_address refused it."""
    if BASE_URL:
        return f"{BASE_URL}{path}"
    if ADDRESS.refusal:
        raise RuntimeError(
            f"The YB Cloud address {ADDRESS.shown!r} cannot be used - nothing was sent: "
            f"{ADDRESS.refusal}. Set YB_CLOUD_BASE_URL (in Claude Desktop: the extension's "
            "'Your Bourse Cloud address' field) to the portal's address as your browser "
            "shows it, e.g. https://<your-cloud-host>, then restart the server."
        )
    raise RuntimeError(
        "No YB Cloud address configured - nothing was sent. Set the YB_CLOUD_BASE_URL "
        "environment variable (in your MCP client's `env` block or your shell) to the "
        "address of the Cloud your PAT belongs to, e.g. https://<your-cloud-host>, then "
        "restart the server."
    )


def _address_note() -> str:
    """The address a call went to and, when the server corrected it, the value entered and
    each change: for an error the address may explain - no answer, or a web page instead of
    the API's JSON. The entered value as _shown_address shows it."""
    note = f"address used: {BASE_URL}"
    if BASE_URL == ADDRESS.used and ADDRESS.changes:
        note += (f", made from YB_CLOUD_BASE_URL {ADDRESS.shown!r}: "
                 f"{'; '.join(ADDRESS.changes)}")
    return note


@contextlib.asynccontextmanager
async def _cloud_client(timeout: float):
    """httpx.AsyncClient for a call to the Cloud. A transport error - DNS, connect, TLS,
    timeout - comes out as an exception of the same class with _address_note in its
    message, so the tools' `except httpx.TransportError` handlers still catch it."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            yield client
    except httpx.TransportError as exc:
        try:
            request = exc.request
        except RuntimeError:  # httpx raises it when the request was never set
            request = None
        raise type(exc)(f"{str(exc) or type(exc).__name__} - {_address_note()}",
                        request=request) from exc


def _is_web_page(response: httpx.Response) -> bool:
    """True for an answer whose body is an HTML page, not the API's JSON. Never raises."""
    try:
        head = response.text.lstrip()[:15].lower()
        return ("text/html" in response.headers.get("content-type", "")
                or head.startswith(("<!doctype html", "<html")))
    except Exception:  # noqa: BLE001 - it only adds a note to an error
        return False


_WINDOWS = os.name == "nt"


def _inside(path: str, folder: str) -> bool:
    """Whether path is the folder or lies in it, after "..", links and junctions are resolved
    and, on Windows, letter case is ignored. A path on another drive or share is not."""
    real = os.path.normcase(os.path.realpath(path))
    root = os.path.normcase(os.path.realpath(folder))
    try:
        return os.path.commonpath([real, root]) == root
    except ValueError:  # another drive, or a share beside a drive letter
        return False


def _local_path(path: str) -> str:
    """A file tool's path argument as the path to use: a relative one inside the folder for
    files (_files_dir).

    With a folder for files, every path must lie in it - a relative one is taken there, an
    absolute one ("~/" is the home folder) must point into it - and any other is refused
    before anything is read, written or sent: a file the server may write or upload is one
    the person put in that folder, whoever asked for the call. Without a folder (the stdio
    clients) a path is used as given. The tools call it first, so their checks, writes and
    answers (savedTo, path) all see the same path.

    On Windows a path that starts with a slash and has no drive ("/home/claude/a.xlsx") is
    refused: it is the path of another computer - the sandbox a chat runs its own code in -
    and Windows would take it as a folder at the root of the current drive, so the file would
    be written where nobody looks for it.
    """
    folder = _files_dir()
    if path and path[0] == "~" and path[1:2] in ("/", "\\"):
        path = os.path.expanduser(path)
    if path and _WINDOWS and not os.path.splitdrive(path)[0] and path[0] in "/\\":
        raise ValueError(
            f"{path!r} is not a path on this computer - it has no drive letter, and nothing was "
            "sent. This server runs on the user's Windows computer, not in the chat's sandbox: "
            "give a bare file name (it lands in "
            + (f"{folder})" if folder else
               "the folder the server runs in) or a full path such as C:\\Reports\\a.xlsx"))
    if not path or not folder:
        return path
    full = path if os.path.isabs(path) else os.path.join(folder, path)
    if not _inside(full, folder):
        raise ValueError(
            f"{path!r} is outside the folder for files ({folder}) - nothing was read, written or "
            "sent. This connector works only with files in that folder: give a file name, or a "
            "path inside it. The person can choose another folder in the connector's settings "
            "(Claude Desktop: 'Folder for files'; elsewhere YB_CLOUD_FILES_DIR).")
    return full


def _get_headers(as_role: str = "full") -> dict[str, str]:
    # An unknown role must not fall back to the main PAT: a permission test run as
    # as_role="ME" would then carry the full token and really stop the LP.
    if as_role not in PAT_TOKENS:
        raise RuntimeError(
            f"Unknown as_role '{as_role}' - nothing was sent. Use 'full' (the default), "
            "or 'lp' / 'me' for the optional permission-test PATs."
        )
    token = PAT_TOKENS[as_role]
    if not token:
        env_var = PAT_TOKEN_ENV_VARS.get(as_role, "YB_CLOUD_PAT_TOKEN")
        raise RuntimeError(
            f"No PAT token configured for role '{as_role}'. Set {env_var} ("
            + ("in Claude Desktop: the extension's 'Personal access token' field; elsewhere: "
               if as_role == "full" else "")
            + "in your MCP client's `env` block or your shell) to a PAT valid for "
            f"{BASE_URL or 'your Cloud (YB_CLOUD_BASE_URL)'}, then restart the server. How to "
            "issue one: get_faq(\"new_pat\")."
        )
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


# --- What an empty 404 / 405 means ---
# The Cloud can answer a POST with 405 (Allow: GET, empty body) for a route the build does not
# have (C1), for a PAT that is no longer valid (C3) and over the rate limit (C6), and with a
# redirect to the login page for a token it refused (C2). _error_hint tells them apart, in
# this order:
#   - Retry-After, or 429: the rate limit.
#   - 401, or a 405 that redirects to /account/login: the token (_auth_hint).
#   - 404 / 405, empty, no login redirect, under an API prefix: C1 or C3, which answer
#     alike. The Cloud's public API spec decides (_route_listed): a route it does not list
#     is C1, a listed one C3. Without the spec, one read every build has (_PROBE_PATH),
#     sent with the same token, decides; when that fails too, both causes are named.
# On a Cloud that answers 404, 401 and 429 the signatures stop matching by themselves.

# A read every Cloud build has: the probe of a token when the spec cannot decide.
_PROBE_PATH = "/api/v1/config/bridge/all"
# One probe per token per minute: a tool that makes several calls probes once.
_PROBE_TTL = 60.0
_probe_cache: dict[str, tuple[float, str, str]] = {}

# What the caller can use on a Cloud build without the route; the C1 hint names it.
_ROUTE_INSTEAD: dict[tuple[str, str], str] = {
    ("POST", "/api/v1/config/fix-session-set/all"):
        "a set id is `fixSessionId` of get_fix_session_details(fix_server_id), one call per "
        "FIX server (`takerId` of get_fix_sessions_by_taker)",
    ("POST", "/api/v2/config/fix-session/hedging"):
        "get_fix_session_hedging reads the session through v1 (numeric logins only)",
    # The two lists of Cloud 26.11.1 (the older builds have the first as a 501 stub).
    ("POST", "/api/v1/config/matching-engine/all"):
        "the engine and pool ids are in get_bridge_configuration(bridge_id, shape=\"full\", "
        "verbose=True, take=1) -> refs.liquidityPools",
    ("POST", "/api/v1/config/liquidity-provider/all"):
        "the LP ids are in get_fix_sessions_by_maker -> refs.makers[].componentId (only "
        "LPs that have a FIX session)",
    # The LP create, edit and symbol-list routes (in no Cloud release up to v26.12.3).
    ("POST", "/api/v1/config/liquidity-provider"):
        "there an LP connector is created on the Cloud portal",
    ("PUT", "/api/v1/config/liquidity-provider"):
        "there an LP's name and LEI are changed on the Cloud portal",
    ("PUT", "/api/v1/config/liquidity-provider/symbols"):
        "there update_lp_symbols changes a symbol's LP-side name, markup and price filter, "
        "and a symbol is taken out of an LP's list on the Cloud portal (the LP's Symbols "
        "page)",
}


async def _probe_token(request: httpx.Request) -> tuple[str, str]:
    """("accepted" | "refused" | "unknown", what was seen) for the token `request` carried,
    from one POST of _PROBE_PATH with it. A refusal is the C1 / C3 signature, a 401 or a
    login redirect; 2xx and 403 (a permission, so the token was read) are acceptance."""
    auth = request.headers.get("authorization", "")
    hit = _probe_cache.get(auth)
    if hit and time.monotonic() - hit[0] < _PROBE_TTL:
        return hit[1], hit[2]
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(_url(_PROBE_PATH), json={}, headers={
                "Content-Type": "application/json", "Authorization": auth})
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not hide the error it explains
        return "unknown", f"the test read failed ({type(exc).__name__})"
    status = resp.status_code
    if resp.is_success or status == 403:
        verdict = "accepted", f"the same PAT reads POST {_PROBE_PATH} (HTTP {status})"
    elif status == 401 or (status == 405 and not resp.content.strip()
                           and "retry-after" not in resp.headers):
        verdict = "refused", f"POST {_PROBE_PATH} with the same PAT was refused the same way"
    else:
        return "unknown", f"the test read answered HTTP {status}"
    _probe_cache[auth] = (time.monotonic(), *verdict)
    return verdict


async def _missing_route_or_pat(response: httpx.Response) -> str:
    """The hint for the C1 / C3 signature: this Cloud build has no such route, or the Cloud
    did not accept the PAT. The spec decides; without it, the probe; else both are named."""
    request = response.request
    method, path = request.method.upper(), request.url.path
    route = f"{method} {path}"
    exists, how = None, ""
    if (method, path) not in _SPEC_UNLISTED:
        try:
            exists = await _route_listed(method, path)
            how = (f"this Cloud's API spec lists {route}" if exists
                   else "this Cloud's API spec does not list the route")
        except Exception as exc:  # noqa: BLE001
            how = f"its API spec could not be read ({type(exc).__name__})"
    if exists is None:
        verdict, seen = await _probe_token(request)
        how = f"{how}; {seen}" if how else seen
        if verdict == "unknown":
            return (f"either this Cloud build has no {route} (it is older than this tool), or "
                    "the Cloud did not accept the PAT (revoked, or issued by another Cloud) - "
                    f"they answer alike and could not be told apart: {how}. If get_bridges "
                    "works, the route is missing; if it fails the same way, "
                    + _NEW_PAT)
        exists = verdict == "refused"
    if exists:
        return ("the Cloud did not accept the PAT: it was revoked, expired in the Cloud's own "
                f"records, or was issued by another Cloud - {_NEW_PAT} ({how})")
    instead = _ROUTE_INSTEAD.get((method, path))
    return (f"this Cloud build has no {route} - it is older than this tool ({how})"
            + (f"; {instead}" if instead else ""))


async def _error_hint(response: httpx.Response) -> str:
    """The hint for an error answer of the Cloud, or "". See the WORKAROUND note above for
    the order. Never raises: it must not hide the error it annotates."""
    try:
        status = response.status_code
        empty = not response.content.strip()
        retry = response.headers.get("retry-after")
        if status == 429 or (status == 405 and empty and retry):
            wait = f"wait {retry} s" if retry else "wait a minute"
            return (f"the Cloud rate-limited this call (its 429 arrives as {status}): {wait}. "
                    "A read may be repeated once after that; a write is not repeated before "
                    "its result is read back")
        location = response.headers.get("location", "")
        if (status in (301, 308) and response.request.url.scheme == "http"
                and location.startswith("https://")):
            origin = "https://" + httpx.URL(location).netloc.decode()
            return (f"the Cloud answers only at https:// - set the Cloud address to {origin} "
                    "(YB_CLOUD_BASE_URL) and restart the server")
        if (status in (404, 405) and empty and "/account/login" not in location
                and _spec_of(response.request.url.path)):
            return await _missing_route_or_pat(response)
        if status == 501:
            request = response.request
            instead = _ROUTE_INSTEAD.get((request.method.upper(), request.url.path))
            return (f"this Cloud build has {request.method.upper()} {request.url.path} only "
                    "as a placeholder (501 Not Implemented): a newer Cloud build implements "
                    "it" + (f"; {instead}" if instead else ""))
        return _auth_hint(response)
    except Exception:  # noqa: BLE001
        return ""


async def _raise_for_status(response: httpx.Response) -> None:
    """raise_for_status(), but keep the Cloud's error body in the message.

    httpx's own message carries only the status and URL. The Cloud puts the reason in
    the body — a 403 "User doesn't have required permission 'X'" (a missing permission)
    reads differently from a 403 "No access" (the component, not the right), and a 400 names the
    field it rejected — so a bare status cannot be acted on. An answer the Cloud sends
    without a reason gets one as a hint (_error_hint): its empty 405 can be a route this
    build lacks, a PAT it refused or revoked, or the rate limit. A web page gets the
    address it came from (_address_note) - another site, or the Cloud's own error page for
    a route it does not have.
    Still raises httpx.HTTPStatusError, so callers that catch it keep working.
    """
    if response.is_success:
        return
    detail = response.text.strip()
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            parts = [str(parsed[k]) for k in ("title", "detail", "message", "error")
                     if parsed.get(k)]
            if parsed.get("errors"):
                parts.append(json.dumps(parsed["errors"], separators=(",", ":")))
            detail = " | ".join(parts) or detail
    except ValueError:
        pass
    request = response.request
    hint = await _error_hint(response)
    note = f"a web page answered - {_address_note()}" if _is_web_page(response) else ""
    raise httpx.HTTPStatusError(
        f"{response.status_code} {response.reason_phrase} for {request.method} "
        f"{request.url.path}: {detail[:800] or '(empty body)'}"
        + (f" | hint: {hint}" if hint else "") + (f" | note: {note}" if note else ""),
        request=request, response=response,
    )


async def _status_result(resp: httpx.Response, text_limit: int | None = None) -> dict[str, Any]:
    """{httpStatus, ok, body?, hint?, note?} for the helpers that return an error, not
    raise it.

    body is the parsed JSON, else the text (cut to text_limit); hint is _error_hint's; note
    names the address when an error came as a web page (_raise_for_status).
    """
    out: dict[str, Any] = {"httpStatus": resp.status_code, "ok": resp.is_success}
    if resp.content:
        try:
            out["body"] = resp.json()
        except ValueError:
            out["body"] = resp.text[:text_limit]
    hint = await _error_hint(resp) if not resp.is_success else ""
    if hint:
        out["hint"] = hint
    if not resp.is_success and _is_web_page(resp):
        out["note"] = f"a web page answered - {_address_note()}"
    return out


async def _post(path: str, body: dict[str, Any] | None = None,
                timeout: float = 30.0) -> dict[str, Any]:
    """Make a POST request to the YourBourse Cloud API."""
    url = _url(path)
    async with _cloud_client(timeout) as client:
        response = await client.post(url, headers=_get_headers(), json=body or {})
        await _raise_for_status(response)
        return response.json()


async def _post_status(path: str, body: dict[str, Any] | None = None,
                       as_role: str = "full") -> dict[str, Any]:
    """POST that returns HTTP status + parsed body and does NOT raise on 4xx/5xx.

    Needed for endpoints that (a) return 202 Accepted with an EMPTY body on
    success (plain _post's response.json() would raise) and (b) whose 400/403/401
    error bodies must be surfaced to the caller rather than turned into an
    exception — e.g. the LP start/stop/restart validation & access-control tests.

    Returns {httpStatus, ok, body?, hint?} where ok = 2xx (hint: see _auth_hint).
    """
    url = _url(path)
    async with _cloud_client(30.0) as client:
        resp = await client.post(url, headers=_get_headers(as_role), json=body or {})
        return await _status_result(resp)


async def _delete_status(path: str, body: dict[str, Any] | None = None,
                         as_role: str = "full") -> dict[str, Any]:
    """DELETE that returns HTTP status + parsed body and does NOT raise on 4xx/5xx.

    Mirror of _post_status for endpoints (e.g. fix-session/parameter delete) that
    may return an empty 200/202 body on success and whose 400/404 error bodies we
    want to surface rather than raise. Returns {httpStatus, ok, body?, hint?}.
    """
    url = _url(path)
    async with _cloud_client(30.0) as client:
        resp = await client.request("DELETE", url, headers=_get_headers(as_role), json=body or {})
        return await _status_result(resp)


async def _put_status(path: str, body: dict[str, Any] | None = None,
                      as_role: str = "full", timeout: float = 30.0) -> dict[str, Any]:
    """PUT that returns HTTP status + parsed body and does NOT raise on 4xx/5xx.

    Mirror of _post_status for write endpoints (e.g. fix-session/hedging) that answer 202 with
    an empty body on success and whose 400/500 bodies are the result of a negative test.
    Returns {httpStatus, ok, body?, hint?}.
    """
    url = _url(path)
    async with _cloud_client(timeout) as client:
        resp = await client.put(url, headers=_get_headers(as_role), json=body)
        return await _status_result(resp, text_limit=2000)


async def _put(path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Make a PUT request to the YourBourse Cloud API.

    Some endpoints (e.g. bridge/hedging) return 202 Accepted with an EMPTY body;
    response.json() would raise on that, so treat an empty body as success.
    """
    url = _url(path)
    async with _cloud_client(30.0) as client:
        response = await client.put(url, headers=_get_headers(), json=body or {})
        await _raise_for_status(response)
        if not response.content:
            return {"status": response.status_code, "ok": True}
        try:
            return response.json()
        except ValueError:
            return {"status": response.status_code, "raw": response.text}


async def _delete(path: str, body: dict[str, Any] | None = None,
                  timeout: float = 30.0, as_role: str = "full") -> dict[str, Any]:
    """Make a DELETE request to the YourBourse Cloud API. No body when body is None: a
    route that takes its id in the path takes none."""
    url = _url(path)
    async with _cloud_client(timeout) as client:
        response = await client.request("DELETE", url, headers=_get_headers(as_role),
                                        json=body if body is not None else None)
        await _raise_for_status(response)
        return response.json()


async def _get_json(path: str, auth: bool = True) -> dict[str, Any]:
    """GET a JSON document from the Cloud.

    Almost every Cloud config endpoint is POST-based, so this exists mainly for the
    OpenAPI specs at /api/v2.0/*.json, which are plain GETs. Kept separate from the
    POST helpers rather than generalising them, because those carry a JSON body and
    this must not. auth=False sends no PAT: the specs are public (measured 2026-10-30),
    and a PAT the Cloud refused must not keep the error classifier from reading them.
    """
    url = _url(path)
    async with _cloud_client(60.0) as client:
        response = await client.get(url, headers=_get_headers() if auth else {})
        await _raise_for_status(response)
        return response.json()


# XLSX MIME type, as the browser sends it on the Cloud UI's own import requests.
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _check_target(path: str, overwrite: bool) -> None:
    """Refuse a file the server would write over, before anything is sent.

    A folder is never a target. An existing file is replaced only with overwrite=True;
    on Windows `A.xlsx` and `a.xlsx` are one file, so the second is refused too. Empty =
    no file asked for.
    """
    if not path:
        return
    if os.path.isdir(path):
        raise ValueError(f"{path!r} is a folder, not a file - nothing was read, written "
                         "or sent. Give a file name.")
    if os.path.exists(path) and not overwrite:
        raise ValueError(f"{path!r} already exists - nothing was read, written or sent. "
                         "Choose another name, or pass overwrite=True to replace it.")


def _save_book(workbook: Any, path: str) -> None:
    """Save a workbook the server built, every cell as the value it was given.

    openpyxl stores a string that starts with "=" as a formula: Excel would run it
    (=HYPERLINK, =WEBSERVICE ...) and the Cloud's import would read a formula with no
    value. The server never means a formula, so such cells are stored as text, verbatim.
    """
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    workbook.save(path)


# An export is far below this; a link that streams more is refused.
_DOWNLOAD_LIMIT = 50 * 1024 * 1024
_DOWNLOAD_REDIRECTS = 5


def _download_refusal(url: str) -> str | None:
    """Why a signed link may not be fetched, or None: only https, never a local address."""
    try:
        parsed = httpx.URL(url)
    except Exception:  # noqa: BLE001 - any unparsable link is refused
        return "the link is not a valid address"
    if parsed.scheme != "https":
        return f"the link is not https ({parsed.scheme or 'no scheme'})"
    host = (parsed.host or "").strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return "the link points to this computer"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
        return "the link points to a local or private address"
    return None


async def _post_file(path: str, file_path: str, fields: dict[str, Any],
                     field_name: str = "file", timeout: float = 60.0,
                     as_role: str = "full") -> dict[str, Any]:
    """POST a file as multipart/form-data. For the Cloud's Excel *import* endpoints.

    The import endpoints (floating-leverage, global-filter, LP maker params, ...) do
    NOT take JSON: they take the same .xlsx the matching /export endpoint produces,
    uploaded as multipart. `_post` cannot express that — it always sends `json=`.

    Do NOT reuse `_get_headers()` verbatim here: it pins Content-Type to
    application/json, which would override the multipart boundary httpx generates and
    the server would fail to parse a body it otherwise accepts.

    Args:
        path: API path, e.g. "/api/v1/config/floating-leverage/import"
        file_path: local .xlsx to upload
        fields: extra form fields sent alongside the file (componentId, serverType, ...)
        field_name: the file's form-field name
        timeout: seconds to wait for the answer
        as_role: which PAT to send (see _get_headers)

    Returns {httpStatus, ok, body?, hint?} rather than raising, because a rejected
    import answers with a 400 whose body names the offending row — the useful part.
    """
    import pathlib

    src = pathlib.Path(file_path)
    if not src.is_file():
        raise FileNotFoundError(f"No such file to import: {file_path}")
    # Every import endpoint takes an .xlsx. Checked here, whatever a tool's
    # skip_local_check says: that switch skips the content checks, never this one.
    if src.suffix.lower() != ".xlsx":
        raise ValueError(f"{file_path!r} is not an .xlsx file - nothing was sent. The "
                         "Cloud's imports take the .xlsx its exports produce.")
    content = src.read_bytes()
    if not content.startswith(b"PK\x03\x04"):
        raise ValueError(f"{file_path!r} is not an Excel workbook (an .xlsx is a ZIP file "
                         "and this one is not) - nothing was sent.")

    url = _url(path)
    headers = {k: v for k, v in _get_headers(as_role).items() if k.lower() != "content-type"}
    files = {field_name: (src.name, content, _XLSX_MIME)}
    data = {k: str(v) for k, v in fields.items()}

    async with _cloud_client(timeout) as client:
        resp = await client.post(url, headers=headers, files=files, data=data)
        return await _status_result(resp, text_limit=2000)


async def _save_signed_url(result: Any, save_to: str) -> Any:
    """Download an export's `signedUrl` to save_to. For the Cloud's Excel *export* endpoints.

    They answer {originalFileName, contentType, signedUrl}, not the file. Returns the
    result plus savedTo / savedBytes (and createdFolder when save_to's folder had to be
    made) WITHOUT the signedUrl: the file is saved, and the link would only carry its
    signature into the chat. On a failed download or write: saveError, and the signedUrl
    stays, so the person can still fetch the file. Unchanged when save_to is empty or
    there is no signedUrl.
    """
    if not (save_to and isinstance(result, dict) and result.get("signedUrl")):
        return result
    url = result["signedUrl"]
    content = b""
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
        for _ in range(_DOWNLOAD_REDIRECTS + 1):
            refusal = _download_refusal(url)
            if refusal:
                return dict(result, saveError=f"download refused: {refusal}")
            async with client.stream("GET", url) as resp:
                if resp.is_redirect and resp.headers.get("location"):
                    url = str(resp.url.join(resp.headers["location"]))
                    continue
                if not resp.is_success:
                    return dict(result, saveError=f"download failed: HTTP {resp.status_code}")
                declared = resp.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > _DOWNLOAD_LIMIT:
                    return dict(result, saveError="download refused: the file is larger than "
                                f"{_DOWNLOAD_LIMIT // (1024 * 1024)} MB")
                chunks = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > _DOWNLOAD_LIMIT:
                        return dict(result, saveError="download refused: the file is larger "
                                    f"than {_DOWNLOAD_LIMIT // (1024 * 1024)} MB")
                    chunks.append(chunk)
                content = b"".join(chunks)
                break
        else:
            return dict(result, saveError="download refused: too many redirects")
    folder = os.path.dirname(os.path.abspath(save_to))
    created = not os.path.isdir(folder)
    try:
        os.makedirs(folder, exist_ok=True)
        with open(save_to, "wb") as fh:
            fh.write(content)
    except OSError as exc:
        return dict(result, saveError=f"could not write {save_to}: {exc}")
    out = dict(result, savedTo=save_to, savedBytes=len(content))
    out.pop("signedUrl", None)
    if created:
        out["createdFolder"] = folder
    return out


# Heavy, mostly-static arrays that bloat bridge-config / save responses by ~4k tokens
# but are almost never needed when reading or changing markup/spread parameters.
_HEAVY_CONFIG_KEYS = ("symbols", "matchingEngines", "matchingEngineOverrides",
                      "liquidityPools", "refs")


def _compact_config(result: Any, verbose: bool) -> Any:
    """Strip bulky static arrays from a bridge-configuration-shaped response.

    When verbose=False (default), removes the symbol catalogue, matching-engine
    lists, liquidity pools and the refs/columns metadata block at both the top
    level and inside a nested 'configuration' object. The meaningful parts
    (defaults, profile, items, symbolParameters, symbolParameterOverrides,
    defaultParameters, metaData) are preserved. Pass verbose=True for the raw
    full payload.
    """
    if verbose or not isinstance(result, dict):
        return result
    trimmed = dict(result)
    for key in _HEAVY_CONFIG_KEYS:
        trimmed.pop(key, None)
    if isinstance(trimmed.get("profile"), dict):
        trimmed["profile"] = {k: v for k, v in trimmed["profile"].items() if k not in _HEAVY_CONFIG_KEYS}
    if isinstance(trimmed.get("configuration"), dict):
        trimmed["configuration"] = {k: v for k, v in trimmed["configuration"].items()
                                    if k not in _HEAVY_CONFIG_KEYS}
    return trimmed


def _is_empty_value(value: Any) -> bool:
    """None, "", [] or {} — or a dict/list made only of such values (an unset CustomType)."""
    if value is None or value == "" or value == [] or value == {}:
        return True
    if isinstance(value, dict):
        return all(_is_empty_value(v) for v in value.values())
    if isinstance(value, list):
        return all(_is_empty_value(v) for v in value)
    return False


def _is_bridge_param(obj: Any) -> bool:
    """A bridge parameter is a dict carrying valueType + value (+ isDefault etc.)."""
    return isinstance(obj, dict) and "valueType" in obj and "value" in obj


# The one parameter whose stringValue is a display name and not a rendering of its own
# value: the pool is a reference ({matchingEngineId, liquidityPoolId, baseStreamId}) and the
# Cloud writes the pool's name beside it. Every other CustomType carries its whole content in
# `value`, and its stringValue is that content as text - adding it under a key called `name`
# made a parameter read differently through two tools of this server.
_PARAM_WITH_DISPLAY_NAME = "virtualLiquidityPool"


def _bridge_param_value(key: str, param: dict[str, Any]) -> Any:
    """The value a caller needs. The pool reference also keeps its display name."""
    value = param.get("value")
    if key == _PARAM_WITH_DISPLAY_NAME and param.get("stringValue") and isinstance(value, dict):
        return {"name": param["stringValue"], **value}
    return value


def _shape_bridge_row(row: dict[str, Any], shape: str, wanted: set[str] | None) -> dict[str, Any]:
    """Collapse one configuration row (`defaults` or an `items[]` entry).

    Each parameter arrives as a ~10-field object; this keeps its value only, and
    reports the parameters that are not at their default in `nonDefault`, unsaved
    ones in `unsaved` and invalid ones in `errors`. shape="summary" keeps only the
    non-default parameters. `wanted` (lowercased JSON keys or API type names)
    narrows the parameters to the named ones.
    """
    out: dict[str, Any] = {}
    non_default: list[str] = []
    unsaved: list[str] = []
    errors: dict[str, Any] = {}
    for key, val in row.items():
        if _is_bridge_param(val):
            if not val.get("isDefault", True):
                non_default.append(key)
            if val.get("isUnsaved"):
                unsaved.append(key)
            if val.get("hasErrors"):
                errors[key] = val.get("errors")
            if wanted is not None and key.lower() not in wanted \
                    and str(val.get("type", "")).lower() not in wanted:
                continue
            if wanted is None and val.get("isDefault", True) \
                    and (shape == "summary" or _is_empty_value(val.get("value"))):
                continue
            out[key] = _bridge_param_value(key, val)
        elif key == "customParameters":
            if val and wanted is None:
                out[key] = {c.get("name"): c.get("value") for c in val if isinstance(c, dict)}
        elif val is not None:
            out[key] = val
    if non_default:
        out["nonDefault"] = non_default
    if unsaved:
        out["unsaved"] = unsaved
    if errors:
        out["errors"] = errors
    return out


def _true_has_more(result: Any, skip: int) -> Any:
    """Make metaData.hasMore of a skip/take page tell the truth, in place.

    The bridge configuration query always answers hasMore false, and the past-runs one
    sets it only past its 1 000-row cap on total — so a first page reads as the whole
    list. hasMore becomes true while skip + the rows returned is still below total.
    """
    meta = result.get("metaData") if isinstance(result, dict) else None
    if isinstance(meta, dict):
        total, items = meta.get("total"), result.get("items")
        if isinstance(total, int) and isinstance(items, list):
            meta["hasMore"] = bool(meta.get("hasMore")) or skip + len(items) < total
    return result


def _capped_page(result: Any, skip: int, take: int) -> Any:
    """Make metaData of a search that counts at most take x 10 rows tell the truth, in place.

    symbol/search and liquidity-finder read take x 10 + 1 rows and no more: `total` is
    the smaller of the real count and take x 10, and `hasMore` only says that cap was
    passed — false with pages still to come below it, true on an empty page above it.
    Below the cap total is exact and hasMore is recomputed. At the cap the real count
    is unknown: `totalCapped` is set and hasMore stays true while pages come back full.
    """
    meta = result.get("metaData") if isinstance(result, dict) else None
    items = result.get("items") if isinstance(result, dict) else None
    if isinstance(meta, dict) and isinstance(items, list) and isinstance(meta.get("total"), int):
        if meta["total"] < take * 10:
            meta["hasMore"] = skip + len(items) < meta["total"]
        else:
            meta["hasMore"] = len(items) >= take
            meta["totalCapped"] = True
    return result


def _beyond_cap(skip: int, take: int) -> str:
    """The error for a skip a take x 10 search cannot reach, or "". The Cloud answers
    such a page with a bare 500."""
    if skip <= take * 10 + 1:
        return ""
    return json.dumps({
        "error": f"skip {skip} is beyond what take={take} can reach: this search serves "
                 f"only its first take x 10 + 1 rows ({take * 10 + 1}). Nothing was sent.",
        "fix": "page with a larger take (up to 1000, which reaches 10 001 rows)",
    }, indent=2)


def _note_missing_ids(result: Any, ids: list[int]) -> Any:
    """Add `notReturned` to a statuses answer: the ids asked for with no row in items[].id.

    The LP and matching-engine status queries drop an id that does not exist or belongs
    to another client without an error; the caller must not read that as a state.
    """
    if isinstance(result, dict):
        returned = {str(row.get("id")) for row in result.get("items") or []
                    if isinstance(row, dict)}
        missing = [i for i in ids if str(i) not in returned]
        if missing:
            result["notReturned"] = missing
    return result


def _names_its_reason(response: httpx.Response) -> bool:
    """Whether an error answer says what went wrong (`detail`), unlike a bare
    {status, traceId}."""
    try:
        parsed = response.json()
    except ValueError:
        return False
    return isinstance(parsed, dict) and bool(parsed.get("detail"))


async def _post_500_hint(path: str, body: dict[str, Any], hint: str,
                         named_hint: str = "") -> Any:
    """_post, with `hint` added to a bare 500: for reads the Cloud answers with a bare
    {status, traceId} when the id is unknown. A 500 that names its reason gets
    `named_hint` instead (nothing when empty): `hint` would explain it wrongly."""
    try:
        return await _post(path, body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 500:
            raise
        add = named_hint if _names_its_reason(exc.response) else hint
        if not add:
            raise
        raise httpx.HTTPStatusError(f"{exc} | hint: {add}",
                                    request=exc.request, response=exc.response) from None


# A profile read answers 500 with its reason when a value staged in the profile is one the
# Cloud cannot read back (seen live: a pool id it does not know, a currency of four letters).
_BRIDGE_UNREADABLE_HINT = ("the Cloud could not read a value of the profile. If it was staged "
                           "just now: discard_bridge_profile_changes(profile_id, "
                           "lastSavedRevision) drops every staged edit")
_SET_UNREADABLE_HINT = ("the Cloud could not read a value of the profile. If it was staged "
                        "just now: discard_fix_session_set_profile_changes drops every "
                        "staged edit")


def _refused_write(result: dict[str, Any], sent_at: Any, now: dict[str, Any] | None,
                   discard: str) -> str:
    """The answer for a profile write the Cloud refused. A 4xx stages nothing. After a 5xx
    the Cloud may have kept the write (seen live: the routing mapping is stored, then read
    back strictly), so the profile's revision is compared with the one the write was sent
    at: `now` is the profile read afterwards, None when that read failed."""
    if int(result.get("httpStatus") or 0) < 500:
        return json.dumps({"error": "the Cloud refused the write - nothing was staged",
                           **result}, indent=2)
    last = (now or {}).get("lastRevision")
    if now is None or not isinstance(last, int) or not isinstance(sent_at, int):
        return json.dumps({"error": "the Cloud answered with an error, and whether it kept the "
                                    "write is not known: the profile could not be read "
                                    "afterwards. Compare its lastRevision with "
                                    f"{sent_at} before the next step.", **result}, indent=2)
    if last == sent_at:
        return json.dumps({"error": "the Cloud refused the write - nothing was staged",
                           **result}, indent=2)
    return json.dumps({
        "error": f"the Cloud answered with an error AND kept the write: revision {last} is "
                 "staged. The profile may not be readable with it. Drop it: " + discard,
        "staged": True,
        "profile": {k: now.get(k) for k in ("profileId", "lastRevision", "lastSavedRevision")},
        **result}, indent=2)


# ===========================================================================
# Liquidity Provider connector Start/Stop/Restart
#
#   POST /api/v1/config/liquidity-provider/{start|stop|restart}
#   body {liquidityProviderId}; success = 202 Accepted (empty body).
#   start -> connector up + auto-start ON; stop -> connector down + auto-start OFF;
#   restart -> stop then start + auto-start ON.
# 403 "No access": the LP is outside the PAT's role, another client's, or unknown; a missing
# permission is a 403 that names it.
# 202 = done: the Cloud waits for the LP. A restart is a stop and a start: a start that
# fails leaves the LP stopped.
# ===========================================================================

def _lp_action_hint(verb: str, result: dict[str, Any]) -> str:
    """What a refusal of an LP action means, or ""."""
    body = result.get("body")
    detail = str(body.get("detail", "")) if isinstance(body, dict) else ""
    if result.get("httpStatus") == 403 and detail == "No access":
        return ('"No access" = the LP is outside the PAT\'s role, belongs to another client, '
                "or does not exist - the API answers the same for all three. An LP missing "
                'from get_liquidity_providers: get_faq("empty_list")')
    if result.get("httpStatus") == 404 and verb == "restart":
        return ("restart needs a running LP: a stopped one answers 404 and stays "
                "stopped - use start_liquidity_provider")
    return ""


async def _lp_api_action(lp_id: int, verb: str, as_role: str = "full") -> dict[str, Any]:
    """Call the PAT API LP connector action (verb: start|stop|restart).

    A call the Cloud does not answer is returned, not raised: the action may have been
    carried out, and the caller has to read the state before repeating it.
    """
    try:
        result = await _post_status(
            f"/api/v1/config/liquidity-provider/{verb}",
            {"liquidityProviderId": lp_id},
            as_role=as_role,
        )
    except httpx.TransportError as exc:
        result = {"httpStatus": None, "ok": False,
                  "error": f"no answer from the Cloud ({type(exc).__name__}): the {verb} may "
                           "or may not have been carried out - read "
                           "get_liquidity_provider_statuses before repeating it"}
    extra = _lp_action_hint(verb, result)
    if extra:
        result["hint"] = f"{result['hint']}; {extra}" if result.get("hint") else extra
    result.update({"lpId": lp_id, "action": verb, "via": "api", "asRole": as_role})
    return result


async def _lp_action(lp_id: int, verb: str, as_role: str = "full") -> dict[str, Any]:
    """Dispatch an LP connector action through the PAT API.

    API-only: the UI cookie-replay fallback was removed 2026-07-29. If the API route
    is missing on the target environment you now get its real 404 instead of a silent
    UI workaround — surface that rather than working around it.
    """
    return await _lp_api_action(lp_id, verb, as_role=as_role)


@mcp.tool(title="Liquidity providers: stop an LP connector", annotations=_CLOUD_WRITE)
async def stop_liquidity_provider(lp_id: int, as_role: str = "full") -> str:
    """Stop a liquidity provider connector.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: POST liquidity-provider/stop.

    ACTS ON THE RUNNING LP AT ONCE: its quotes and order routing stop in every liquidity
    pool it feeds, and auto-start is switched OFF, so it stays down until it is started.

    Args:
        lp_id: the LP component id (get_liquidity_providers: `id`).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.

    Returns {httpStatus, ok, lpId, action, via, asRole[, body, hint, error]}.
      - 202, no body: done — the Cloud waits for the liquidity manager before answering.
      - 403 "No access": an LP outside the PAT's role, another client's, or no such id.
      - 400: a hot / cold backup LP (act on the primary), or an id below 1.
      - httpStatus null: no answer. The stop may or may not have happened: read
        get_liquidity_provider_statuses before repeating it.
    Needs the LiquidityProviderStop permission.
    """
    result = await _lp_action(lp_id, "stop", as_role=as_role)
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity providers: start an LP connector", annotations=_CLOUD_WRITE)
async def start_liquidity_provider(lp_id: int, as_role: str = "full") -> str:
    """Start a liquidity provider connector.

    Endpoint: POST liquidity-provider/start.

    ASK FIRST: name the LP to the user, and call only after their explicit yes.

    Brings the LP up and switches auto-start ON. An LP with no symbol in any liquidity
    pool is `NotConfigured` and does not start: map a symbol to it first
    (apply_liquidity_pool_symbol_configuration), then start it.

    Args:
        lp_id: the LP component id (get_liquidity_providers: `id`).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.

    Returns {httpStatus, ok, lpId, action, via, asRole[, body, hint, error]}.
      - 202, no body: done — the Cloud waits for the liquidity manager before answering.
        Whether the FIX sessions then log on is another matter: read
        get_liquidity_provider_statuses.
      - 403 "No access": an LP outside the PAT's role, another client's, or no such id.
      - 400: a hot / cold backup LP (act on the primary), or an id below 1.
      - httpStatus null: no answer. The start may or may not have happened: read
        get_liquidity_provider_statuses before repeating it.
    Needs the LiquidityProviderStart permission.
    """
    result = await _lp_action(lp_id, "start", as_role=as_role)
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity providers: restart a running LP connector", annotations=_CLOUD_WRITE)
async def restart_liquidity_provider(lp_id: int, as_role: str = "full") -> str:
    """Restart a RUNNING liquidity provider connector.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: POST liquidity-provider/restart.

    Stop, start, auto-start ON — three steps, not one: the LP's FIX sessions log out and
    on again, and if the start fails the LP stays stopped. It is how pending
    session-parameter changes take effect. One "Restarted the liquidity provider
    '<name>'." entry goes to the action log.

    A STOPPED LP cannot be restarted: 404, and it stays stopped — use
    start_liquidity_provider.

    Args:
        lp_id: the LP component id (get_liquidity_providers: `id`).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.

    Returns {httpStatus, ok, lpId, action, via, asRole[, body, hint, error]}.
      - 202, no body: done — the Cloud waits for the liquidity manager before answering.
      - 403 "No access": an LP outside the PAT's role, another client's, or no such id.
      - 400: a hot / cold backup LP (act on the primary), or an id below 1.
      - httpStatus null: no answer. The LP may be stopped, restarted or untouched: read
        get_liquidity_provider_statuses before repeating it.
    Needs the LP start / stop permissions.
    """
    result = await _lp_action(lp_id, "restart", as_role=as_role)
    return json.dumps(result, indent=2)



# ===========================================================================
# Recipes
# ===========================================================================
#
# A recipe is the order of the steps of a task that takes several tools. A docstring
# says what its tool does; no docstring can say what has to come before and after it.
# An agent at a customer's reads no file of this repository, so the server hands the order
# out itself, through get_recipe.
#
# _RECIPES is the ONE home of a recipe's text:
#   - get_recipe returns it;
#   - docs/RECIPES.md is generated from it (scripts/gen_recipes_md.py) and compared with
#     it by tests/test_recipes.py - never edit that file by hand.
# Keep _RECIPES a pure literal (strings, lists, dicts): the generator reads it without
# importing this module.
#
# A recipe goes to customers. Nothing internal belongs in it: no stand or id of ours,
# no ticket or GAP number, no name of a document of this repository. The tests refuse
# those. Plain ASCII only.
#
# What a single tool does stays in that tool's docstring. A recipe carries the order,
# the choice of the tool, the sign of success, and what belongs to no single tool.
#
# Fields of a recipe:
#   title, useWhen
#   need[]    - what must be true or known before the first write
#   steps[]   - {title, tools[], do, success[, notes[]]}; a step that is not done through
#               this server has `where` (who does it, and where) instead of `tools`
#   notHere[] - what this server cannot do for the task
#
# To add a recipe: the entry here; its lines under "Recipes:" in the docstring of
# get_recipe; a pointer get_recipe("<name>") in the docstring of the tool an agent would
# reach for first; then regenerate docs/RECIPES.md and docs/TOOLS.md.

_RECIPES: dict[str, dict[str, Any]] = {
    "mt5_symbol_quotes": {
        "title": "Quotes for a symbol in MT5, end to end",
        "useWhen": (
            "A symbol has to start being quoted on an MT5 gateway: a new symbol, or one "
            "that shows no price in MT5. A symbol is set up in several places, not only "
            "in the gateway's pricing: the core-symbol catalogue, a liquidity pool with "
            "an LP (which also gives the symbol its name at the LP), the gateway "
            "profile, and the MT5 server. The same steps serve an MT4 bridge."
        ),
        "need": [
            "The LP with its FIX sessions, the liquidity pool, the matching engine and "
            "the gateway already exist and run. This server cannot create any of them: "
            "if one is missing, stop and tell the user - it is done on the Cloud portal.",
            "The ids. Gateway: get_bridges, the row with type \"MT5\", field `id`. LP: "
            "get_liquidity_providers, field `id` (a Cloud older than 26.11.1: "
            "get_fix_sessions_by_maker -> refs.makers[].componentId). Pool: "
            "get_matching_engines -> liquidityPools[] = {matchingEngineId, "
            "liquidityPoolId}, with baseStreamId 1. "
            "get_bridge_configuration(gateway_id, shape=\"full\", verbose=True, take=1) "
            "-> refs.liquidityPools[].virtualLiquidityPoolId gives the same three ids, "
            "the baseStreamId included, also on an older Cloud. With several pools take "
            "the one the gateway's quoted symbols use (step 4 shows it per symbol).",
            "Two decisions of the user that cannot be corrected later: the core "
            "symbol's name (at most 15 characters, never changed afterwards) and its "
            "decimal places (fixed once a pool uses the symbol).",
            "The name of the instrument at the LP, spelt exactly as the LP quotes it "
            "(the LP-side name, e.g. EUR/USD).",
        ],
        "steps": [
            {
                "title": "The core symbol exists",
                "tools": ["search_symbols", "create_symbols"],
                "do": (
                    "search_symbols(<name>, name_only=True). A row with exactly this "
                    "name: the symbol exists - use it as it is and go to step 2. No "
                    "such row: create_symbols([{name, type, marginCurrency, "
                    "profitCurrency, decimalPlaces, contractSize}])."
                ),
                "success": (
                    "The name is in `created`: the tool reads the catalogue back. The "
                    "HTTP status proves nothing - the Cloud answers 200 whatever "
                    "happened."
                ),
                "notes": [
                    "`import.error` \"The following matching engines are not active\": "
                    "nothing was created. Every matching engine of the client must be "
                    "running, even to create a symbol (get_matching_engine_statuses). "
                    "Ask the user to start it, then repeat.",
                    "A wrong name is not renamed: create the right symbol, then "
                    "delete_symbols the wrong one while nothing uses it.",
                    "Do not change a symbol that a pool or a bridge already uses to "
                    "make it fit: the change reaches the catalogue only, while the "
                    "matching engine and the LPs keep the copy they took. "
                    "update_symbols refuses it unless told otherwise - leave it so.",
                ],
            },
            {
                "title": "The LP-side name is settled",
                "tools": ["get_liquidity_provider_symbols", "update_lp_symbols"],
                "do": (
                    "get_liquidity_provider_symbols(lp_id, symbol_search=<name>). No "
                    "row whose `name` is exactly the core symbol: the LP does not have "
                    "it yet, and the name passed in step 3 becomes its LP-side name. "
                    "Such a row: the LP already has the symbol under "
                    "`connectorSymbolName`, and step 3 will not change that. If it is "
                    "not the name the LP quotes, and the user confirms the right one: "
                    "update_lp_symbols(lp_id, [{\"name\": <name>, "
                    "\"connectorSymbolName\": <LP-side name>}])."
                ),
                "success": (
                    "You know the LP-side name the symbol has or will get, and the user "
                    "confirms it is the name the LP quotes. After a change, `updated` "
                    "lists the symbol and the same read shows the new connectorSymbolName."
                ),
                "notes": [
                    "The LP-side name is taken once, the first time the LP gets the "
                    "symbol. \"\" in step 3 means the Cloud's default name (AUDCAD -> "
                    "AUD/CAD). Afterwards only update_lp_symbols changes it.",
                    "update_lp_symbols acts on the running LP at once: the symbol is "
                    "subscribed again under its new name, and its quotes stop for a "
                    "moment in every pool the LP feeds. It changes only a symbol the LP "
                    "already has.",
                    "Do not take the symbol out of the pool and put it back to force a "
                    "new name - leaving the pool strips the symbol's settings from every "
                    "bridge that uses it.",
                ],
            },
            {
                "title": "The liquidity pool has the symbol, fed by the LP",
                "tools": ["get_liquidity_pool_symbol_configuration",
                          "apply_liquidity_pool_symbol_configuration"],
                "do": (
                    "get_liquidity_pool_symbol_configuration(matching_engine_id, "
                    "liquidity_pool_id, base_stream_id, core_symbol_search=<name>, "
                    "only_configured=False), the row whose coreSymbol is exactly the "
                    "name. The LP is in primaryMakers already: go to step 4. Empty "
                    "primaryMakers = not in the pool yet: "
                    "apply_liquidity_pool_symbol_configuration(matching_engine_id, "
                    "liquidity_pool_id, configurations=[{\"coreSymbol\": <name>, "
                    "\"primaryMakers\": [{\"makerId\": <lp_id>, \"connectorSymbolName\": "
                    "<LP-side name>}]}], base_stream_id=<base_stream_id>)."
                ),
                "success": (
                    "The item answers status Success; the same read now shows the LP in "
                    "primaryMakers with the LP-side name; "
                    "get_liquidity_provider_symbols(lp_id, symbol_search=<name>) lists "
                    "the symbol."
                ),
                "notes": [
                    "It acts on the running matching engine and LP at once: no save, no "
                    "apply, no undo.",
                    "An item replaces the symbol's row. For a symbol that other LPs "
                    "feed already, send the makers it has plus the new one.",
                    "No answer (httpStatus null, 502-504): do not repeat it - read the "
                    "pool, the Cloud may still be applying.",
                ],
            },
            {
                "title": "The gateway profile gives the symbol its primary liquidity pool",
                "tools": ["get_bridge_configuration", "set_bridge_symbol_liquidity_pool",
                          "set_bridge_symbol_mapping"],
                "do": (
                    "get_bridge_configuration(gateway_id, view=\"Overrides\") first: "
                    "metaData.total above 0 means the profile holds edits that are not "
                    "applied yet. Check with the user that they are meant to go live - "
                    "step 5 deploys them together with yours. Then "
                    "get_bridge_configuration(gateway_id, core_symbol_search=<name>, "
                    "parameters=[\"virtualLiquidityPool\"]): note profile.profileId. "
                    "The symbol's row reads isActive false and no pool (isActive true "
                    "with the pool: this step is done already, go to step 6). "
                    "set_bridge_symbol_liquidity_pool(profile_id, [<name>], "
                    "matching_engine_id, liquidity_pool_id, base_stream_id). On an MT4 "
                    "bridge, if the symbol has another name in MT4, also "
                    "set_bridge_symbol_mapping(gateway_id, profile_id, <name>, "
                    "[<MT4 name>])."
                ),
                "success": (
                    "`done` is the number of symbols written - 1 here - and `failed` is "
                    "empty; the same read shows isActive true and the pool, and lists "
                    "virtualLiquidityPool in `unsaved`. This is staged only: nothing "
                    "has reached the gateway yet."
                ),
                "notes": [
                    "The gateway profile lists only symbols that are in a pool: no row "
                    "for the symbol means step 3 did not land.",
                    "isActive cannot be written; it follows from the primary pool. Do "
                    "not set the pool with update_bridge_parameter: it refuses the pool.",
                    "The MT4 name mapping exists on MT4 bridges only: an MT5 gateway "
                    "serves the symbol under the core symbol's name. The mapping's "
                    "`after` lists the MT4 names; it is staged with the pool.",
                    "Staged by mistake: discard_bridge_profile_changes(profile_id, "
                    "<lastSavedRevision>).",
                ],
            },
            {
                "title": "The user says yes, and the change goes live in one step",
                "tools": ["apply_bridge_profile", "get_operation_status",
                          "get_bridge_profile_apply_result", "get_bridge_configuration",
                          "discard_bridge_profile_changes"],
                "do": (
                    "Show the user what goes live - the symbol, its pool, and any other "
                    "edit the Overrides view of step 4 listed - and ask. On a no: "
                    "discard_bridge_profile_changes(profile_id, lastSavedRevision), so "
                    "\"Current state\" is left as it was. On their yes: "
                    "apply_bridge_profile(gateway_id, profile_id, revision=<the "
                    "lastRevision step 4 returned>, run_name=<what and why>) saves "
                    "that revision and deploys it in one step -> "
                    "operationId. get_operation_status(operationId) until the "
                    "status is Completed (Failed: read `problem`). Then "
                    "get_bridge_profile_apply_result(operationId), and read the "
                    "symbol's row again with get_bridge_configuration, as in step 4."
                ),
                "success": (
                    "`notApplied` is empty and the symbol's VirtualLiquidityPool row is "
                    "among the applied ones (Success); the row reads isActive true with "
                    "the pool. Completed alone is not proof: a symbol can fail inside a "
                    "completed run."
                ),
                "notes": [
                    "A row in `notApplied` did not reach the gateway, and its message "
                    "says why - a malformed value is listed there too, not only a "
                    "failure. Fix it and repeat steps 4-5 for that symbol.",
                    "An apply changes the live gateway and is not idempotent. After a "
                    "timeout read get_bridge_profile_past_runs before applying again.",
                    "Never save \"Current state\" on its own (save_bridge_profile "
                    "refuses it): saved and not applied, the portal loses its Apply "
                    "for that gateway.",
                    "The apply refuses when the profile is no longer at the revision "
                    "you name - an edit staged or dropped after the user saw the "
                    "values. Read the Overrides view again, show it and ask again.",
                    "The discard refuses when the profile holds staged edits that are "
                    "not yours - a colleague's from the portal: it would drop them "
                    "too. Take back only your own: "
                    "remove_bridge_symbol_liquidity_pool(profile_id, [symbol], "
                    "mode=\"reset\").",
                ],
            },
            {
                "title": "The Cloud receives the LP's quotes for the symbol",
                "tools": ["get_maker_ticks_aggregated", "get_maker_ticks_raw",
                          "get_liquidity_provider_statuses", "restart_liquidity_provider"],
                "do": (
                    "get_maker_ticks_aggregated(liquidity_provider_ids=[lp_id], "
                    "symbols=[<name>], per_lp=True). No row although the symbol's "
                    "market is open: get_liquidity_provider_statuses([lp_id]) must read "
                    "Running; wait a minute - a running LP asks for a newly mapped "
                    "symbol by itself - and read again. Still nothing, and the LP got "
                    "the symbol for the first time in step 3: tell the user that a "
                    "restart interrupts this LP's quotes in every pool it feeds, and "
                    "with their agreement restart_liquidity_provider(lp_id); then read "
                    "the ticks again."
                ),
                "success": (
                    "A row with bidTimestamp / askTimestamp of the last minutes; "
                    "get_maker_ticks_raw(liquidity_provider_ids=[lp_id], "
                    "symbols=[<name>], minutes_back=1) returns ticks."
                ),
                "notes": [
                    "Do not restart an LP as a matter of course, and never one that "
                    "already quotes the symbol.",
                    "The quotes do not wait for the gateway profile: they can be read "
                    "as soon as step 3 is done.",
                    "A Stopped or NotConfigured LP is started, not restarted: "
                    "start_liquidity_provider(lp_id).",
                    "No quotes after a restart: the LP-side name is not the one the LP "
                    "quotes (step 2), or the LP does not offer the instrument on this "
                    "connection - the user checks with the LP.",
                ],
            },
            {
                "title": "Nothing is reported as broken",
                "tools": ["get_bridge_statuses", "get_component_validation_results"],
                "do": (
                    "get_bridge_statuses([gateway_id]) -> Online. "
                    "get_component_validation_results(component_ids=[gateway_id, "
                    "matching_engine_id], symbol_search=<name>)."
                ),
                "success": (
                    "No issue names the symbol (a longer name that contains it is another "
                    "symbol). An empty list also means \"not "
                    "validated yet\": the Cloud validates after every apply and once an "
                    "hour, and an issue's validatedAt says how fresh a run is."
                ),
            },
            {
                "title": "The symbol on the MT5 server",
                "where": "MetaTrader - the customer's MT5 administrator",
                "do": (
                    "NOT AVAILABLE HERE. The Cloud does not create or change symbols on "
                    "the MT5 server. The symbol has to exist there under the core "
                    "symbol's name and be served by the YourBourse gateway; the "
                    "customer's MT5 administrator sets that up in MetaTrader. On an MT4 "
                    "server it exists under the MT4 name of step 4, if one was set."
                ),
                "success": (
                    "The user sees the price in MT5. No tool of this server reads the "
                    "MT5 server: report steps 1-7 as verified and this one as theirs."
                ),
            },
        ],
        "notHere": [
            "Creating an LP, its FIX sessions, a liquidity pool, a matching engine or a "
            "gateway: no API. They are created on the Cloud portal.",
            "Taking a symbol out of an LP's own list: the Cloud portal, the LP's Symbols "
            "page.",
            "Anything on the MT4 / MT5 server itself.",
        ],
    },
    "mt5_floating_leverage": {
        "title": "Floating leverage on MT5, from the plugin to a working rule",
        "useWhen": (
            "Floating leverage has to start working on an MT5 server, or a rule or a "
            "symbol group has to be added or changed on a plugin that already runs "
            "(step 1 sends you on to step 5). It is set up in three places: the Cloud "
            "(the plugin's registration, symbol groups, rules), the MT5 server (the "
            "plugin file and its three connection values) and MT5's own group and "
            "symbol settings. On MT4 floating leverage is part of the bridge and "
            "nothing is registered; this recipe is written for MT5."
        ),
        "need": [
            "A PAT whose role has the two floating-leverage permissions: "
            "MTBridgeFloatingLeverageRulesSetup for the plugin list, the registration "
            "and the rules, Mt5FloatingLeveragePluginSetup for the read of one "
            "plugin's connection (get_floating_leverage_status). A 403 that names one "
            "means the role lacks it: the user adds it to the role on the Cloud portal "
            "- no tool changes roles.",
            "A person who can work on the MT5 server: copy a file into its Plugins "
            "folder and add a plugin in MT5 Administrator. This server does nothing on "
            "the MT5 server.",
            "From the user, before any write: the plugin's name if there is none yet; "
            "for every rule its name, the symbols and the client groups it covers, the "
            "calculation type, the tiers and its priority. Propose values, show the "
            "whole rule, and write only after an explicit yes: a rule reaches the "
            "running plugin at once, with no save or apply step to stop at.",
        ],
        "steps": [
            {
                "title": "Is there a plugin already",
                "tools": ["get_floating_leverage_plugins", "get_floating_leverage_status"],
                "do": (
                    "get_floating_leverage_plugins(). The plugin of this MT5 server is "
                    "listed with status Online: take its `id` and go to step 5. Listed "
                    "but Offline: go to step 3 with its `id`. Not listed: step 2. With "
                    "several rows ask the user which one is theirs - do not pick by "
                    "the name."
                ),
                "success": (
                    "You hold the plugin's `id`, or know that it has to be registered."
                ),
                "notes": [
                    "One plugin serves one MT5 server. A plugin is its registration in "
                    "the Cloud and the plugin file on that MT5 server, which connects "
                    "with that registration's SenderId and Token. Another MT5 server "
                    "needs a registration of its own (step 2) and its own plugin file "
                    "(step 3); never give it the values of another server's plugin.",
                    "On an older Cloud the list is missing, and the error says so. "
                    "Then the id is the number in the portal address of the plugin's "
                    "rules page (/mt5-floating-leverage/<id>/rule), and "
                    "get_floating_leverage_status(<id>) says whether it is online.",
                ],
            },
            {
                "title": "Register the plugin in the Cloud",
                "tools": ["register_floating_leverage_plugin",
                          "get_floating_leverage_plugins",
                          "get_floating_leverage_plugin_details"],
                "do": (
                    "After the user's yes to the name: "
                    "register_floating_leverage_plugin(<name>, save_token_to=<a file "
                    "path>). Call it once: every call creates another plugin, and a "
                    "repeated name is not refused."
                ),
                "success": (
                    "`ok` is true, `body.id` is the plugin's id, and `tokenSavedTo` is "
                    "the file that holds SenderId and Token. Tell the user where the "
                    "file is and that it holds a secret. The token is never shown in "
                    "the chat."
                ),
                "notes": [
                    "After a timeout or an unclear answer do not call it again: "
                    "get_floating_leverage_plugins shows whether the plugin was "
                    "created.",
                    "A lost file: get_floating_leverage_plugin_details(<id>, "
                    "save_token_to=<a file path>) writes it again.",
                    "On an older Cloud the error names the missing route. Then the "
                    "user registers on the Cloud portal - Plugins, MT5 Floating "
                    "Leverage, Register - and the portal shows the values of step 3.",
                ],
            },
            {
                "title": "The plugin on the MT5 server",
                "where": "The MT5 server - the customer's MT5 administrator",
                "do": (
                    "NOT AVAILABLE HERE. Give the person this list. (1) On the Cloud "
                    "portal open Plugins, MT5 Floating Leverage, and in the plugin's "
                    "menu View configuration instructions: the page has the download "
                    "link of the plugin file and the three values. (2) Put "
                    "MT5FloatingLeverage.dll into the Plugins folder of the MT5 trade "
                    "server. (3) Delete MT5FloatingLeverage.cfg there if this server "
                    "ran floating leverage before. (4) Add the plugin in MT5 "
                    "Administrator and enter SenderId, Hostname and Token exactly as "
                    "the page shows them. (5) In MT5, for every client group under a "
                    "rule: Floating leverage profile None; Risk management \"for "
                    "Retail Forex, CFD, Futures\" or \"with hedged positions\", not "
                    "the Exchange model; Prohibit hedge positions unchecked for a "
                    "hedging group; Leverage by default not lower than the highest "
                    "leverage of any tier. For every symbol under a rule: Calculation "
                    "one of Forex, CFD, CFD Leverage, CFD Index, Exchange Stocks; "
                    "Initial margin 0 and Maintenance margin 0."
                ),
                "success": "The person says it is done. Step 4 is the proof.",
                "notes": [
                    "Hostname is the address and port of the Cloud's own plugin "
                    "endpoint, the same for every plugin of this Cloud - not the "
                    "address of the MT5 server. No tool returns it: only that portal "
                    "page shows it.",
                    "SenderId and Token are also in the file of step 2.",
                    "The knowledge-base article \"MT4/MT5 Server Setup for Floating "
                    "Leverage\" has every MT5 setting with its reason.",
                ],
            },
            {
                "title": "The plugin is Online",
                "tools": ["get_floating_leverage_plugins"],
                "do": "get_floating_leverage_plugins(), and find the plugin by its `id`.",
                "success": "Its status is Online and it reports a version.",
                "notes": [
                    "Still Offline: get_faq(\"fl_plugin_offline\") has the checks for "
                    "the person on the MT5 server. This server cannot see the MT5 "
                    "server's side, and registering again does not help.",
                ],
            },
            {
                "title": "Read what is there, and keep a copy",
                "tools": ["get_floating_leverage_config", "export_floating_leverage"],
                "do": (
                    "get_floating_leverage_config(<plugin id>, \"Mt5\"): the rules and "
                    "the symbol groups as the running plugin has them. Then "
                    "export_floating_leverage(<plugin id>, \"Mt5\", save_to=<a file "
                    "path>): the file is the way back to this state (step 10)."
                ),
                "success": (
                    "The read returns rules[] and symbolGroups[] - both can be empty "
                    "on a new plugin. The export answers savedTo."
                ),
                "notes": [
                    "A 500 on either means the plugin is offline: the Cloud reads the "
                    "rules from the running plugin. Back to step 4.",
                    "Show the user what is there before proposing a change. One rule "
                    "is chosen for a symbol and a group: of those that cover both, "
                    "the one with the lowest priority number.",
                ],
            },
            {
                "title": "Symbol groups - only when several symbols must count as one",
                "tools": ["set_floating_leverage_config"],
                "do": (
                    "Skip this step unless the user wants the volumes of several "
                    "symbols added together for the tiers - gold and silver as one "
                    "position, say. After the user's yes: "
                    "set_floating_leverage_config(<plugin id>, \"Mt5\", "
                    "add_groups=[\"*\\XAUUSD*,*\\XAGUSD*\"])."
                ),
                "success": (
                    "`diff.groupsAdded` lists the group and `after.symbolGroups` has it."
                ),
                "notes": [
                    "A group is its masks joined by commas in one string. MT5 masks "
                    "use the backslash: *\\EURUSD* is every EURUSD symbol of any path "
                    "and suffix. The same masks in another order or letter case are "
                    "another group.",
                    "Accounts see a changed group only after the plugin is restarted "
                    "on the MT5 server: tell the user.",
                ],
            },
            {
                "title": "Rules",
                "tools": ["set_floating_leverage_config", "get_floating_leverage_config"],
                "do": (
                    "One rule at a time: show the user the whole rule, get an explicit "
                    "yes, then set_floating_leverage_config(<plugin id>, \"Mt5\", "
                    "upsert_rules=[{\"name\": <name>, \"symbols\": \"*\\EURUSD*\", "
                    "\"groups\": \"real*\", \"calculationType\": \"Leverage\", "
                    "\"positionRangeType\": \"Lots\", \"positionTiers\": "
                    "[{\"position\": <the tier's width>, \"leverage\": <leverage>}, ...], "
                    "\"applyToNewPositions\": <the user's choice, see the notes>, "
                    "\"priority\": <a number no other rule has>}]). A name that an "
                    "existing rule has changes only the fields given; a new name adds "
                    "a rule; every other rule stays as it is."
                ),
                "success": (
                    "`result.ok` is true and `sent.ruleChanges` names the rule as "
                    "added or updated. Then get_floating_leverage_config(<plugin id>, "
                    "\"Mt5\", name_contains=<name>) shows it as the plugin stored it: "
                    "compare every field with what the user approved."
                ),
                "notes": [
                    "symbols: MT5 masks with the backslash - *\\EURUSD* (every "
                    "symbol whose name starts with EURUSD, in any path), Forex\\* (a "
                    "path), *\\* (everything). Without the backslash a mask takes "
                    "more: *EURUSD* also takes mEURUSD and mEURUSDr - any name with "
                    "EURUSD anywhere in it. groups: masks of "
                    "client groups - real*, *USD*. In both, an exclusion (!name) "
                    "comes first and a lone * comes last: get_faq(\"fl_rule_masks\").",
                    "positionTiers go from the smallest volume up, and a tier's "
                    "`position` is the WIDTH of its layer, not the volume where it "
                    "ends: the widths add up. [{\"position\": 1, \"leverage\": 100}, "
                    "{\"position\": 2, \"leverage\": 50}] gives the first lot 100 and "
                    "the next two lots, from 1 to 3, 50; the portal shows the ranges "
                    "as 0 - 1 and 1 - 3. To turn the user's thresholds into widths, "
                    "subtract each threshold from the next. `position` is in lots, "
                    "or in the rule's `currency` when positionRangeType is Notional. "
                    "A position larger than the first tier is priced tier by tier "
                    "and gets their weighted average; volume beyond the last tier "
                    "takes the last tier's value. Show the user the ranges before "
                    "the yes, and check them on a test account (step 9) before the "
                    "rule covers real groups.",
                    "Equity tiers are read the other way: a tier's `position` is the "
                    "equity UP TO which it applies, that value included - an account "
                    "gets the first tier whose value is equal to or above its "
                    "equity, and above the last value the last tier. "
                    "[{\"position\": 1000, \"leverage\": 500}, {\"position\": 5000, "
                    "\"leverage\": 200}] gives 500 up to 1000 of equity and 200 "
                    "above it.",
                    "With calculationType Leverage the lower of the account's "
                    "leverage and the tier's applies: a rule can tighten leverage, "
                    "never widen it. A margin multiplier multiplies MetaTrader's own "
                    "margin by the tier's value (2 doubles it); a margin percent "
                    "multiplies it by the value / 100 (200 doubles it, 50 halves "
                    "it). For a type you have not written before, read an existing "
                    "rule of that kind first and copy its spelling.",
                    "A time window (`start`, `end`, day.hh:mm:ss with Sunday = 0) "
                    "repeats every week and is in the MT server's own time, not UTC. "
                    "`end` is outside the window: a rule ending at 13:05 no longer "
                    "applies at 13:05:00. When the window ends, changeOnIntervalEnd "
                    "true puts open positions back one second after `end`; false "
                    "leaves them until the account's next trade or position change. "
                    "The same `start` and `end` = always active.",
                    "Give every rule its own priority; 1 is the highest. Which of two "
                    "rules with one priority wins is not defined, and a newer Cloud "
                    "refuses the second.",
                    "applyToNewPositions true: only positions opened while the rule "
                    "is active follow it. false: positions already open follow it "
                    "too, from their next recalculation (step 8). Ask the user which, "
                    "and send it for a new rule rather than leaving it to a default.",
                ],
            },
            {
                "title": "Positions already open - only when the user asks",
                "tools": ["force_update_floating_leverage_rule"],
                "do": (
                    "Saving a rule does not re-price positions that are already open: "
                    "they follow it from their next recalculation. Skip this step "
                    "unless the user wants them re-priced now. After an explicit yes: "
                    "force_update_floating_leverage_rule(<plugin id>, \"Mt5\", <rule "
                    "name>)."
                ),
                "success": (
                    "`ok` true means the command was sent. The proof is on the MT5 "
                    "server: the margin of an open position, or the plugin's line in "
                    "the server journal."
                ),
                "notes": [
                    "Say this before asking for the yes: it changes the margin of "
                    "open positions at once, and a higher margin can take an account "
                    "below its stop-out level.",
                    "On some plugin versions a force update of one rule re-prices "
                    "every open position of the server under the rule that covers it "
                    "now, not only this rule's.",
                ],
            },
            {
                "title": "The rule takes effect",
                "where": "The MT5 server - the user, on a test account",
                "do": (
                    "NOT AVAILABLE HERE. No tool of this server reads an account or "
                    "its margin. The user opens a position on a test account whose "
                    "group and symbol the rule covers - first with a volume inside "
                    "the first tier, then with one beyond it - and compares the "
                    "margin with the rule. An Equity rule changes the account's "
                    "leverage after a deposit or a withdrawal, not after a profit or "
                    "a loss."
                ),
                "success": (
                    "The margin on the test account is what the rule gives. Report "
                    "steps 1-8 as verified and this one as the user's."
                ),
                "notes": [
                    "No change at all: get_faq(\"fl_rule_no_effect\") lists the "
                    "causes - the first to rule out is an account whose own leverage "
                    "is lower than the rule's.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["set_floating_leverage_config",
                          "unregister_floating_leverage_plugin",
                          "get_floating_leverage_config", "import_floating_leverage"],
                "do": (
                    "Undo only what the user asks to undo, each after a yes. A rule "
                    "that was added: set_floating_leverage_config(<plugin id>, "
                    "\"Mt5\", remove_rules=[<name>]). A rule that was changed: "
                    "upsert_rules= with the values read in step 5. A group that was "
                    "added: remove_groups=[<the exact string>]. A plugin registered "
                    "by mistake and never connected: "
                    "unregister_floating_leverage_plugin(<plugin id>)."
                ),
                "success": (
                    "get_floating_leverage_config(<plugin id>, \"Mt5\") shows the "
                    "rules and groups of step 5 again."
                ),
                "notes": [
                    "Removing a rule does not re-price open positions either: they "
                    "change at their next recalculation.",
                    "Unregistering is permanent: SenderId and Token go with the "
                    "plugin, the plugin on the MT5 server can no longer connect, and "
                    "the Cloud keeps no copy of its rules - the file of step 5 is "
                    "the only one.",
                    "import_floating_leverage with the file of step 5 puts the whole "
                    "state back. It replaces every rule, so use it only when the "
                    "user wants everything as it was: "
                    "get_faq(\"fl_import_replaces_rules\").",
                ],
            },
        ],
        "notHere": [
            "Anything on the MT5 server: the plugin file, MT5 Administrator, group and "
            "symbol settings, an account's margin, the server journal.",
            "The plugin's Hostname and the download link of the plugin file: the Cloud "
            "portal only (step 3).",
            "The roles and permissions of the PAT: the Cloud portal.",
            "Limiting an Equity rule to some symbols: the Cloud ignores the symbol "
            "mask of an Equity rule, so it covers every symbol of its groups.",
        ],
    },
    "bridge_profile_change": {
        "title": "Change a bridge or gateway setting and put it live",
        "useWhen": (
            "A pricing or execution setting of an MT4 bridge or MT5 gateway has to "
            "change: a markup, a spread, a volume limit, the groups the bridge serves, "
            "or a rule-type parameter such as Best Execution or the execution delay. "
            "Every parameter travels the same steps - stage it in a profile, show the "
            "user what goes live, save and apply it in one step on their yes, read it "
            "back - so this recipe is the one to follow whatever the parameter is."
        ),
        "need": [
            "The bridge or gateway id (get_bridges, field `id`) and its status Online "
            "(get_bridge_statuses). Nothing can be staged for or applied to a bridge "
            "that is Offline: a configuration read answers a bare 500 and the hedging "
            "read a 404.",
            "For a per-symbol change, the core symbol's name exactly as the profile "
            "spells it. Without a symbol the value becomes the default, which covers "
            "every symbol the bridge serves.",
            "Which profile the change belongs in: \"Current state\" is the running "
            "configuration, so a change there goes live now, or not at all - as in "
            "the portal, it is saved and applied in one step. A change meant to wait "
            "goes into a custom profile (made on the Cloud portal), which holds it "
            "until someone applies or schedules it.",
            "The user's explicit yes before the apply: it reaches the live bridge, and "
            "the running configuration keeps no history - there is no one-click way "
            "back to what it held before.",
        ],
        "steps": [
            {
                "title": "The bridge and the profile",
                "tools": ["get_bridges", "get_bridge_statuses", "get_bridge_profiles"],
                "do": (
                    "get_bridges for the id and the type (MT4 or MT5), "
                    "get_bridge_statuses for the status, get_bridge_profiles for the "
                    "profiles. Note profileId, lastRevision and lastSavedRevision of "
                    "the profile you will change."
                ),
                "success": (
                    "The bridge is Online and you have the profile's three numbers. "
                    "lastRevision equal to lastSavedRevision means the profile holds "
                    "nothing staged."
                ),
                "notes": [
                    "The profile list carries the client's custom profiles of OTHER "
                    "bridges too: check each row's bridgeId before you use a profileId.",
                    "Every bridge has \"Current state\". Creating, cloning, renaming or "
                    "deleting a profile is not done here - it is the Cloud portal.",
                ],
            },
            {
                "title": "Read what is set now, and what is already staged",
                "tools": ["get_bridge_configuration"],
                "do": (
                    "get_bridge_configuration(bridge_id, parameters=[<the ones you "
                    "care about>], core_symbol_search=<symbol>) for the value in "
                    "force. Then the same call with view=\"Overrides\" and no symbol "
                    "filter: it lists the rows the profile holds that are not live."
                ),
                "success": (
                    "You know the current value, and whether the profile already holds "
                    "edits that are not yours."
                ),
                "notes": [
                    "Edits someone else staged go live together with yours at the "
                    "apply. If the Overrides view shows rows you did not make, stop and "
                    "ask the user before saving.",
                    "Defaults and per-symbol rows are read in one answer: `defaults` is "
                    "the value for every symbol, an item's own value overrides it.",
                ],
            },
            {
                "title": "Stage the change",
                "tools": ["update_bridge_parameter", "set_bridge_structured_parameter",
                          "set_bridge_symbol_liquidity_pool", "set_bridge_symbol_mapping"],
                "do": (
                    "A plain value - a markup, a spread, a volume, a list of groups - "
                    "goes through update_bridge_parameter(profile_id, parameter_type, "
                    "string_value, core_symbol): the value travels as text, and the "
                    "symbol is left out for the default. A rule-type parameter (Best "
                    "Execution, the execution delay, the price bands, spread betting, "
                    "the pool-to-group and pool-to-account mapping) is refused there "
                    "and goes through set_bridge_structured_parameter. The primary pool "
                    "and the MT4 names have tools of their own - "
                    "set_bridge_symbol_liquidity_pool and set_bridge_symbol_mapping."
                ),
                "success": (
                    "The answer's lastRevision is above lastSavedRevision, and the read "
                    "of step 2 shows the new value with the parameter named in "
                    "`unsaved`. Nothing has reached the bridge yet."
                ),
                "notes": [
                    "Once a row is staged, the Cloud marks the row's other overridden "
                    "values `unsaved` as well - the primary pool, say, which went live "
                    "long ago. That is the row being re-stated, not a second change: "
                    "the apply result names only what really changed.",
                    "A rule-type value sent through update_bridge_parameter is stored "
                    "as text and checked by nothing: it is staged without an error and "
                    "silently skipped at the apply. That is why the tool refuses those "
                    "types.",
                ],
            },
            {
                "title": "Ask, then save and apply in one step",
                "tools": ["apply_bridge_profile", "get_bridge_profile_apply_result",
                          "discard_bridge_profile_changes", "save_bridge_profile"],
                "do": (
                    "This is the step that changes the live bridge. Show the user every "
                    "staged value, old and new - the read of step 2 and its Overrides "
                    "view - and ask. On a no: discard_bridge_profile_changes("
                    "profile_id, lastSavedRevision), and the profile is as it was. On "
                    "their yes: apply_bridge_profile(bridge_id, profile_id, "
                    "revision=<lastRevision of step 3>, run_name) - "
                    "on \"Current state\" it saves that revision and deploys it in "
                    "one step (`saved` in the answer) - then "
                    "get_bridge_profile_apply_result(operation_id) for what it did. A "
                    "custom profile meant to wait: save_bridge_profile(bridge_id, "
                    "profile_id, revision=<lastRevision of step 3>) instead, no apply."
                ),
                "success": (
                    "counts.applied matches the parameters you changed, notApplied is "
                    "empty, and each item is status Success with its newValue."
                ),
                "notes": [
                    "A parameter the bridge refuses lands in notApplied with its "
                    "reason, while the rest of the run still went live.",
                    "Never save \"Current state\" on its own - save_bridge_profile "
                    "refuses it. Saved and not applied, the portal loses its Apply for "
                    "that bridge until an apply.",
                    "An apply of \"Current state\" deploys every staged edit of the "
                    "profile, a colleague's from the portal too: the Overrides view "
                    "lists them all, and the user is shown them all. The apply "
                    "refuses when the profile is no longer at the revision you name - "
                    "an edit staged or dropped after the user saw the values: read, "
                    "show and ask again.",
                    "The discard drops every staged edit too, so it refuses when the "
                    "profile holds ones that are not yours - `othersStaged` in a "
                    "write's answer says so beforehand. Then take back only your own: "
                    "reset_bridge_parameter(bridge_id, profile_id, parameter_type, "
                    "core_symbol), or, where the parameter held a staged value before "
                    "yours, stage that value again.",
                    "An apply creates a new revision of the profile. Never reuse a "
                    "revision number you read earlier - read it again.",
                    "Scheduling a profile to switch at a set time is not done here: "
                    "that is the Cloud portal.",
                ],
            },
            {
                "title": "Read it back from the running bridge",
                "tools": ["get_bridge_configuration"],
                "do": (
                    "get_bridge_configuration(bridge_id, core_symbol_search=<symbol>, "
                    "parameters=[<the parameter>]) with no profile_id: \"Current "
                    "state\", which the Cloud rebuilt from the running bridge after the "
                    "run."
                ),
                "success": (
                    "The new value is there, the parameter is named in `nonDefault`, "
                    "and no `unsaved` list is left on the row."
                ),
                "notes": [
                    "What a trader sees in Market Watch is the MT4/MT5 side: this read "
                    "proves the bridge holds the value, not that a terminal shows it.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["discard_bridge_profile_changes", "reset_bridge_parameter",
                          "delete_bridge_parameter", "export_bridge_profile"],
                "do": (
                    "Before the apply: discard_bridge_profile_changes(profile_id, "
                    "lastSavedRevision) drops every staged edit of the profile at once "
                    "- it refuses when some are not yours; "
                    "reset_bridge_parameter(bridge_id, profile_id, parameter_type, "
                    "core_symbol) undoes one. "
                    "After the apply: either set the old value again, or "
                    "delete_bridge_parameter(profile_id, parameter_type, core_symbol) "
                    "to drop the override so the default applies again - then ask and "
                    "apply once more, as in step 4."
                ),
                "success": (
                    "After a discard, lastRevision equals lastSavedRevision again. "
                    "After a delete and apply, the result names the parameter with "
                    "previousValue and no newValue, and the read of step 5 shows the "
                    "default again."
                ),
                "notes": [
                    "The running configuration keeps no history. Only an "
                    "export_bridge_profile taken BEFORE the change restores a whole "
                    "profile, so take one before a wide change.",
                    "A discard drops every staged edit of that profile, including "
                    "someone else's. Check the Overrides view first.",
                ],
            },
        ],
        "notHere": [
            "Registering an MT4 bridge or MT5 gateway, and creating, cloning, renaming "
            "or deleting a profile: the Cloud portal.",
            "Scheduling a bridge or gateway profile to switch at a time: the Cloud "
            "portal.",
            "The MT4/MT5 server's own settings - the symbol's digits, the execution "
            "type, the groups: the MetaTrader administrator.",
            "What price a trader sees: the MT4/MT5 terminal.",
        ],
    },
    "bridge_ab_book": {
        "title": "Send orders to the A-book or the B-book (hedging multipliers)",
        "useWhen": (
            "Orders of a group, an account or a symbol have to be passed to the "
            "liquidity provider (A-book), kept internal (B-book), or split between the "
            "two on an MT4 bridge or MT5 gateway."
        ),
        "need": [
            "The bridge or gateway id, and its status Online: an Offline bridge "
            "answers the hedging read 404 \"Configuration for bridge with id=N not "
            "found\".",
            "The multiplier in percent: 0 sends the order to the B-book, 100 to the "
            "A-book, and a value between splits it - that share goes to the LP and the "
            "rest stays internal.",
            "Which kind of rule it is: by group (with symbols and a volume range), by "
            "login, or by the account's colour, country or comment. A rule by login, "
            "colour, country or comment overrules the group rule for that account.",
            "The user's explicit yes: this write reaches the running bridge at once - "
            "no staging, no save, no apply, and no undo but the old values.",
        ],
        "steps": [
            {
                "title": "Read the rules in force, and keep the answer",
                "tools": ["get_bridge_hedging"],
                "do": (
                    "get_bridge_hedging(bridge_id). Keep the whole answer: it is the "
                    "only way back, since nothing here is versioned."
                ),
                "success": (
                    "Five lists - login, colour, country, comment, group - as they are "
                    "in effect on the running bridge. Empty lists mean no rule of that "
                    "kind, not that hedging is off."
                ),
                "notes": [
                    "objectHash and __hash are the Cloud's own; they may be sent back "
                    "and are ignored.",
                    "This reads the running bridge, not a profile: hedging does not "
                    "travel the profile route at all.",
                ],
            },
            {
                "title": "The account's colour, country or comment, if the rule uses one",
                "where": "the user, in the MT4 or MT5 Manager (Personal tab of the account)",
                "do": (
                    "A rule by colour, country or comment matches what MetaTrader holds "
                    "on the account. Ask the user to set it there first, and to tell "
                    "you the exact value."
                ),
                "success": (
                    "The account carries the colour, country or comment the rule will "
                    "name. A rule for a value no account carries changes nothing and "
                    "reports no error."
                ),
            },
            {
                "title": "Write the kind of rule, whole",
                "tools": ["set_bridge_hedging"],
                "do": (
                    "set_bridge_hedging. Take that kind's list from step 1, add or "
                    "change your rule in it, "
                    "and pass the WHOLE list: what you leave out is deleted. A kind you "
                    "do not pass at all is kept as it is. The fields per kind: group "
                    "{includedGroups, excludedGroups, coreSymbols or null for every "
                    "symbol, minVolume, maxVolume in lots, hedgingMultiplier}; login "
                    "{logins, coreSymbols, hedgingMultiplier}; colour {colour, "
                    "hedgingMultiplier} on MT4; country {country, coreSymbols, "
                    "hedgingMultiplier}; comment {login = the comment itself, which "
                    "has to be a whole number - no other text can be given, "
                    "coreSymbols, hedgingMultiplier}."
                ),
                "success": (
                    "{status: 202, ok: true} - the Cloud sends no body. The rule is "
                    "live from that moment."
                ),
                "notes": [
                    "Refused as a whole, nothing written (400): the same login, colour, "
                    "country or comment twice; group rules that overlap on symbol, "
                    "volume and groups; minVolume above maxVolume.",
                    "The kinds are written one after another, so an error partway "
                    "leaves the kinds already written changed. After any error, read "
                    "the rules again before deciding anything.",
                    "A group name is written as MetaTrader spells it, the whole path "
                    "included on MT5.",
                ],
            },
            {
                "title": "Read the rules back",
                "tools": ["get_bridge_hedging"],
                "do": "get_bridge_hedging(bridge_id) again.",
                "success": (
                    "Your rule is in its kind's list with the multiplier, the symbols "
                    "and the volume range you meant, and the other kinds are unchanged."
                ),
                "notes": [
                    "An order whose volume falls outside every rule's range is not "
                    "left unrouted: it is B-booked.",
                ],
            },
            {
                "title": "A split multiplier needs a volume increment the LP accepts",
                "tools": ["get_bridge_configuration", "update_bridge_parameter"],
                "do": (
                    "For a multiplier that is neither 0 nor 100, read the A-book volume "
                    "increment of the symbols the rule covers - "
                    "get_bridge_configuration(bridge_id, "
                    "parameters=[\"aBookVolumeIncrement\"]) - and set it with "
                    "update_bridge_parameter, parameter_type "
                    "\"Mt5ABookVolumeIncrement\" on an MT5 gateway or "
                    "\"Mt4ABookVolumeIncrement\" on an MT4 bridge, to a step the LP "
                    "accepts. No tool reads that step: ask the user, who has it from "
                    "the LP."
                ),
                "success": (
                    "The increment is a step the LP takes, so the hedged share of a "
                    "split order is a volume it can fill."
                ),
                "notes": [
                    "Skip this step for a multiplier of 0 or 100: nothing is split.",
                    "That parameter is staged, saved and applied like any other: "
                    "get_recipe(\"bridge_profile_change\") has the order.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["set_bridge_hedging"],
                "do": (
                    "set_bridge_hedging with the kind's list exactly as step 1 "
                    "returned it. An empty list clears that kind."
                ),
                "success": "get_bridge_hedging shows what step 1 showed.",
            },
        ],
        "notHere": [
            "Which orders actually went to the A-book: the trade and order reports.",
            "Creating the MT4/MT5 groups and accounts, and setting an account's colour, "
            "country or comment: MetaTrader.",
            "Coverage accounts, exposure hedging and the MT5 Coverage plugin: a "
            "separate feature with its own tools.",
            "A/B book rules of a FIX session: get_recipe(\"fix_session_ab_book\").",
        ],
    },
    "mt4_symbol_mapping": {
        "title": "Serve one core symbol under several MT4 names",
        "useWhen": (
            "An MT4 bridge has to publish one core symbol to MT4 under more than one "
            "name - a raw-spread name and a standard name on the same liquidity, say - "
            "or one name that carries a markup, a spread floor or a volume increment of "
            "its own."
        ),
        "need": [
            "The bridge is an MT4 bridge. An MT5 gateway has no such mapping: it serves "
            "the core symbol under its own name, and the tool refuses the call.",
            "The core symbol already has a row in the bridge's profile, which means it "
            "is in a liquidity pool. If it has none, the symbol is not set up yet: "
            "get_recipe(\"mt5_symbol_quotes\") is that journey.",
            "The MT4 names, spelt exactly as the securities are named on the MT4 "
            "server.",
            "That the list is the whole set of MT4 names for that symbol: a name you "
            "leave out stops being served.",
        ],
        "steps": [
            {
                "title": "The bridge is MT4 and the symbol is in the profile",
                "tools": ["get_bridges", "get_bridge_configuration"],
                "do": (
                    "get_bridges for the type, then "
                    "get_bridge_configuration(bridge_id, core_symbol_search=<symbol>, "
                    "parameters=[\"takerSymbolMapping\", \"virtualLiquidityPool\"]). "
                    "Note profile.profileId and profile.lastRevision."
                ),
                "success": (
                    "The type is MT4, the row exists with isActive true and a primary "
                    "pool, and you can see the mapping it has now: an empty "
                    "symbolMappings list means MT4 gets the symbol under its core name."
                ),
                "notes": [
                    "No row for the symbol: the profile lists only symbols that are in "
                    "a pool - the mapping cannot be set before that.",
                ],
            },
            {
                "title": "Stage the whole new list of MT4 names",
                "tools": ["set_bridge_symbol_mapping"],
                "do": (
                    "set_bridge_symbol_mapping(bridge_id, profile_id, core_symbol, "
                    "mt_symbols). Each entry is a plain name, or {takerSymbol, "
                    "bidMarkup, askMarkup, minSpread, maxSpread, aBookVolumeIncrement, "
                    "totalVolumeIncrement} - markups and spreads in points, increments "
                    "in whole lots. The list replaces the current mapping, so carry "
                    "over every name that must stay."
                ),
                "success": (
                    "staged true, and `after` lists every name with its fields - the "
                    "ones you did not give read null. The profile's lastRevision is "
                    "above lastSavedRevision."
                ),
                "notes": [
                    "A `warning` names a setting the old mapping had that the new list "
                    "gives to no name: the Cloud keeps it for the names it was set for. "
                    "To start clean, delete the mapping first, then set it.",
                    "Refused before anything is sent: a bridge that is not MT4, a "
                    "profile of another bridge, a symbol the profile does not list, an "
                    "empty list, a name given twice, a minSpread above the maxSpread.",
                    "The mapping's markup and spread are applied ON TOP of the core "
                    "symbol's own pricing, not instead of it.",
                ],
            },
            {
                "title": "Ask, then save and apply in one step",
                "tools": ["apply_bridge_profile", "get_bridge_profile_apply_result",
                          "discard_bridge_profile_changes", "reset_bridge_parameter"],
                "do": (
                    "Show the user the names and settings that go live, and ask. On "
                    "their yes: apply_bridge_profile(bridge_id, profile_id, "
                    "revision=<lastRevision of step 2>) - on "
                    "\"Current state\" it saves that revision and deploys it in "
                    "one step - and get_bridge_profile_apply_result(operation_id). On a "
                    "no: discard_bridge_profile_changes(profile_id, lastSavedRevision); "
                    "when it refuses because the profile holds staged edits that are "
                    "not yours, reset_bridge_parameter(bridge_id, profile_id, "
                    "\"MtSymbolNames\", core_symbol) takes back yours alone."
                ),
                "success": (
                    "The apply result names the symbol with parameterType MtSymbolNames "
                    "and status Success, and notApplied is empty. Its newValue is the "
                    "names joined by a caret, not a list - \"NAME1^NAME2\" for two "
                    "names."
                ),
                "notes": [
                    "The steps and their traps are the same as in "
                    "get_recipe(\"bridge_profile_change\"): read it if an apply reports "
                    "something unexpected.",
                    "A read of the configuration does not tell an applied mapping from "
                    "one that is only staged: both come back as the same symbolMappings "
                    "list. The apply result is the evidence. Before the apply the row "
                    "also carries takerSymbolMapping in `unsaved` and the profile's "
                    "lastRevision is above lastSavedRevision.",
                ],
            },
            {
                "title": "The MT4 server has a security for every mapped name",
                "where": "the user, in the MT4 administrator",
                "do": (
                    "Each mapped name needs a security on the MT4 server, with the same "
                    "number of digits as the core symbol's decimal places."
                ),
                "success": (
                    "The securities exist and quotes arrive under each mapped name. A "
                    "name the MT4 server does not have simply gets nothing."
                ),
            },
            {
                "title": "The way back",
                "tools": ["discard_bridge_profile_changes", "delete_bridge_parameter",
                          "apply_bridge_profile"],
                "do": (
                    "Before the apply: discard_bridge_profile_changes(profile_id, "
                    "lastSavedRevision). After the apply: "
                    "delete_bridge_parameter(profile_id, \"MtSymbolNames\", "
                    "core_symbol), then, on the user's yes, apply_bridge_profile again, "
                    "with the lastRevision that delete returned."
                ),
                "success": (
                    "The apply result names MtSymbolNames with status Success and the "
                    "previousValue, the mapping reads as an empty symbolMappings list, "
                    "and MT4 gets the symbol under its core name again."
                ),
                "notes": [
                    "A mapping is six parameters, not one: the names and the five "
                    "mapping-level settings (markups, the two spreads, the two volume "
                    "increments). delete_bridge_parameter removes them together and "
                    "answers deletedTogether, and the apply then lists all six - the "
                    "five that were never set come back status Skip, \"already absent "
                    "in the configuration\". That is the removal working, not a "
                    "failure; counts.applied is 1 and counts.unchanged 5.",
                ],
            },
        ],
        "notHere": [
            "The same on an MT5 gateway: there is no mapping there - MT5 serves the "
            "core symbol's own name.",
            "Creating the security on the MT4 server: the MT4 administrator.",
            "Which of the mapped names goes A-book or B-book: "
            "get_recipe(\"bridge_ab_book\").",
        ],
    },
    "fix_session_set_change": {
        "title": "Change what a FIX client is served: a symbol, its source, its pricing",
        "useWhen": (
            "A FIX client of a FIX server has to get a symbol, or a setting of a symbol "
            "it already gets has to change: the pool that quotes and fills it, a "
            "markup, a spread, the hedging multiplier, price bands, the execution "
            "delay, the pool routing. A client's quote and trade sessions form one "
            "session set, and these settings live in the set's profile. Every one of "
            "them travels the same steps - stage it in the profile, show the user what "
            "goes live, save and apply it in one step on their yes, read it back."
        ),
        "need": [
            "The session set already exists. This server cannot create a set or its "
            "sessions: that is done on the Cloud portal.",
            "The set id (get_fix_session_sets, field `id`; each set lists its sessions "
            "by senderCompId).",
            "The symbol's name exactly as the set spells it - `fixSymbol`, the name "
            "the FIX client sees. Without a symbol a value becomes the set's default, "
            "which covers every symbol that has no value of its own.",
            "Which profile the change belongs in: \"Current state\" is the running "
            "configuration, so a change there goes live now, or not at all - as in "
            "the portal, it is saved and applied in one step. A change meant to wait "
            "goes into a custom profile - a copy, get_recipe(\"fix_profile_schedule\") "
            "- which holds it until someone applies or schedules it.",
            "The user's explicit yes before the apply: it changes the live sessions at "
            "once, and the running configuration keeps no history.",
        ],
        "steps": [
            {
                "title": "The session set and the profile",
                "tools": ["get_fix_session_sets", "get_fix_session_set_profiles"],
                "do": (
                    "get_fix_session_sets for the set id, "
                    "get_fix_session_set_profiles(fix_session_set_id) for the "
                    "profiles. Note profileId, lastRevision and lastSavedRevision of "
                    "the profile you will change."
                ),
                "success": (
                    "You have the set id and the profile's three numbers. lastRevision "
                    "equal to lastSavedRevision means the profile holds nothing staged."
                ),
                "notes": [
                    "A set with no profile yet answers an empty list: the first "
                    "get_fix_session_set_configuration creates \"Current state\".",
                    "A set missing from the list is usually the role of the access "
                    "token: get_faq(\"empty_list\").",
                ],
            },
            {
                "title": "Read what the set serves, and what is already staged",
                "tools": ["get_fix_session_set_configuration"],
                "do": (
                    "get_fix_session_set_configuration(fix_session_set_id, "
                    "with_source=True) lists the symbols the set quotes or trades: "
                    "each row has its fixSymbol, its source and the values that differ "
                    "from the default, and `defaults` holds the values of the whole "
                    "set. Then the same call with view=\"Overrides\": the rows the "
                    "profile changes that are not live."
                ),
                "success": (
                    "You know the symbol's fixSymbol, the value in force, and whether "
                    "the profile already holds edits that are not yours."
                ),
                "notes": [
                    "Without with_source=True the answer lists every symbol the client "
                    "has - thousands - not the ones this set serves.",
                    "Edits someone else staged go live together with yours at the "
                    "apply. If the Overrides view shows rows you did not make, stop and "
                    "ask the user before saving.",
                ],
            },
            {
                "title": "Stage the change",
                "tools": ["update_fix_session_set_parameter",
                          "set_fix_session_set_structured_parameter",
                          "set_fix_session_set_symbol_source"],
                "do": (
                    "A plain value - the hedging multiplier, the A-book volume "
                    "increment, the two negative-spread switches - goes through "
                    "update_fix_session_set_parameter(profile_id, parameter_type, "
                    "string_value, core_symbol): the value travels as text and "
                    "core_symbol is the row's fixSymbol. A markup, a spread, the "
                    "execution delay, price bands and the pool routing are refused "
                    "there and go through set_fix_session_set_structured_parameter. "
                    "The source of a symbol - the pool that quotes and fills it in "
                    "each session - goes through set_fix_session_set_symbol_source; a "
                    "name the set does not serve yet adds the symbol to the set."
                ),
                "success": (
                    "The answer's lastRevision is above lastSavedRevision. The "
                    "structured write and the source write also return `after`, read "
                    "back from the new revision. Nothing has reached the FIX server "
                    "yet."
                ),
                "notes": [
                    "A write with no symbol changes the default of the whole set. "
                    "update_fix_session_set_parameter says where the value went in "
                    "`scope`; the structured write wants core_symbol given every time, "
                    "null for the default, so that a forgotten argument is an error "
                    "and not a wider write.",
                    "The Cloud does not check the symbol's name. A name the set does "
                    "not serve is staged without a word and skipped at the apply "
                    "(\"Symbol source is not set.\"): copy fixSymbol from step 2.",
                    "A markup or a spread is a set of rules per client group and per "
                    "session, not one number: one number means every client in both "
                    "sessions, and it replaces the rules that were there. A symbol "
                    "that gets a markup of its own stops following the default's "
                    "rules per client group. The minimum and maximum spread exist per "
                    "symbol only.",
                    "Many values at once: export_fix_session_set_profile writes the "
                    "profile to an Excel file, the user edits it, and "
                    "import_fix_session_set_profile stages the changed cells - with "
                    "dry_run=True first, to see what it would change.",
                ],
            },
            {
                "title": "Ask, then save and apply in one step",
                "tools": ["apply_fix_session_set_profile", "get_operation_status",
                          "get_fix_session_set_apply_result",
                          "discard_fix_session_set_profile_changes"],
                "do": (
                    "This is the step that changes the live sessions. Show the user "
                    "every staged value, old and new - the Overrides view of step 2 - "
                    "and ask. On a no: discard_fix_session_set_profile_changes("
                    "fix_session_set_id, profile_id), and the profile is as it was. On "
                    "their yes: apply_fix_session_set_profile(fix_session_set_id, "
                    "profile_id, revision=<lastRevision of step 3>, run_name) - on "
                    "\"Current state\" it saves that revision and deploys it in one "
                    "step (`saved` in the answer) - then "
                    "get_operation_status(operation_id) until it is Completed or "
                    "Failed, and get_fix_session_set_apply_result(operation_id) for "
                    "what the run did to each parameter."
                ),
                "success": (
                    "counts.applied matches the parameters you changed, notApplied is "
                    "empty, and each item is status Success with its newValue."
                ),
                "notes": [
                    "Completed says the run ended, not that every value landed: a "
                    "malformed value and a parameter of a symbol the set does not "
                    "serve are skipped inside a Completed run and listed in "
                    "notApplied with the reason.",
                    "Never save \"Current state\" on its own - "
                    "save_fix_session_set_profile refuses it. Saved and not applied, the "
                    "portal loses its Apply for that set until an apply.",
                    "An apply of \"Current state\" deploys every staged edit of the "
                    "profile, a colleague's from the portal too: the Overrides view "
                    "lists them all, and the user is shown them all. The apply "
                    "refuses when the profile is no longer at the revision you name - "
                    "an edit staged or dropped after the user saw the values: read, "
                    "show and ask again.",
                    "The discard drops every staged edit too, so it refuses when the "
                    "profile holds ones that are not yours - `othersStaged` in a "
                    "write's answer says so beforehand. Then take back only your own: "
                    "reset_fix_session_set_parameter(fix_session_set_id, profile_id, "
                    "parameter_type, core_symbol), or, where the parameter held a "
                    "staged value before yours, stage that value again.",
                    "An apply is not idempotent: every call starts another run. After "
                    "a timeout look at get_fix_session_set_past_runs before repeating "
                    "it.",
                    "After a run on \"Current state\" the Cloud rebuilds that profile "
                    "from the running FIX server: its revision numbers are new. Read "
                    "the profile again before the next write.",
                ],
            },
            {
                "title": "Read it back",
                "tools": ["get_fix_session_set_configuration"],
                "do": (
                    "get_fix_session_set_configuration(fix_session_set_id, "
                    "core_symbol_search=<fixSymbol>, with_source=True) for the value "
                    "now in force, and once more with view=\"Overrides\"."
                ),
                "success": (
                    "The row carries the new value, and on \"Current state\" the "
                    "Overrides view is empty again."
                ),
                "notes": [
                    "This read proves the FIX server holds the value, not that the "
                    "client's application shows it: the price a FIX client receives "
                    "is checked on the client's side.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["reset_fix_session_set_parameter",
                          "discard_fix_session_set_profile_changes",
                          "delete_fix_session_set_parameter"],
                "do": (
                    "Before the apply: reset_fix_session_set_parameter("
                    "fix_session_set_id, profile_id, parameter_type, core_symbol) "
                    "undoes one staged edit, "
                    "discard_fix_session_set_profile_changes(fix_session_set_id, "
                    "profile_id) every one - it refuses when some are not yours. "
                    "After the apply: either set the old value "
                    "again, or delete_fix_session_set_parameter(profile_id, "
                    "parameter_type, core_symbol) to drop the symbol's own value so "
                    "the default applies again - then ask and apply once more, as in "
                    "step 4."
                ),
                "success": (
                    "After a reset, `after` in the answer shows the value in force "
                    "again and the Overrides view no longer lists the edit. After a "
                    "discard the answer says discarded true and lastRevision equals "
                    "lastSavedRevision again. After a delete and apply, the "
                    "apply result lists the row with status Success and its "
                    "previousValue, with no newValue, and the read of step 5 shows the "
                    "row without a value of its own: the default applies."
                ),
                "notes": [
                    "A reset is a revision of its own: lastRevision stays above "
                    "lastSavedRevision after it, although no edit is left. The "
                    "Overrides view of step 2 tells whether anything is still staged.",
                    "delete_fix_session_set_parameter is not an undo of a staged edit: "
                    "it stages the removal of the value. For the type "
                    "VirtualLiquidityPool - the symbol's source - the apply takes the "
                    "symbol out of the client's sessions.",
                    "The running configuration keeps no history. Only an "
                    "export_fix_session_set_profile taken BEFORE the change restores a "
                    "whole profile, so take one before a wide change.",
                    "A discard drops every staged edit of that profile, including "
                    "someone else's. Check the Overrides view first.",
                ],
            },
        ],
        "notHere": [
            "Creating, copying, enabling, disabling or deleting a session set or a "
            "session, a session's password and its allowed IP addresses: the Cloud "
            "portal.",
            "Routing a client's trades through the margin check of an MT4 or MT5 "
            "server: the margin account and the plugin on that server are set up "
            "outside this server.",
            "A parameter of one session that is not part of the profile - the market "
            "data throttle, the tag that carries the client's account and group: "
            "get_recipe(\"fix_session_parameter\"); it is written to the running FIX "
            "server at once.",
            "Which orders go A-book or B-book by account or by group: "
            "get_recipe(\"fix_session_ab_book\").",
            "The price the FIX client receives: the client's own application.",
        ],
    },
    "fix_profile_schedule": {
        "title": "Switch a FIX client's settings at a set time (a profile on a schedule)",
        "useWhen": (
            "Settings of a FIX client's session set have to change at a set time - "
            "once at a date, or regularly: wider markups over a news release or the "
            "weekend, another routing at night. The values go into a named profile of "
            "the set, and a schedule applies that profile when it fires, with nobody "
            "approving it at that moment."
        ),
        "need": [
            "The session set's id (get_fix_session_sets, field `id`).",
            "What has to change, for which symbols - and the values to return to "
            "afterwards. A profile that fired stays in force until something else "
            "changes the same settings: nothing switches back by itself, so a time "
            "window needs a second profile and a second schedule for its end.",
            "The time and the time zone it is meant in.",
            "The user's explicit yes before the schedule is made: from then on the "
            "live sessions change at the set time without anyone being asked again.",
        ],
        "steps": [
            {
                "title": "A named profile",
                "tools": ["get_fix_session_set_profiles", "clone_fix_session_set_profile"],
                "do": (
                    "get_fix_session_set_profiles(fix_session_set_id) for the profiles "
                    "the set has. \"Current state\" cannot be scheduled: "
                    "clone_fix_session_set_profile(fix_session_set_id, profile_id, "
                    "name) makes a named copy of it, or of another profile."
                ),
                "success": (
                    "cloned true, with the copy's profileId. Its lastRevision equals "
                    "lastSavedRevision: a copy is saved at once."
                ),
                "notes": [
                    "A profile is a set of changes over the running configuration. A "
                    "copy of \"Current state\" with nothing staged holds no change of "
                    "its own, so applying it would change nothing until step 2 puts "
                    "values in.",
                    "The copy takes the source's saved revision: edits staged and not "
                    "saved are left out, and the answer says so in stagedLeftOut.",
                ],
            },
            {
                "title": "Put the values into the profile and save it",
                "tools": ["update_fix_session_set_parameter",
                          "set_fix_session_set_structured_parameter",
                          "save_fix_session_set_profile",
                          "get_fix_session_set_profile_details"],
                "do": (
                    "Stage each value with the copy's profile_id - "
                    "update_fix_session_set_parameter for a plain value, "
                    "set_fix_session_set_structured_parameter for a markup, a spread "
                    "or another rule-type one - then "
                    "save_fix_session_set_profile(fix_session_set_id, profile_id, "
                    "revision=<lastRevision of the last write>) - a copy may be saved "
                    "and wait, unlike \"Current state\". Read "
                    "get_fix_session_set_profile_details(profile_id) for what the "
                    "profile will send."
                ),
                "success": (
                    "saved true, and `changes` of the details names exactly the "
                    "symbols and parameters you put in - nothing else."
                ),
                "notes": [
                    "Which tool takes which parameter, and the traps of a write "
                    "without a symbol: get_recipe(\"fix_session_set_change\"), step 3.",
                    "`changes` shows a value as the Cloud stores it, and a volume is "
                    "stored scaled: an increment of 2 lots reads as 2 followed by "
                    "eight zeros. The value in force, as you sent it, is in "
                    "get_fix_session_set_configuration.",
                    "The schedule applies the revision that is SAVED at the moment it "
                    "fires. An edit staged and not saved is left out; a save made after "
                    "the schedule was created is what fires.",
                ],
            },
            {
                "title": "Schedule it",
                "tools": ["schedule_fix_session_set_profile"],
                "do": (
                    "Take the user's yes first. schedule_fix_session_set_profile("
                    "fix_session_set_id, profile_id, run_at=\"YYYY-MM-DDTHH:MM\", "
                    "timezone, run_name) for one run; cron=\"minute hour day-of-month "
                    "month day-of-week\" in place of run_at for a recurring one."
                ),
                "success": (
                    "scheduled true with an operationId - that is the schedule's id. "
                    "Its entry reads status Pending, and for one run nextExecution "
                    "holds the firing time in UTC."
                ),
                "notes": [
                    "run_at and cron are wall-clock time in `timezone`, UTC unless you "
                    "give a zone name; a refusal lists the names the Cloud takes.",
                    "One run is stored as a cron with a year in it. For a recurring "
                    "cron the Cloud leaves nextExecution empty: read the cron and the "
                    "zone instead.",
                    "The schedule is on from the moment it is made. To change its time "
                    "or profile later, call the tool again with operation_id=<the "
                    "schedule's id>: it keeps its id.",
                ],
            },
            {
                "title": "After it fired: what it changed",
                "tools": ["get_fix_session_set_schedules", "get_fix_session_set_past_runs",
                          "get_fix_session_set_apply_result",
                          "get_fix_session_set_configuration"],
                "do": (
                    "get_fix_session_set_schedules(fix_session_set_id) lists what "
                    "fires when. After the time has passed, "
                    "get_fix_session_set_past_runs(fix_session_set_id) lists the run "
                    "under the schedule's run name; pass its operationId to "
                    "get_fix_session_set_apply_result, then read "
                    "get_fix_session_set_configuration(fix_session_set_id, "
                    "core_symbol_search=<fixSymbol>, with_source=True) for the value "
                    "in force."
                ),
                "success": (
                    "The run is Completed, counts.applied matches what the profile "
                    "holds, notApplied is empty, and the configuration shows the new "
                    "values."
                ),
                "notes": [
                    "A schedule for one run leaves get_fix_session_set_schedules once "
                    "it has fired. Its run in get_fix_session_set_past_runs carries "
                    "the schedule's own operationId, so the id the scheduling call "
                    "returned reads the result directly.",
                    "A recurring schedule stays in the list, and every firing is a run "
                    "with an operationId of its own, not the schedule's. The schedule's "
                    "entry names the newest one in lastExecutedOperationId and its time "
                    "in previousExecution.",
                    "Completed says the run ended, not that every value landed: "
                    "notApplied of the apply result names what did not, with the "
                    "reason.",
                    "newValue of a result row is the value as the Cloud stores it, "
                    "scaled like `changes` in step 2. A symbol that had no value of "
                    "its own before the run has no previousValue.",
                    "An access token without an admin role sees only the schedules and "
                    "the runs its own user made.",
                ],
            },
            {
                "title": "Pause, resume, remove - and the way back",
                "tools": ["set_fix_session_set_schedule_enabled",
                          "delete_fix_session_set_schedule",
                          "delete_fix_session_set_profile"],
                "do": (
                    "set_fix_session_set_schedule_enabled(operation_id, False) keeps "
                    "the schedule and stops it from firing; True sets it going again. "
                    "delete_fix_session_set_schedule(operation_id) removes it. "
                    "delete_fix_session_set_profile(fix_session_set_id, profile_id) "
                    "shows what would go with the profile, and with confirm=True "
                    "deletes it together with its schedules."
                ),
                "success": (
                    "Switched off, the schedule reads status Disabled and has no "
                    "nextExecution; switched on, Pending with its nextExecution again. "
                    "Deleting a schedule answers deleted true with the schedule as it "
                    "was listed, and the schedule list no longer has it. Deleting the "
                    "profile answers deleted true, schedulesBefore with the schedules "
                    "that went with it and profilesLeft with the profiles the set "
                    "still has."
                ),
                "notes": [
                    "Pausing, deleting a schedule or deleting a profile changes "
                    "nothing on the FIX server: what a run already applied stays "
                    "applied. To go back, put the earlier values live - through "
                    "\"Current state\" (get_recipe(\"fix_session_set_change\")) or "
                    "through a second profile that holds them.",
                    "A deleted profile cannot be brought back, and a deleted schedule "
                    "cannot be switched on again: it has to be made anew. A schedule "
                    "deleted before it fired stays in the past runs as a row with "
                    "status Canceled and no `started`: nothing was applied.",
                    "A one-run schedule that was switched off when its time passed "
                    "cannot be switched on: delete it and make a new one.",
                ],
            },
        ],
        "notHere": [
            "Creating the session set or its sessions: the Cloud portal.",
            "A schedule for an MT4 bridge or MT5 gateway profile: the Cloud portal.",
            "Applying a profile now and not at a set time: "
            "get_recipe(\"fix_session_set_change\"), step 5.",
        ],
    },
    "fix_session_parameter": {
        "title": "Change a parameter of one FIX session (live at once)",
        "useWhen": (
            "One session of a FIX client needs a parameter of its own set, changed or "
            "removed: the FIX tag that carries the client's account and group, the "
            "market data throttle of a quote session, the settlement date in execution "
            "reports, a delay before orders are passed on. These parameters belong to a "
            "single session, not to the session set's profile, and a write reaches the "
            "running FIX server at once - no staging, no save, no apply."
        ),
        "need": [
            "The FIX server's internal id and the session's senderCompId (step 1). A "
            "client has a quote session and a trade session, and most of these "
            "parameters work on one of the two only.",
            "The parameter's exact name, its type and the format of its value, from "
            "the Your Bourse user guide: the Cloud checks none of the three.",
            "The user's explicit yes before the write: it is live at once, and the "
            "only undo is the value read in step 2.",
        ],
        "steps": [
            {
                "title": "The FIX server and the session",
                "tools": ["get_fix_sessions_by_taker"],
                "do": (
                    "get_fix_sessions_by_taker() lists the client sessions of the FIX "
                    "servers. Take takerId - the FIX server's internal id, passed as "
                    "fix_server_id - and the session's senderCompId; fixSessionType "
                    "says whether it is the quote, the trade or the STP session."
                ),
                "success": (
                    "You have the short internal id of the FIX server and the "
                    "senderCompId of the session the parameter belongs to."
                ),
                "notes": [
                    "takerSenderId, the long component id, is not accepted as "
                    "fix_server_id: 404 \"FIX server not found\".",
                    "A FIX server missing from the list is usually the role of the "
                    "access token: get_faq(\"empty_list\").",
                ],
            },
            {
                "title": "Read every parameter, and keep the answer",
                "tools": ["get_fix_session_parameters"],
                "do": (
                    "get_fix_session_parameters(fix_server_id, sender_comp_id). Keep "
                    "the whole answer: nothing here is versioned, so it is the only "
                    "way back."
                ),
                "success": (
                    "A list of {name, type, value, isKnownParameter}: you know whether "
                    "the parameter is there already, and its type and value if it is."
                ),
                "notes": [
                    "isKnownParameter true marks a parameter of the session set's "
                    "profile - a markup, the hedging multiplier, the volume increment. "
                    "Change those through get_recipe(\"fix_session_set_change\"): a "
                    "direct write goes round the profile, and the next apply may "
                    "overwrite it.",
                    "A parameter that is not listed is not set: the FIX server's own "
                    "default applies. A password reads as ***.",
                ],
            },
            {
                "title": "Write the parameter",
                "tools": ["update_fix_session_parameter"],
                "do": (
                    "Take the user's yes first. update_fix_session_parameter("
                    "fix_server_id, sender_comp_id, name, value) for a parameter the "
                    "session already has: the tool keeps its type. One the session "
                    "does not have yet needs param_type as well - String, Integer, "
                    "Boolean, Double or Password. A password is a secret: ask the user "
                    "whether it may pass through this chat before you take it."
                ),
                "success": (
                    "{httpStatus: 202, ok: true} with sentType, the type that was "
                    "sent; the Cloud sends no body. The value is on the running FIX "
                    "server from that moment."
                ),
                "notes": [
                    "The Cloud checks neither the name nor the value: a misspelt name "
                    "creates a new parameter that nothing reads, and a value in the "
                    "wrong format is stored as it is. Copy the name from the user "
                    "guide, letter case included.",
                    "A new parameter without param_type is refused, and nothing is "
                    "sent.",
                    "The user guide's list. Trade session: ClientAccountGroupTag "
                    "(Integer) - the number of the FIX tag in which the client's "
                    "orders carry <account>-<order>-<group>; AddSettlementDate "
                    "(Boolean); ExecutionDelay (String, <min>-<max> in milliseconds). "
                    "Quote session: MarketDataThrottling (String, "
                    "<milliseconds>:<updates>); MarketDataFullRefreshInterval "
                    "(Integer, seconds). Some of them exist for certain kinds of "
                    "session only: the user guide says which.",
                    "A change takes effect at once, with no restart, unless the user "
                    "guide says otherwise for that parameter.",
                ],
            },
            {
                "title": "Read it back",
                "tools": ["get_fix_session_parameters"],
                "do": "get_fix_session_parameters(fix_server_id, sender_comp_id) again.",
                "success": (
                    "The parameter is listed with the type and the value you sent, and "
                    "the others are as step 2 showed them."
                ),
                "notes": [
                    "This proves the FIX server holds the value. What the client's "
                    "application then receives - throttled quotes, a settlement date - "
                    "is seen on the client's side.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["update_fix_session_parameter", "delete_fix_session_parameter"],
                "do": (
                    "A parameter that was there at step 2: "
                    "update_fix_session_parameter with the value kept then. One that "
                    "was not: delete_fix_session_parameter(fix_server_id, "
                    "sender_comp_id, name), and the FIX server's own default applies "
                    "again."
                ),
                "success": (
                    "{httpStatus: 202, ok: true}, and the read of step 4 shows what "
                    "step 2 showed."
                ),
                "notes": [
                    "A delete of a name the session does not have sends nothing and "
                    "answers ok false with the names that are there: the Cloud itself "
                    "would accept it and delete nothing. The name is matched exactly, "
                    "letter case included.",
                ],
            },
        ],
        "notHere": [
            "Creating, enabling, disabling or deleting a session, its password and "
            "its allowed IP addresses: the Cloud portal.",
            "Settings per symbol - the source, markups, spreads, price bands: "
            "get_recipe(\"fix_session_set_change\").",
            "A/B book rules of the session: get_recipe(\"fix_session_ab_book\").",
            "The sessions of a liquidity provider: these tools take the client "
            "sessions of a FIX server only.",
            "What the client's application sends in a tag and what it receives: the "
            "client's side.",
        ],
    },
    "fix_session_ab_book": {
        "title": "Send a FIX client's orders to the A-book or the B-book (hedging multipliers)",
        "useWhen": (
            "Orders that arrive through a FIX client's trade session have to be passed "
            "to the liquidity provider (A-book), kept internal (B-book) or split "
            "between the two - by the client's account, or by its group, the symbol "
            "and the volume."
        ),
        "need": [
            "The FIX server's internal id and the TRADE session's senderCompId - "
            "takerId and senderCompId of get_fix_sessions_by_taker. A quote session "
            "takes no orders: its rule lists read empty.",
            "The multiplier in percent: 0 sends the order to the B-book, 100 to the "
            "A-book, and a value between splits it - that share goes to the LP and the "
            "rest stays internal.",
            "The account and the group a rule names are the client's own: the values "
            "its system sends in every order. They are not Your Bourse accounts or "
            "groups.",
            "The user's explicit yes: this write reaches the running FIX server at "
            "once - no staging, no save, no apply, and no undo but the lists read "
            "first.",
        ],
        "steps": [
            {
                "title": "The tag that carries the account and the group",
                "tools": ["get_fix_session_parameters"],
                "do": (
                    "get_fix_session_parameters(fix_server_id, sender_comp_id) on the "
                    "trade session, and look for ClientAccountGroupTag."
                ),
                "success": (
                    "ClientAccountGroupTag is listed, and its value is the number of "
                    "the FIX tag the client's system fills in every new order."
                ),
                "notes": [
                    "Without that parameter, or in an order that does not carry the "
                    "tag, the FIX server learns no account or group, and the rules of "
                    "this recipe are not consulted: the order takes the "
                    "HedgingMultiplier of its symbol in the session set's profile "
                    "(get_recipe(\"fix_session_set_change\")), and goes wholly to the "
                    "B-book when that is not set. Setting the parameter is "
                    "get_recipe(\"fix_session_parameter\").",
                    "Its type has to be Integer: stored as another type, it makes the "
                    "FIX server reject every new order of the session.",
                    "The client's system writes <account>-<order>-<group> into that "
                    "tag. An account that is not a plain number also needs the "
                    "session parameter ClientAccountGroupTagFormat set to String. A "
                    "value that does not read as <account>-<order>-<group> passes as "
                    "no account in the default format, and is rejected in the String "
                    "format.",
                ],
            },
            {
                "title": "Read the rules in force, and keep the answer",
                "tools": ["get_fix_session_hedging_v2", "get_fix_session_hedging"],
                "do": (
                    "get_fix_session_hedging_v2(fix_server_id, sender_comp_id). A "
                    "Cloud that answers it with an empty 404 or 405 does not have the "
                    "newer route: use get_fix_session_hedging there. Keep the whole "
                    "answer: it is the only way back."
                ),
                "success": (
                    "Two lists - login, the rules by account, and group, the rules by "
                    "group, symbols and volume - as the running FIX server holds them. "
                    "Empty lists mean no rule of that kind."
                ),
                "notes": [
                    "The older read lists only accounts that are plain numbers: an "
                    "account written as text is on the FIX server and missing from "
                    "its answer. Where the newer route exists, read and write through "
                    "it.",
                    "objectHash and __hash are the Cloud's own; they may be sent back "
                    "and are ignored.",
                ],
            },
            {
                "title": "Write both lists, whole",
                "tools": ["set_fix_session_hedging_v2", "set_fix_session_hedging"],
                "do": (
                    "Take the user's yes first. set_fix_session_hedging_v2("
                    "fix_server_id, sender_comp_id, login=[...], group=[...]) - or "
                    "set_fix_session_hedging where step 2 used the older read. Take "
                    "both lists from step 2, add or change your rule, and pass BOTH, "
                    "whole: what you leave out is deleted. A login rule is {login, "
                    "hedgingMultiplier}; a group rule is {includedGroups, "
                    "excludedGroups, coreSymbols or null for every symbol, minVolume, "
                    "maxVolume in lots, hedgingMultiplier}."
                ),
                "success": (
                    "result {httpStatus: 202, ok: true}, changed true, and `after` - "
                    "read back from the FIX server - holds your rule beside the ones "
                    "you kept."
                ),
                "notes": [
                    "excludedGroups has to be a list - [] for none. With null the "
                    "Cloud answers a bare 500 and writes nothing.",
                    "The Cloud replaces the lists one entry at a time, so an error "
                    "partway leaves part of the rules in place: after any error read "
                    "`after` before deciding anything.",
                    "On the newer route login is text: a plain number is stored as a "
                    "numeric account, anything else as it is written. The older route "
                    "takes numbers only.",
                    "A rule by account overrules the group rule for that account. An "
                    "order that no rule matches - its volume outside every rule's "
                    "range, say - takes the HedgingMultiplier of its symbol in the "
                    "session set's profile, and goes wholly to the B-book only when "
                    "that is not set.",
                ],
            },
            {
                "title": "Read the rules back",
                "tools": ["get_fix_session_hedging_v2", "get_fix_session_hedging"],
                "do": (
                    "The read of step 2 again. get_fix_session_hedging_v2 with "
                    "with_v1=True also marks every account rule inV1: false means the "
                    "account is stored as text. On a Cloud without the newer route: "
                    "get_fix_session_hedging."
                ),
                "success": (
                    "Your rule is in its list with the multiplier, the symbols and the "
                    "volume range you meant, and the other rules are unchanged."
                ),
            },
            {
                "title": "A split multiplier needs a volume increment the LP accepts",
                "tools": ["get_fix_session_set_configuration",
                          "update_fix_session_set_parameter"],
                "do": (
                    "For a multiplier that is neither 0 nor 100, read the A-book volume "
                    "increment of the symbols the rule covers - "
                    "get_fix_session_set_configuration(fix_session_set_id, "
                    "core_symbol_search=<fixSymbol>, with_source=True), "
                    "aBookVolumeIncrement of the row or of `defaults` - and set it with "
                    "update_fix_session_set_parameter to a step the LP accepts."
                ),
                "success": (
                    "The increment is a step the LP takes, so the hedged share of a "
                    "split order is a volume it can fill."
                ),
                "notes": [
                    "Skip this step for a multiplier of 0 or 100: nothing is split.",
                    "That parameter lives in the session set's profile and is staged, "
                    "saved and applied: get_recipe(\"fix_session_set_change\") has the "
                    "order.",
                ],
            },
            {
                "title": "The way back",
                "tools": ["set_fix_session_hedging_v2", "set_fix_session_hedging"],
                "do": (
                    "The write of step 3 with both lists exactly as step 2 returned "
                    "them - set_fix_session_hedging_v2, or set_fix_session_hedging "
                    "where that was the route. Two empty lists clear every rule."
                ),
                "success": "`after` in the answer shows what step 2 showed.",
            },
        ],
        "notHere": [
            "Which orders actually went to the A-book: the trade and order reports.",
            "Rules by the account's colour, country or comment: those exist on an MT4 "
            "bridge or MT5 gateway only - get_recipe(\"bridge_ab_book\").",
            "What the client's system writes into the tag of each order: the client's "
            "side.",
            "Sending a client's orders to different pools by group or account: the "
            "pool routing of the session set's profile, "
            "get_recipe(\"fix_session_set_change\").",
        ],
    },
}


def _recipe_index() -> list[dict[str, str]]:
    """Name, title and useWhen of every recipe, in the order of _RECIPES."""
    return [{"name": name, "title": recipe["title"], "useWhen": recipe["useWhen"]}
            for name, recipe in _RECIPES.items()]


def _recipe(name: str) -> dict[str, Any] | None:
    """The recipe as get_recipe returns it, its steps numbered from 1 - or None."""
    recipe = _RECIPES.get(name)
    if recipe is None:
        return None
    steps = [{"step": number, **step} for number, step in enumerate(recipe["steps"], 1)]
    return {"name": name, **recipe, "steps": steps}


@mcp.tool(title="Help: the steps of a task that takes several tools", annotations=_READ_ONLY)
async def get_recipe(name: str = "") -> str:
    """Call first for a task of several steps (e.g. MT5 quotes): the steps in order.

    Call it BEFORE the first write of such a task. A single tool does what it says and
    stops there: a symbol added to a pool is not quoted in MT5 until the gateway
    profile, the LP and the MT5 server have had their steps. A recipe gives the order,
    the tool of every step, how to see that it worked, and what this server cannot do.

    Args:
        name: a recipe name; "" (the default) lists the recipes.

    Recipes:
        mt5_symbol_quotes - a symbol starts to be quoted on an MT5 gateway (or MT4
            bridge): core symbol, LP, pool, gateway profile, apply, the checks.
        mt5_floating_leverage - floating leverage on an MT5 server, or a rule or
            symbol group changes: plugin, groups, rules, the check, the way back.
        bridge_profile_change - a setting of an MT4 bridge or MT5 gateway changes:
            stage, save, apply, read back, the way back.
        bridge_ab_book - orders go A-book, B-book or both: hedging multipliers.
        mt4_symbol_mapping - one core symbol served to MT4 under several names.
        fix_session_set_change - a FIX client gets a symbol, or its source or
            pricing changes: the set's profile, save, apply, the way back.
        fix_profile_schedule - a FIX client's settings switch at a set time: a
            named profile, its schedule, what fired, pause and removal.
        fix_session_parameter - one parameter of a FIX session, live at once.
        fix_session_ab_book - a FIX client's orders go A-book, B-book or both.

    Returns, for a name: {name, title, useWhen, need[], steps[{step, title, tools[], do,
    success[, notes[]]}], notHere[]}.
      - Do the steps in order; `success` is what to see before the next one.
      - A step with `where` instead of `tools` is not done through this server (the
        Cloud portal, or the MT server): tell the user what is left for them, do not
        try another route.
    For "": {recipes[{name, title, useWhen}]}. For an unknown name: {error, recipes[]}.

    Reads nothing from the Cloud and changes nothing.
    """
    wanted = name.strip().lower().replace("-", "_").replace(" ", "_")
    if not wanted:
        return json.dumps({"recipes": _recipe_index(),
                           "next": "get_recipe(<name>) returns the steps of one recipe"},
                          indent=2)
    recipe = _recipe(wanted)
    if recipe is None:
        return json.dumps({"error": f"No recipe is named {name!r}: the names are in `recipes`.",
                           "recipes": _recipe_index()}, indent=2)
    if READ_ONLY:
        offered = {tool.name for tool in await mcp.list_tools()}
        missing = sorted({t for step in recipe["steps"] for t in step.get("tools", [])
                          if t not in offered})
        if missing:
            recipe = {"readOnlyMode": (
                "The connector is set to read-only: these tools of the recipe are not offered - "
                f"{', '.join(missing)}. Tell the user which steps are left for the Cloud portal, "
                "or for when read-only mode is turned off."), **recipe}
    return json.dumps(recipe, indent=2)


# ===========================================================================
# FAQ
# ===========================================================================
#
# An FAQ entry explains a result that looks wrong - an empty list, a component missing -
# when the cause lies outside every tool (a setting of the Cloud, usually the PAT's
# role), and says what the user does about it. A recipe is the order of a task's steps;
# an FAQ entry is the reason behind a result.
#
# _FAQ is the ONE home of an entry's text:
#   - get_faq returns it;
#   - docs/FAQ.md is generated from it (scripts/gen_faq_md.py) and compared with it by
#     tests/test_faq.py - never edit that file by hand.
# Keep _FAQ a pure literal (strings, lists, dicts): the generator reads it without
# importing this module.
#
# An entry goes to customers under the rules of a recipe: nothing internal (no stand or
# id of ours, no ticket or GAP number, no name of a document of this repository), plain
# ASCII. The tests refuse those.
#
# Fields of an entry:
#   question   - the symptom, as the agent meets it in a tool's result
#   answer     - why it happens
#   whatToDo[] - what the agent tells the user and does next
#
# To add an entry: the entry here; its lines under "Questions:" in the docstring of
# get_faq; a pointer get_faq("<name>") in the docstring of each tool whose result shows
# the symptom; then regenerate docs/FAQ.md and docs/TOOLS.md.

_FAQ: dict[str, dict[str, Any]] = {
    "empty_list": {
        "question": (
            "A list comes back empty, or a component that exists is missing from it - "
            "bridges, gateways, LP connectors, FIX servers, liquidity pools - and no "
            "error says why."
        ),
        "answer": (
            "The PAT's role decides which components the PAT reaches, separately from "
            "its rights. A role made for the client reaches only the components chosen "
            "for it on the role's page in the Cloud portal: LP connectors, MT4 bridges "
            "and MT5 gateways (with the symbols on each; * is every symbol), matching "
            "engines with their liquidity pools, and FIX servers. Rights alone reach "
            "nothing: a role with every view right and no component chosen gets empty "
            "lists, not an error. A component that does not exist gives the same empty "
            "answer, so an empty list does not prove there is none. Built-in "
            "administrator roles, such as the client administrator, reach every "
            "component without a choice. A component created with this very PAT is no "
            "exception: when the role names its components one by one, the new one is in "
            "no list, and the PAT cannot change or delete it, until it is chosen in the "
            "role. The symbol rows inside a bridge's profile are "
            "the exception: they follow the roles of the user who issued the PAT - "
            "get_faq(\"bridge_profile_no_rows\")."
        ),
        "whatToDo": [
            "Tell the user which kind of component came back empty and that the PAT's "
            "role needs it chosen. The role is edited in the Cloud portal: the login "
            "email in the top right > Role management, then Manage > Modify on the "
            "role - the page's address ends in /account/role/edit/<role id>. Editing a "
            "role takes a user who may manage roles.",
            "Once the role is saved, call the same tool again. The change reaches the "
            "PAT already in use - no new PAT is needed - and can take up to 10 minutes "
            "to show.",
            "That holds for a change inside one of the PAT's roles. A role given to the "
            "user after the PAT was issued does not reach the PAT: a PAT keeps the roles "
            "chosen when it was issued. Then the user issues a new PAT with that role - "
            "the form offers only the roles the user holds - and puts it in place of the "
            "old one in the client's settings.",
            "Work with the ids the lists return: a component the role does not reach "
            "stays out of the task until the role has it.",
            "Read the text of a 403. \"No access\" is this entry again: the component is "
            "outside the role, or belongs to another client. A missing right is a "
            "different case: the 403 names the permission. Neither means that the PAT "
            "expired.",
        ],
    },
    "new_pat": {
        "question": (
            "The PAT (personal access token) is missing, expired, revoked or has to be "
            "replaced: where does the user get a new one, and where does it go?"
        ),
        "answer": (
            "The user issues a PAT in the Cloud portal, for their own user, and the "
            "portal shows it once. This server does not keep it: it reads it from a "
            "setting of the client it runs in, when it starts. A PAT works only on the "
            "Cloud it was issued on - the portal whose address is in the same settings. "
            "It is a password: the user types it into the setting, never into the chat."
        ),
        "whatToDo": [
            "Tell the user how to issue it: log in to the Cloud portal, click the login "
            "email in the top right > Personal access tokens > Generate new token. Fill "
            "in the name, the roles - the list offers only the roles the user holds - "
            "and the expiration date, click Generate and copy the token at once: the "
            "page does not show it again.",
            "Then where it goes. In Claude Desktop: Settings > Desktop app > Extensions "
            "> Your Bourse Cloud > Configure, the Personal access token field, Save, "
            "then turn the extension off and on. In any other client: "
            "YB_CLOUD_PAT_TOKEN in this server's entry of the client's configuration, "
            "then restart the server.",
            "Call get_bridges to check it. An empty list with no error means that the "
            "PAT works and its role reaches no bridge: get_faq(\"empty_list\").",
            "The old PAT, if it has not expired: the user revokes it on the same page, "
            "Manage > Revoke.",
        ],
    },
    "bridge_profile_no_rows": {
        "question": (
            "get_bridge_configuration returns the profile of a bridge or gateway that "
            "get_bridges lists, but with 0 symbol rows, or fewer than the bridge has, and "
            "no error says why."
        ),
        "answer": (
            "The symbol rows of a bridge or gateway profile follow the roles of the user "
            "who issued the PAT, not the PAT's own role - unlike the bridge list, which "
            "follows the PAT's role. Unless the PAT's role is a built-in administrator "
            "role, a row is listed only when its symbol is chosen for that bridge on a "
            "role the user holds (* is every symbol). A built-in role the user holds "
            "does not count here: a client administrator who issues a PAT under a role "
            "made for the client reads 0 rows, unless that user also holds a role with "
            "the bridge's symbols chosen. Whatever the PAT's role, a row is also listed "
            "only when its symbol is in a liquidity pool the user reaches - every pool "
            "for a user with a built-in administrator role, otherwise the pools chosen "
            "on the user's roles. The pools in the same answer follow the user's roles "
            "too."
        ),
        "whatToDo": [
            "First rule out the call's own filters: core_symbol_search and "
            "view=\"Overrides\" leave rows out as well.",
            "Tell the user that the rows follow the roles of the user the PAT was issued "
            "by, and that changing the PAT's role does not change them.",
            "One way out: give that user a role that has this bridge chosen with its "
            "symbols (* for every symbol) and, unless the user holds a built-in "
            "administrator role, the liquidity pools of those symbols. A role's "
            "components are chosen in the Cloud portal: the login email in the top "
            "right > Role management, then Manage > Modify on the role. The PAT in use "
            "needs no reissue; the change can take up to 10 minutes to show.",
            "The other: a PAT issued under a built-in administrator role, such as the "
            "client administrator, by a user who holds that role reads every symbol "
            "row. It also reaches every component of the client, so weigh that against "
            "a PAT limited to some.",
            "Then call get_bridge_configuration again.",
        ],
    },
    "fl_plugin_offline": {
        "question": (
            "An MT5 floating-leverage plugin was registered, and "
            "get_floating_leverage_plugins shows it Offline, get_floating_leverage_status "
            "answers online false, or a read of its rules answers 500."
        ),
        "answer": (
            "Registering a plugin in the Cloud only issues its identity - a SenderId and "
            "a Token. The plugin is Online while the plugin file on the MT5 server is "
            "connected to the Cloud with them and with the Hostname, which is the "
            "address and port of the Cloud's own plugin endpoint. Until that connection "
            "is made, and whenever it is down, the Cloud shows the plugin Offline and "
            "cannot read or change its rules: the rules live in the running plugin. The "
            "cause is on the MT5 server, where no tool of this server reaches."
        ),
        "whatToDo": [
            "Do not register the plugin again: that makes a second plugin with another "
            "SenderId and Token, and the first stays Offline.",
            "Do not conclude that the plugin was never connected: an Offline row has no "
            "version and no connectedAt either way. Ask the user whether it worked "
            "before.",
            "Have the person who administers the MT5 server open the Cloud portal - "
            "Plugins, MT5 Floating Leverage, the plugin's menu, View configuration "
            "instructions - and compare SenderId, Hostname and Token with the plugin's "
            "parameters in MT5 Administrator, character by character. Hostname is not "
            "the address of the MT5 server.",
            "Check with them: MT5FloatingLeverage.dll is in the Plugins folder of the "
            "MT5 trade server and the plugin is enabled; an MT5FloatingLeverage.cfg "
            "left from an earlier installation was deleted; the MT5 server can open a "
            "connection to the address and port of Hostname.",
            "If the three values match, ask for the plugin's lines in the MT5 server's "
            "journal: the plugin reports its own errors there.",
            "Then get_floating_leverage_plugins again: status Online, with a version.",
        ],
    },
    "fl_rule_no_effect": {
        "question": (
            "A floating-leverage rule was saved - get_floating_leverage_config shows it "
            "- and the margin or the leverage of accounts on the MT server did not "
            "change."
        ),
        "answer": (
            "Saving a rule changes what the plugin does from now on, and several things "
            "outside the rule decide whether it changes anything. The causes, the "
            "common ones first. (1) The positions were open before the rule: a saved "
            "rule does not re-price them; they follow it from their next recalculation, "
            "or at once after a force update. (2) applyToNewPositions is true: only "
            "positions opened while the rule is active follow it. (3) calculationType "
            "Leverage: the lower of the account's leverage and the rule's applies, so a "
            "rule never gives more leverage than the account has. (4) Another rule "
            "covers the same symbol and group with a lower priority number: one rule is "
            "chosen, the one with the lowest number. Or the rule is disabled. (5) The "
            "masks do not match the symbol's path or the group's name. (6) A rule in a "
            "notional currency, and the MT server has no conversion rate for it: the "
            "rule changes nothing and says so only in the MT server's journal. (7) The "
            "rule has a time window and the trade was outside it. The window is in the "
            "MT server's own time, not UTC, and its end minute is outside it: a rule "
            "ending at 13:05 no longer applies at 13:05:00. After the end, positions "
            "go back one second later with changeOnIntervalEnd, and only at the "
            "account's next trade or position change without it. (8) MT5's own "
            "settings override the plugin: a symbol with a non-zero Initial margin uses that fixed value, "
            "and a group must have Floating leverage profile None. (9) A symbol group "
            "was changed: accounts see it only after the plugin (on MT4, the server) is "
            "restarted. "
            "(10) An Equity rule moves an account to another tier only after a deposit "
            "or a withdrawal, not after a profit or a loss."
        ),
        "whatToDo": [
            "Read the rule back with get_floating_leverage_config(<id>, <server type>, "
            "name_contains=<name>) and check isDisabled, start and end, "
            "applyToNewPositions, calculationType and priority - and whether another "
            "rule with a lower priority number covers the same symbol and group.",
            "Ask whether the positions were opened before the rule was saved. If they "
            "were and the user wants them re-priced now: "
            "force_update_floating_leverage_rule, after an explicit yes - it changes "
            "the margin of open positions at once.",
            "Compare the masks with the symbol's full path and the group's name: "
            "get_faq(\"fl_rule_masks\").",
            "Have the MT administrator check the symbol's Initial margin, the group's "
            "Floating leverage profile and the account's leverage, and look in the MT "
            "server's journal for the plugin's lines at the time of the trade.",
            "Test with a new position on a test account that the rule covers; for an "
            "Equity rule, with a deposit or a withdrawal.",
        ],
    },
    "fl_rule_masks": {
        "question": (
            "A floating-leverage rule covers symbols or client groups it should not, or "
            "does not cover the ones it should."
        ),
        "answer": (
            "A rule's symbols and groups are masks, separated by commas and read in "
            "order. * stands for any characters; ! in front of a mask excludes what it "
            "matches. An exclusion works only when it stands before the mask that would "
            "include the same name, so exclusions come first and a lone * comes last. A "
            "symbol mask is matched against the symbol's full path, and the path "
            "separator differs by platform: the backslash on MT5 (*\\EURUSD* is every "
            "EURUSD of any path and suffix, Forex\\* a whole path, *\\* everything), the "
            "forward slash on MT4 (*/EURUSD*, Forex/*, */*). * also spans the path, and "
            "the separator anchors the start of the symbol's own name: *\\EURUSD* takes "
            "Forex\\EURUSD.pro and Forex\\EURUSDr2 but not Forex\\mEURUSD, while a mask "
            "without the separator, *EURUSD*, takes every symbol whose path contains "
            "EURUSD anywhere, mEURUSD, mEURUSDr and xEURUSD.pro included. A mask with "
            "the other "
            "platform's slash is stored without an error and never matches. An Equity "
            "rule has no symbol mask of its own: it covers every symbol of its groups."
        ),
        "whatToDo": [
            "Read the rule with get_floating_leverage_config and compare `symbols` with "
            "the symbol's path on the MT server, and `groups` with the account's group "
            "name. A rule that takes symbols it should not may lack the separator: "
            "*EURUSD* where *\\EURUSD* was meant.",
            "Order the masks: every !exclusion first, then the masks that include, a "
            "lone * last - \"!real-vip*,real*\", not \"real*,!real-vip*\".",
            "Correct it with set_floating_leverage_config(<id>, <server type>, "
            "upsert_rules=[{\"name\": <name>, \"symbols\": <masks>}]) after the user's "
            "yes, and read it back.",
            "The masks of a symbol group follow the same slash.",
        ],
    },
    "fl_import_replaces_rules": {
        "question": (
            "After floating-leverage rules were imported from an Excel file, rules that "
            "were there before are gone, or a rule added since the file was made has "
            "disappeared."
        ),
        "answer": (
            "An import puts the file in place of the component's whole rule set. Every "
            "rule the file does not carry is deleted, and every rule it carries is "
            "written as the file has it: the file is not added to what is there. The "
            "symbol groups go the same way when the file has a SymbolGroups sheet - the "
            "sheet replaces them, and a sheet with the header only deletes every group; "
            "a file without that sheet keeps the groups as they are. From Cloud "
            "v26.11.6, a file with any row the Cloud rejects changes nothing at all, "
            "rules and groups alike, although the answer is still a success code: only "
            "the rows' own statuses say so. On an older Cloud a rejected row counts as "
            "absent, so a rule of that name is deleted with the rest. The Cloud keeps "
            "no copy of the rules: they live in the running plugin or bridge, so a "
            "deleted rule comes back only from a file or from the user."
        ),
        "whatToDo": [
            "Before an import, keep the way back: export_floating_leverage(<id>, "
            "<server type>, save_to=<a file path>).",
            "To add, change or remove some rules and keep the rest, change them by name "
            "instead of importing: set_floating_leverage_config(<id>, <server type>, "
            "upsert_rules=[...]) or remove_rules=[<name>], after the user's yes.",
            "After an import, read rowsFailed in the answer, then "
            "get_floating_leverage_config(<id>, <server type>) and compare the rules "
            "and symbolGroups with what the user meant to have.",
            "Rules already lost: tell the user which ones. Put them back with "
            "upsert_rules from an earlier export or from the user's values, or import "
            "the earlier export whole if the user wants everything as it was - each "
            "after an explicit yes.",
        ],
    },
    "bridge_change_not_live": {
        "question": (
            "A bridge or gateway parameter was written and read back correctly, but the "
            "bridge still prices or routes the old way."
        ),
        "answer": (
            "A parameter written to a profile is not live. It travels three states: "
            "staged (the write created a profile revision - lastRevision rises above "
            "lastSavedRevision, and the row names the parameter in `unsaved`), saved "
            "(fixes the revision; a custom profile is saved on its own with "
            "save_bridge_profile, \"Current state\" only together with its apply), "
            "and applied (apply_bridge_profile, the step that reaches the running "
            "bridge). Reading "
            "the profile shows the staged value at every one of those states - the read "
            "with no profile_id, \"Current state\", includes staged edits too - so a "
            "read-back proves nothing on its own. What proves it is the apply's own "
            "result, and get_bridge_configuration with no profile_id and "
            "view=\"Overrides\": it lists the edits that are not live yet, and no rows "
            "means none is left. Three other causes give the same picture. The change "
            "was never written at all: the value reads as the old one, no row carries "
            "`unsaved`, and the past runs hold no apply of that day. A custom profile changes nothing until it is applied or its "
            "schedule fires - the values of \"Current state\" stay in force meanwhile. "
            "And a parameter the bridge refuses is listed in the apply result's "
            "notApplied with its reason, while the rest of the same run went live; a "
            "rule-type value that was staged through the generic parameter endpoint is "
            "stored as text, checked by nothing, and skipped at the apply without an "
            "error anywhere."
        ),
        "whatToDo": [
            "Read the apply's own result: get_bridge_profile_apply_result(operation_id) "
            "- counts.applied, counts.notApplied, and each item's status with its "
            "newValue. No operation id: get_bridge_profile_past_runs(bridge_id) lists "
            "the runs. If the apply was never run, the parameter is staged or saved "
            "only: applying it is a live change and needs the user's yes. On a no, "
            "discard_bridge_profile_changes(profile_id, lastSavedRevision) drops what "
            "is staged - every staged edit, so it refuses when some are not yours.",
            "The portal shows no Apply for \"Current state\": it is saved and not "
            "applied - get_faq(\"current_state_saved\").",
            "Then get_bridge_configuration(bridge_id, view=\"Overrides\") with no "
            "profile_id: a row there is an edit not applied yet. No rows: what the read "
            "with view=\"All\" shows is what the bridge runs with.",
            "If the value reads as the old one and nothing is staged, the change was "
            "not written, or was dropped before the save: tell the user so, and start "
            "from the first step.",
            "If the change went into a custom profile, tell the user it takes effect "
            "only when that profile is applied or scheduled, and that applying it is a "
            "live change needing their yes.",
            "A parameter in notApplied: tell the user the reason the result gives. For "
            "a rule-type parameter (Best Execution, the execution delay, price bands, "
            "spread betting, the pool-to-group and pool-to-account mapping), stage it "
            "again with set_bridge_structured_parameter, which checks the rule and "
            "answers 400 with the reason instead of failing silently.",
            "Order of the steps, with the success signal of each: "
            "get_recipe(\"bridge_profile_change\").",
        ],
    },
    "bridge_offline": {
        "question": (
            "A bridge or gateway that get_bridges lists cannot be read: the "
            "configuration read answers a bare 500, and the hedging read a 404 "
            "\"Configuration for bridge with id=N not found\"."
        ),
        "answer": (
            "Those two answers mean the component is Offline. The Cloud keeps a "
            "bridge's configuration with the running bridge and asks it for the "
            "answer; with nothing connected there is nothing to give, so the "
            "configuration endpoint fails with a bare 500 and the hedging endpoint says "
            "the configuration was not found. The bridge stays in the list all the "
            "while, because the list is the registration, not the connection. A bridge "
            "goes Offline when the MT4 bridge plugin or the MT5 gateway is not running, "
            "cannot reach the Cloud's trading server address, or was registered but "
            "never started on the MT server. Nothing can be staged for, saved on or "
            "applied to a bridge in that state."
        ),
        "whatToDo": [
            "Confirm it: get_bridge_statuses - the row's status is Offline and its "
            "version is empty. It is empty for every Offline bridge, so it does not say "
            "that this one never ran: completed applies in "
            "get_bridge_profile_past_runs(bridge_id) mean that it did.",
            "Tell the user that the component itself has to be started on their MT4 or "
            "MT5 server; it cannot be started from here. On MT5 the gateway's log says "
            "\"Connected to configuration server\" once it reaches the Cloud.",
            "A 404 \"Bridge with id=N not found\" is a different thing: that id is not "
            "this client's at all - take the id from get_bridges.",
            "Do not register the bridge again to fix this: a second registration makes "
            "a second component, with its own id and an empty configuration.",
        ],
    },
    "hedging_rule_ignored": {
        "question": (
            "An order went to the B-book (or was not split) although a group rule gives "
            "it a different hedging multiplier."
        ),
        "answer": (
            "Four things decide the multiplier, and the group rule is the weakest of "
            "them. A rule by login, by the account's colour, by its country or by its "
            "comment overrules the group rule for that account: a 0% comment rule beats "
            "a 100% group rule, and nothing reports the conflict. The volume range "
            "matters next: a rule applies only to orders between its minVolume and "
            "maxVolume, and an order outside every rule's range is B-booked - that is "
            "the fallback, not an error. The symbol matters too: coreSymbols null means "
            "every symbol, and a rule naming symbols simply does not cover the others. "
            "Last, a rule by colour, country or comment matches what MetaTrader holds "
            "on the account at the time of the order, so a rule written for a value no "
            "account carries matches nothing. A split multiplier - between 0 and 100 - "
            "also depends on the A-book volume increment: the hedged share has to be a "
            "volume the liquidity provider accepts."
        ),
        "whatToDo": [
            "Read every kind at once: get_bridge_hedging(bridge_id) returns login, "
            "colour, country, comment and group. Look for the account in the first four "
            "before blaming the group rule.",
            "Check the order's volume against the rule's minVolume and maxVolume, and "
            "the symbol against coreSymbols.",
            "For a rule by colour, country or comment, ask the user what the account "
            "carries in the MT4/MT5 Manager now - the bridge matches that value, not "
            "the one it had when the rule was written.",
            "For a multiplier that is neither 0 nor 100, read aBookVolumeIncrement for "
            "the symbol with get_bridge_configuration and check that the hedged share "
            "is a volume the LP takes.",
            "The whole journey, with the undo: get_recipe(\"bridge_ab_book\").",
        ],
    },
    "fix_change_not_live": {
        "question": (
            "A parameter of a FIX session set was written and read back correctly, but "
            "the FIX client is still served the old way."
        ),
        "answer": (
            "A parameter written to a session set's profile is not live. It travels "
            "three states: staged (the write created a revision - lastRevision rises "
            "above lastSavedRevision, and the row names the parameter in `unsaved`), "
            "saved (save_fix_session_set_profile, which only fixes the revision), and "
            "applied (apply_fix_session_set_profile, or a schedule that fired - the "
            "step that reaches the running FIX server). The Cloud portal offers "
            "\"Current state\" only Save & Apply, one step, and so does this server: "
            "apply_fix_session_set_profile saves its staged edits and deploys them "
            "together, and save_fix_session_set_profile refuses it. Reading "
            "\"Current state\" shows "
            "a staged value at once, so a read-back proves nothing on its own: the "
            "value is live when the row carries it and does not list it in `unsaved`. "
            "Four other causes give the same picture. The change was never written at "
            "all: the value reads as the old one, no row carries `unsaved`, and the "
            "past runs hold no apply of that day. A named profile changes "
            "nothing until it is applied or its schedule fires: its values are in "
            "get_fix_session_set_profile_details, and the running configuration stays "
            "as it was meanwhile. A run that reads Completed can still have left a "
            "value out: a parameter written for a name the set does not serve is "
            "skipped with \"Symbol source is not set.\" and listed in the apply "
            "result's notApplied, while the rest of the same run went live. And the "
            "values of a profile are shown as the Cloud stores them in the profile's "
            "details and in the apply result - a volume scaled, 2 lots as 2 followed "
            "by eight zeros - which is the same value, not a wrong one."
        ),
        "whatToDo": [
            "Read the running configuration: get_fix_session_set_configuration("
            "fix_session_set_id, core_symbol_search=<fixSymbol>, with_source=True). A "
            "parameter named in the row's `unsaved` is staged only; a row with the old "
            "value and no `unsaved` was never changed: tell the user so, and start from "
            "the first step.",
            "If an apply was run, read get_fix_session_set_apply_result(operation_id): "
            "counts.applied, counts.notApplied and the message of each row. \"Symbol "
            "source is not set.\" means the name is not a symbol the set serves - "
            "copy fixSymbol from the configuration and write the value again.",
            "If no apply was run, the value is staged or saved only. Applying it "
            "changes the live sessions and needs the user's yes; on a no, "
            "discard_fix_session_set_profile_changes(fix_session_set_id, profile_id) "
            "drops what is staged - every staged edit, so it refuses when some are not "
            "yours.",
            "The portal shows no Apply for \"Current state\": it is saved and not "
            "applied - get_faq(\"current_state_saved\").",
            "If the value went into a named profile, tell the user it takes effect "
            "when that profile is applied or its schedule fires; "
            "get_fix_session_set_schedules shows whether one is set.",
            "Order of the steps, with the success signal of each: "
            "get_recipe(\"fix_session_set_change\").",
        ],
    },
    "current_state_saved": {
        "question": (
            "The portal shows no Apply button for a bridge's or a FIX session set's "
            "\"Current state\", and marks changes that do not seem to be there."
        ),
        "answer": (
            "\"Current state\" is saved and not applied. The portal offers \"Current "
            "state\" only Save & Apply, one step, so it has no way to show that state - "
            "but the Cloud's API accepts it, and it is left behind when a change was "
            "saved on its own and the apply never followed: by an older version of this "
            "server, by a script, or by a call that stopped half way. The saved change "
            "is not live: the bridge or the FIX server still runs with the values it "
            "had. A discard cannot take a profile below its saved revision, so a "
            "discard does not drop the saved change. On a FIX session set a reset of the "
            "profile clears it without touching the FIX server. On a bridge an apply is "
            "what clears it - after a run on \"Current state\" the Cloud rebuilds the "
            "profile from the running configuration, and the portal shows it as usual "
            "again. This server no longer leaves that state: it saves \"Current state\" "
            "only together with its apply."
        ),
        "whatToDo": [
            "See what the saved change holds: get_bridge_configuration(bridge_id, "
            "view=\"Overrides\") for a bridge, get_fix_session_set_configuration("
            "fix_session_set_id, view=\"Overrides\") for a FIX session set, both "
            "with no profile_id. Show it to the user: an apply puts every row live.",
            "If the user wants the change live: on their yes, apply_bridge_profile("
            "bridge_id, profile_id, revision) or apply_fix_session_set_profile("
            "fix_session_set_id, profile_id, revision), with the profile's "
            "lastRevision as read for that question. The portal shows Apply again "
            "afterwards.",
            "If the change must not go live, on a FIX session set: "
            "reset_fix_session_set_profile(fix_session_set_id, profile_id) - a dry run "
            "first, then confirm=True on the user's yes. The FIX server is not touched: "
            "the profile is rebuilt from the running configuration and saved, and the "
            "saved change leaves it.",
            "If the change must not go live, on a bridge: stage the value in force for "
            "each row the Overrides view lists - the value the running bridge has, from "
            "an export taken before the change or from the user - and, on the user's "
            "yes, apply. What runs stays as it was, and the state is cleared.",
            "Order of the steps for a change: get_recipe(\"bridge_profile_change\") or "
            "get_recipe(\"fix_session_set_change\").",
        ],
    },
    "fix_schedule_did_not_run": {
        "question": (
            "A FIX session set profile was scheduled, the time has passed, and the "
            "settings did not switch."
        ),
        "answer": (
            "Six causes, the common ones first. The schedule is switched off: it "
            "stays in the list with status Disabled and no nextExecution, and it does "
            "not fire; a schedule for one run whose time passed while it was off "
            "cannot be switched on any more. The time was meant in another zone: "
            "run_at and cron are wall-clock time in the schedule's `timezone`, UTC "
            "unless a zone was given, and nextExecution is always UTC. The schedule "
            "did fire, and a value was left out: the run reads Completed, and the "
            "apply result lists the value in notApplied with the reason. The schedule "
            "did fire, and the profile did not hold the value: a schedule applies the "
            "revision that is saved at the moment it fires, so an edit staged and "
            "never saved is not part of it. The schedule was deleted, or its profile "
            "was and took the schedule with it: it is not in the schedule list, and the "
            "past runs hold it as Canceled with no `started`. And a schedule for one "
            "run that fired is no longer in the schedule list at all - its run is in "
            "the past runs, under the same operationId and run name. An access token without an "
            "admin role sees only the schedules and runs its own user made."
        ),
        "whatToDo": [
            "get_fix_session_set_schedules(fix_session_set_id): status, cron, "
            "timezone and nextExecution of each schedule. Disabled - switch it on "
            "with set_fix_session_set_schedule_enabled(operation_id, True) after the "
            "user's yes; for one run whose time has passed, delete it and schedule a "
            "new date.",
            "Not in that list: get_fix_session_set_past_runs(fix_session_set_id). A "
            "run under the schedule's run name with a `started` time means it fired; "
            "Canceled with no `started` means it was deleted before it fired.",
            "If it fired, read get_fix_session_set_apply_result(operationId): "
            "counts.applied, and notApplied with the reason of each row.",
            "If the run applied less than expected, read "
            "get_fix_session_set_profile_details(profile_id): `changes` is what the "
            "saved revision holds. lastRevision above lastSavedRevision means edits "
            "that were never saved.",
            "Order of the steps: get_recipe(\"fix_profile_schedule\").",
        ],
    },
    "fix_symbol_no_quotes": {
        "question": (
            "A FIX client's quote session is connected, and one symbol has no price - "
            "while other symbols stream."
        ),
        "answer": (
            "The FIX server answers a subscription it cannot serve with a Market Data "
            "Request Reject (MsgType Y) - once, at the moment of the request, which for "
            "most clients is the logon - and then sends nothing for that symbol, so the "
            "client shows an empty price. Three causes, the common one first. The client "
            "asks for a name the session set does not serve: the name has to be the "
            "set's FIX symbol exactly, suffix included, and a near name is rejected with "
            "MDReqRejReason 0 and a text such as \"No permissions to subscribe for "
            "<name>\". The symbol was taken out of the set, or its source removed, while "
            "the client was subscribed: the FIX server sends the reject unasked, with "
            "the text \"Symbol <name> has been disabled for <session>\", and when the "
            "symbol comes back the client still gets nothing until it subscribes again "
            "or logs on again. Or the subscription stands and the book is empty: the "
            "snapshot carries no entries, because the pool behind the source has no "
            "price for the symbol at that moment."
        ),
        "whatToDo": [
            "Find the reject: get_fix_messages(date_from, date_to, "
            "target_comp_ids=[<quote session senderCompId>]) around the client's logon "
            "or request. A MarketDataRequestReject row gives the symbol and the reason. "
            "The report holds requests and rejects; it does not hold the prices sent to "
            "the client.",
            "Compare the name with the set: get_fix_session_set_configuration("
            "fix_session_set_id, with_source=True) lists every FIX symbol the set "
            "serves. A name missing there is a symbol the set does not have - the "
            "client asks for the wrong name, or the symbol needs a source: "
            "get_recipe(\"fix_session_set_change\").",
            "If the symbol was removed and restored, tell the user the client has to "
            "subscribe to it again, or log on again; the FIX server does not resume a "
            "subscription it dropped.",
            "If the request was accepted and no price comes, the cause is the source: "
            "the pool or matching engine behind it has no quote for the symbol now.",
        ],
    },
    "fix_hedging_rule_ignored": {
        "question": (
            "A hedging rule of a FIX session is in the list, and the client's orders "
            "still go to the other book - or are split when the rule says otherwise."
        ),
        "answer": (
            "A rule of a FIX session matches on the account and the group the order "
            "itself carries, in the FIX tag the session parameter ClientAccountGroupTag "
            "names, written <account>-<order>-<group>. Without that parameter, or in an "
            "order that does not carry the tag, the order has no account and no group, "
            "and no rule is consulted. An order no rule matches - another group, its "
            "volume outside every rule's range, a symbol the rule does not name - "
            "takes the HedgingMultiplier of its symbol in the session set's profile, a "
            "percentage: 1 sends 1% of the order to the liquidity provider, 0 or no "
            "value keeps all of it internal. A small share can be a volume the provider "
            "does not fill, and then the whole order is cancelled although the rest "
            "could have been kept internal. A rule by account overrules the group rule "
            "for that account. ClientAccountGroupTag has to be stored with the type "
            "Integer: with another type the FIX server rejects every new order of the "
            "session with a session-level Reject (MsgType 3) and no execution report."
        ),
        "whatToDo": [
            "Read the rules: get_fix_session_hedging_v2(fix_server_id, sender_comp_id) "
            "on the TRADE session - both lists, login and group.",
            "Read the tag: get_fix_session_parameters(fix_server_id, sender_comp_id). "
            "ClientAccountGroupTag must be there, with type Integer.",
            "See what the orders carried: get_order_blotter(date_from, date_to, "
            "server_ids=[<the FIX server's takerSenderId>]) gives each order's "
            "takerAccountNumber and takerAccountGroup as the FIX server read them, and "
            "volumeABookNotional, the share sent to the provider. Account 0 and an "
            "empty group mean the tag was missing or unreadable; a group that differs "
            "from the rule's means no match.",
            "For an order no rule matched, read the symbol's hedgingMultiplier with "
            "get_fix_session_set_configuration(fix_session_set_id, "
            "core_symbol_search=<fixSymbol>, with_source=True) - the row's own value, "
            "or `defaults`.",
            "The tag's value is written by the client's system: if it is missing or "
            "malformed, the user has to ask the client to send it.",
            "The whole journey, with the undo: get_recipe(\"fix_session_ab_book\").",
        ],
    },
}


def _faq_index() -> list[dict[str, str]]:
    """Name and question of every entry, in the order of _FAQ."""
    return [{"name": name, "question": entry["question"]} for name, entry in _FAQ.items()]


@mcp.tool(title="Help: why a result looks wrong and what to do", annotations=_READ_ONLY)
async def get_faq(name: str = "") -> str:
    """Call first when a list is empty or a result looks wrong: cause and fix.

    Call it FIRST when a list comes back empty, a component is missing, or a change
    seems to do nothing.

    Args:
        name: an entry name; "" (the default) lists the entries.

    Questions:
        empty_list - a list is empty, or a component that exists is missing from it
            (bridges, gateways, LP connectors, FIX servers, pools), or a call answers
            403 "No access": the PAT's role.
        new_pat - the PAT is missing or expired: how to issue one, where it goes.
        bridge_profile_no_rows - a bridge or gateway profile has 0 symbol rows, or
            fewer than expected.
        fl_plugin_offline - an MT5 floating-leverage plugin stays Offline, or a read
            of its rules answers 500.
        fl_rule_no_effect - a floating-leverage rule is saved and the margin does not
            change.
        fl_rule_masks - a rule covers the wrong symbols or groups.
        fl_import_replaces_rules - rules are gone after an import from Excel.
        bridge_change_not_live - a bridge parameter was changed and the bridge still
            behaves as before.
        bridge_offline - a bridge the list shows cannot be read (a bare 500).
        hedging_rule_ignored - an order was B-booked although a group rule says
            otherwise.
        fix_change_not_live - a FIX session set parameter was written and the client
            is served as before.
        current_state_saved - the portal shows no Apply for a "Current state".
        fix_schedule_did_not_run - a scheduled FIX profile did not switch.
        fix_symbol_no_quotes - a FIX client is connected and one symbol has no price.
        fix_hedging_rule_ignored - a FIX session's hedging rule seems ignored.

    Returns, for a name: {name, question, answer, whatToDo[]}. For "": {questions[{name,
    question}]}. For an unknown name: {error, questions[]}.

    Reads nothing from the Cloud and changes nothing.
    """
    wanted = name.strip().lower().replace("-", "_").replace(" ", "_")
    if not wanted:
        return json.dumps({"questions": _faq_index(),
                           "next": "get_faq(<name>) returns the answer to one question"},
                          indent=2)
    entry = _FAQ.get(wanted)
    if entry is None:
        return json.dumps({"error": f"No FAQ entry is named {name!r}: the names are in "
                                    "`questions`.",
                           "questions": _faq_index()}, indent=2)
    return json.dumps({"name": wanted, **entry}, indent=2)


# The pointer in the answer itself. Claude Desktop's chat passes the model neither the
# server's instructions nor, until it loads a tool, more of a description than its first
# line - but it always passes a tool's result. So a tool whose answer shows the symptom
# of an entry names that entry in `hint`. Customer-facing, under the rules of an entry.
_FAQ_HINTS: dict[str, str] = {
    "empty_list": (
        "Nothing listed. If a component the user expects exists, the PAT's role may not "
        "reach it: get_faq(\"empty_list\") says why and what the user does."),
    "bridge_profile_no_rows": (
        "No symbol rows. They follow the roles of the user who issued the PAT, not the "
        "PAT's role: get_faq(\"bridge_profile_no_rows\") says why and what the user does."),
    "fl_plugin_offline": (
        "A plugin is Offline: the cause is on the MT5 server, not in the Cloud. "
        "get_faq(\"fl_plugin_offline\") has the checks. Do not register it again."),
}


def _hint_if_empty(out: Any, entry: str, skip: int = 0) -> Any:
    """Put the hint of FAQ `entry` into `out` when its `items` is an empty list, in place.

    A page past the end (skip > 0) is not the symptom; a filter the user chose is not
    either - the caller leaves this out then.
    """
    if (skip <= 0 and isinstance(out, dict) and isinstance(out.get("items"), list)
            and not out["items"]):
        out["hint"] = _FAQ_HINTS[entry]
    return out


# ===========================================================================
# MT5 Gateway / MT4 Bridge Tools
# ===========================================================================

@mcp.tool(title="Bridges: list the MT4 bridges and MT5 gateways", annotations=_READ_ONLY)
async def get_bridges() -> str:
    """List the MT4 bridges and MT5 gateways of the PAT's client.

    Endpoint: POST bridge/all.

    The whole list comes in one answer; there is no paging. It is the registration, not
    the connection: whether a bridge is Online is in get_bridge_statuses.

    Returns {items[{id, senderId, name, type, ipAddresses, managerApiConfigId,
    coveragePluginIds}], metaData, refs{coveragePlugins[]}[, maskedTokens][, hint]}.
      - id: what every other bridge tool takes as bridge_id.
      - senderId: equal to id on MT4. On MT5 it is the id of the MT5 server behind
        the gateway (16 digits), null when the Cloud knows none.
      - type: "MT4" or "MT5".
      - refs.coveragePlugins: the client's MT5 Coverage plugins. A plugin's connection
        token comes back as `***`, and maskedTokens says how many were masked. To get a
        token as a local file use get_coverage_plugins(coverage_plugin_id, save_token_to).

    Needs the permission MT4BridgeView or MT5GatewayView. An empty list, or a bridge
    missing from it: the PAT's role reaches only the bridges chosen for it -
    get_faq("empty_list"). The PAT is missing or expired: get_faq("new_pat").
    """
    result = await _post("/api/v1/config/bridge/all", {})
    refs = result.get("refs") if isinstance(result, dict) else None
    plugins = refs.get("coveragePlugins") if isinstance(refs, dict) else None
    masked = _coverage_mask_tokens(plugins) if isinstance(plugins, list) else 0
    if masked:
        result["maskedTokens"] = masked
    return json.dumps(_hint_if_empty(result, "empty_list"), indent=2)


@mcp.tool(title="Bridges: connection status and build", annotations=_READ_ONLY)
async def get_bridge_statuses(
    bridge_ids: list[int] | int | None = None,
) -> str:
    """Read the connection status and build of MT4 bridges / MT5 gateways.

    Endpoint: POST bridge/statuses.

    Args:
        bridge_ids: one bridge id, a list of them, or omit for every bridge the PAT
            sees (ids from get_bridges, field `id`).

    Returns {items[{senderId, status, version, connectedAt, lastReceivedMessage, ...}],
    metaData[, notReturned]}.
      - senderId: here it is the bridge `id` you asked for, on MT5 too — not the
        senderId of get_bridges.
      - status: "Online" or "Offline". The Cloud reads a bridge's configuration and
        hedging rules from the running bridge, so get_bridge_configuration and
        get_bridge_hedging fail while it is Offline: get_faq("bridge_offline").
      - version: the bridge / gateway build, null while Offline - also for a bridge that
        ran for months. Whether it ever ran: get_bridge_profile_past_runs.
      - connectedAt, lastReceivedMessage: not usable, the Cloud returns 1970 dates.
      - notReturned: ids you asked for that are missing from items. The Cloud drops
        an id that does not exist or belongs to another client without an error — a
        missing row is not "Offline".
    """
    if bridge_ids is None:
        bridges = await _post("/api/v1/config/bridge/all", {})
        ids = [int(b["id"]) for b in bridges.get("items", []) if b.get("id")]
    elif isinstance(bridge_ids, int):
        ids = [bridge_ids]
    else:
        ids = [int(b) for b in bridge_ids]
    result = await _post("/api/v1/config/bridge/statuses", {"bridgeIds": ids})
    if isinstance(result, dict):
        returned = {str(row.get("senderId")) for row in result.get("items") or []
                    if isinstance(row, dict)}
        missing = [i for i in ids if str(i) not in returned]
        if missing:
            result["notReturned"] = missing
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: list a bridge's configuration profiles", annotations=_READ_ONLY)
async def get_bridge_profiles(
    bridge_id: int,
) -> str:
    """List the configuration profiles of an MT4 bridge / MT5 gateway.

    Endpoint: POST bridge/profile/all.

    Every bridge has the profile "Current state": its running configuration, created
    the first time get_bridge_configuration reads the bridge. The answer also carries
    the client's custom-named profiles of OTHER bridges — check each row's bridgeId.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).

    Returns {items[{profileId, bridgeId, profileName, lastRevision, lastSavedRevision,
    created, isDeleted}]}.
      - lastRevision: the newest revision; every profile write creates one. It is what
        save_bridge_profile takes.
      - lastSavedRevision: what apply_bridge_profile deploys. lastRevision above it =
        staged, unsaved edits; discard_bridge_profile_changes(profile_id,
        lastSavedRevision) drops them.
      - Revision ids are global numbers, not 1, 2, 3 per profile, and "Current state"
        gets new ones after every apply — read them again, do not remember them.

    An unknown bridge_id is a 404; one outside the PAT's role, or another client's, is a
    403 "No access".
    """
    result = await _post("/api/v1/config/bridge/profile/all", {"bridgeId": bridge_id})
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: read a profile's defaults and per-symbol rows", annotations=_READ_ONLY)
async def get_bridge_configuration(
    bridge_id: int,
    profile_id: int | None = None,
    revision: int | None = None,
    core_symbol_search: str | None = None,
    parameters: list[str] | None = None,
    shape: str = "compact",
    view: str = "All",
    skip: int = 0,
    take: int = 20,
    verbose: bool = False,
) -> str:
    """Read an MT4 bridge / MT5 gateway profile: defaults plus per-symbol rows.

    SIZE: shape="full" is ~11k chars per symbol row (a 100-row page was ~1.1 MB).
    The default "compact" keeps each parameter's value only (~10x smaller).

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).
        profile_id, revision: omit both to read "Current state" at its newest
            revision, staged edits included. A profile_id needs its revision too
            (lastRevision of get_bridge_profiles); alone it is a 404.
        core_symbol_search: substring of the core symbol, e.g. "eurusdr1".
        parameters: return only these, by JSON key or API type, e.g.
            ["askMarkup", "BidMarkup", "virtualLiquidityPool"]; coreSymbol and
            isActive stay. A name no row has: `parametersNotFound`. Not for "full".
        shape: "compact" — value per parameter, plus `nonDefault` / `unsaved` /
            `errors` name lists per row (no list = none); "summary" — only
            parameters that differ from the default; "full" — the raw payload.
        view: "All" — every symbol; "Overrides" — only the symbols the profile
            overrides (on "Current state": edits not applied yet; no rows = all live).
        skip, take: page over the symbol rows, take 1-1000. metaData.total = all
            rows; metaData.hasMore is computed here (the Cloud always says false).
        verbose: with shape="full", keep the static symbol / ME / pool arrays;
            refs.liquidityPools then lists, with ids, the pools of the user who
            issued the PAT.

    Returns {profile, metaData, defaults, items[][, hint]}; profile.profileId and
    lastRevision feed update_bridge_parameter / save_bridge_profile. Listed: symbols
    in a pool of the client; isActive false = no pool set here. 0 rows, or fewer than expected, on a bridge
    get_bridges lists: the rows follow the roles of the user who issued the PAT,
    not the PAT's role - get_faq("bridge_profile_no_rows").

    A bare 500 = the bridge is Offline - get_faq("bridge_offline") - or bridge_id is
    not this client's.
    """
    if shape not in ("compact", "summary", "full"):
        return json.dumps({"error": "shape must be 'compact', 'summary' or 'full'"})
    if view not in ("All", "Overrides"):
        return json.dumps({"error": "view must be 'All' or 'Overrides'"})
    if profile_id is not None and revision is None:
        return json.dumps({"error": "profile_id needs revision as well (lastRevision of "
                                    "get_bridge_profiles): the Cloud answers 404 'Profile not "
                                    "found' for a profile without one. Omit both to read "
                                    "'Current state'. Nothing was sent."})
    body: dict[str, Any] = {
        "bridgeId": bridge_id,
        "pagination": {"skip": skip, "take": take},
        "view": view,
    }
    if profile_id is not None:
        body["profile"] = {"profileId": profile_id, "revision": revision}
    if core_symbol_search:
        body["coreSymbolSearchTerm"] = core_symbol_search
    try:
        result = await _post("/api/v1/config/bridge/profile/configuration", body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 500:
            raise
        # The Cloud asks the running bridge for its configuration and answers a bare
        # 500 {status, traceId} when it gets none: get_faq("bridge_offline").
        raise httpx.HTTPStatusError(
            f"{exc} | hint: a bare 500 here means the bridge is Offline "
            "(get_bridge_statuses; what to do: get_faq(\"bridge_offline\")) or bridge_id is "
            "not one of this client's (get_bridges)",
            request=exc.request, response=exc.response) from None
    _true_has_more(result, skip)
    # 0 rows with a filter of the user's own is the filter's doing, not the roles'.
    filtered = bool(core_symbol_search) or view != "All"
    if shape == "full":
        full = _compact_config(result, verbose)
        if not filtered:
            _hint_if_empty(full, "bridge_profile_no_rows", skip)
        return json.dumps(full, indent=2)

    wanted = _wanted_parameters(parameters) if parameters else None
    out: dict[str, Any] = {
        "shape": shape,
        "profile": result.get("profile"),
        "metaData": result.get("metaData"),
    }
    if isinstance(result.get("defaults"), dict):
        out["defaults"] = _shape_bridge_row(result["defaults"], shape, wanted)
    out["items"] = [_shape_bridge_row(r, shape, wanted)
                    for r in result.get("items", []) if isinstance(r, dict)]
    rows = [r for r in (result.get("defaults"), *result.get("items", [])) if isinstance(r, dict)]
    if parameters and rows:
        known = {name.lower() for row in rows for key, val in row.items()
                 for name in (key, str(val.get("type", "")) if isinstance(val, dict) else "")}
        missing = [p for p in parameters if not _wanted_parameters([p]) & known]
        if missing:
            out["parametersNotFound"] = missing
    if not filtered:
        _hint_if_empty(out, "bridge_profile_no_rows", skip)
    return json.dumps(out, separators=(",", ":"))


def _wanted_parameters(names: list[str]) -> set[str]:
    """The names of a `parameters` filter, lower case, each API type with the key its value
    has in a row: "MtSymbolNames" is takerSymbolMapping there, and the row does not say so."""
    keys = {name.lower(): spec["key"].lower()
            for name, spec in (*_STRUCTURED.items(), *_OWN_TOOL.items())}
    keys.update({name.lower(): key.lower() for name, key in _ROW_KEYS.items()})
    lower = {name.lower() for name in names}
    return lower | {keys[name] for name in lower if name in keys}


# --- Structured parameters ----------------------------------------------------------------
#
# A structured parameter of a bridge profile is a list of rules, not one number. Each has
# an endpoint of its own under bridge/profile/parameter/, and that endpoint checks the
# value when it is written (a 400 with the reason). The generic bridge/profile/parameter
# stores the value of such a type as text and checks nothing: a malformed rule is staged
# without an error and only skipped when the profile is applied. So update_bridge_parameter
# refuses these types, and the tools below go to their endpoints.
#
# Keyed by the API type name:
#   path  - the endpoint under bridge/profile/parameter/: update = POST <path>,
#           reset = POST <path>/reset, delete = DELETE <path>
#   field - the request field that carries {valueType, isDefault, isReadOnly, value}
#   key   - the parameter's key in a row of bridge/profile/configuration; its `value`
#           has the shape the update takes
#   scope - "any", "symbol" (a core symbol is required) or "default" (none allowed)
#   mt    - only for a type one MT version has: "MT4" or "MT5" (MTBridgeParameters)

_PROFILE_PARAMETER = "/api/v1/config/bridge/profile/parameter"

# A result that stands right before a live or an irreversible step says who decides it: a
# client may run every tool without a prompt, and then this line is the last word the model
# reads before the call.
_ASK_BEFORE_APPLY = ("not live yet. {tool} makes it live: show the user every saved value, old "
                     "and new, and call it only after their explicit yes, with revision=the "
                     "saved revision they were shown")
_ASK_BEFORE_DELETE = (" - it cannot be undone: show this plan to the user, and send that only "
                      "after their explicit yes")

_STRUCTURED: dict[str, dict[str, str]] = {
    "RandomMarkup": {"path": "random-markup", "field": "bridgeParameter",
                     "key": "randomMarkup", "scope": "any"},
    "ExecutionDelay": {"path": "execution-delay", "field": "bridgeParameter",
                       "key": "executionDelay", "scope": "any"},
    "BestExecution": {"path": "best-execution", "field": "bridgeParameter",
                      "key": "bestExecution", "scope": "any"},
    "SpreadBetting": {"path": "spread-betting", "field": "bridgeParameter",
                      "key": "spreadBetting", "scope": "any"},
    "PriceBands": {"path": "price-band", "field": "parameter",
                   "key": "priceBand", "scope": "any"},
    "ExecutionPriceBands": {"path": "execution-price-band", "field": "bridgeParameter",
                            "key": "executionPriceBand", "scope": "any"},
    "ApplyMinSpreadToTrades": {"path": "apply-min-spread-to-trades", "field": "bridgeParameter",
                               "key": "applyMinSpreadToTrades", "scope": "symbol"},
    "ApplyMaxSpreadToTrades": {"path": "apply-max-spread-to-trades", "field": "bridgeParameter",
                               "key": "applyMaxSpreadToTrades", "scope": "symbol"},
    "VirtualLiquidityPoolsToGroupsMapping": {"path": "vlp-group", "field": "bridgeParameter",
                                             "key": "virtualLiquidityPoolsToGroupsMapping",
                                             "scope": "default"},
    "VirtualLiquidityPoolsToAccountsMapping": {"path": "vlp-account", "field": "bridgeParameter",
                                               "key": "virtualLiquidityPoolsToAccountsMapping",
                                               "scope": "default"},
    "VirtualLiquidityPoolsToStatusesMapping": {"path": "vlp-status", "field": "bridgeParameter",
                                               "key": "virtualLiquidityPoolsToStatusesMapping",
                                               "scope": "default", "mt": "MT4"},
    "DealersOverridingPrices": {"path": "dealers-overriding-prices", "field": "bridgeParameter",
                                "key": "dealersOverridingPrices", "scope": "default",
                                "mt": "MT5"},
}

# Two more have an endpoint and a tool of their own; their reset and delete go there too.
_OWN_TOOL: dict[str, dict[str, str]] = {
    "VirtualLiquidityPool": {"path": "liquidity-pool", "key": "virtualLiquidityPool",
                             "scope": "symbol", "tool": "set_bridge_symbol_liquidity_pool"},
    "MtSymbolNames": {"path": "symbol-mapping", "key": "takerSymbolMapping",
                      "scope": "symbol", "tool": "set_bridge_symbol_mapping"},
}

# Parameters the Cloud writes together with another one: that one's endpoint resets and
# deletes them all, so they are routed there.
_COMPANION_OF: dict[str, str] = {
    "PriceBandsMarkupMode": "PriceBands",
    "ExecutionPriceBandsMarkupMode": "ExecutionPriceBands",
    "MappedSymbolMarkups": "MtSymbolNames",
    "MappedSymbolMinSpreads": "MtSymbolNames",
    "MappedSymbolMaxSpreads": "MtSymbolNames",
    "MappedSymbolABookVolumeIncrement": "MtSymbolNames",
    "MappedSymbolTotalVolumeIncrement": "MtSymbolNames",
}

# Every bridge parameter type the API takes (MTBridgeParameters), and the key of the ones a
# configuration row shows.
_BRIDGE_PARAMETER_TYPES = (
    "BidMarkup", "AskMarkup", "MinimumSpread", "MaximumSpread", "MinimumVolume",
    "MaximumVolume", "IncludedGroups", "ExcludedGroups", "MinQuantityThreshold",
    "BBookMinQuantityThreshold", "StaleFeedTimeout", "StaleSymbolTimeout",
    "Mt4ABookVolumeIncrement", "Mt5ABookVolumeIncrement", "TotalVolumeIncrement", "Monitoring",
    "ExecutionDelay", "NettedABookCoverageAccount", "OneToOneABookCoverageAccount",
    "BBookCoverageAccount", "ABookCoverageAccountUseClientVolume", "ManualHedgingGroups",
    "BBookCoverageAccountRemoveGroupMarkup", "VirtualLiquidityPool", "QuotesMonitoring",
    "TargetSpreadPct", "ForceTargetSpread", "PendingExecutionTimeout",
    "UseOpeningHedgingMultiplier", "VirtualLiquidityPoolsToGroupsMapping",
    "MarketDataSnapshotInterval", "VirtualLiquidityPoolsToAccountsMapping",
    "PriceBandsMarkupMode", "PriceBands", "MtSymbolNames", "RandomMarkup", "SpreadBetting",
    "BestExecution", "ExecutionPriceBandsMarkupMode", "ExecutionPriceBands",
    "EnableNegativeSpreadProtection", "EnableNegativeSpreadMarkup", "ThrottleBypass",
    "ApplyMinSpreadToTrades", "ApplyMaxSpreadToTrades", "MappedSymbolMarkups",
    "MappedSymbolMinSpreads", "MappedSymbolMaxSpreads", "MappedSymbolABookVolumeIncrement",
    "MappedSymbolTotalVolumeIncrement", "DealersOverridingPrices",
    "Mt4AutoConfirmDealerRequests", "Mt5AutoConfirmDealerRequests",
    "VirtualLiquidityPoolsToStatusesMapping",
)
_ROW_KEYS: dict[str, str] = {
    "Mt4ABookVolumeIncrement": "aBookVolumeIncrement",
    "Mt5ABookVolumeIncrement": "aBookVolumeIncrement",
    "Mt4AutoConfirmDealerRequests": "autoConfirmDealerRequests",
    "Mt5AutoConfirmDealerRequests": "autoConfirmDealerRequests",
    "BBookMinQuantityThreshold": "bBookMinQuantityThreshold",
    **{name: name[0].lower() + name[1:] for name in (
        "BidMarkup", "AskMarkup", "MinimumSpread", "MaximumSpread", "MinimumVolume",
        "MaximumVolume", "IncludedGroups", "ExcludedGroups", "MinQuantityThreshold",
        "TotalVolumeIncrement", "TargetSpreadPct", "ForceTargetSpread",
        "UseOpeningHedgingMultiplier", "MarketDataSnapshotInterval",
        "EnableNegativeSpreadProtection", "EnableNegativeSpreadMarkup", "ThrottleBypass")},
}


def _bridge_type_name(parameter_type: str) -> str:
    """The API spelling of a bridge parameter type, matched without regard to letter case;
    "" for a name the API does not have."""
    wanted = parameter_type.strip().lower()
    return next((name for name in _BRIDGE_PARAMETER_TYPES if name.lower() == wanted), "")


def _typed_route(name: str) -> tuple[str, dict[str, str]] | None:
    """(the parameter whose endpoint handles `name`, that entry), or None for a simple one."""
    main = _COMPANION_OF.get(name, name)
    entry = _STRUCTURED.get(main) or _OWN_TOOL.get(main)
    return (main, entry) if entry else None


def _written_together(main: str) -> list[str]:
    """`main` and the parameters its endpoint writes, resets and deletes with it."""
    return [main, *(name for name, of in _COMPANION_OF.items() if of == main)]


def _scope_error(name: str, scope: str, core_symbol: str | None) -> str:
    if scope == "symbol" and not core_symbol:
        return f"{name} is set per symbol only: pass core_symbol."
    if scope == "default" and core_symbol:
        return (f"{name} is a gateway-wide setting: the Cloud refuses it per symbol. "
                "Omit core_symbol.")
    return ""


def _refusal(message: str, **extra: Any) -> str:
    return json.dumps({"error": f"{message} Nothing was sent.", **extra}, indent=2)


# "Current state" is the running configuration. The portal offers it only Save & Apply, one
# step, and shows no Apply for a "Current state" that is saved but not applied - a state the
# API accepts. So the server never saves it on its own: the apply saves and deploys together.
_CURRENT_STATE_NO_SAVE = (
    "'Current state' is not saved on its own: as in the portal, a change there is saved "
    "and applied in one step. Show the user the staged values, old and new; on their yes "
    "{apply} saves the staged edits and deploys them; on a no {discard} drops them. A "
    "change meant to wait goes into a custom profile.")


def _next_on_current(apply: str, discard: str) -> str:
    """What follows a write staged on "Current state": one confirmed step, or a discard.
    `apply` names the revision the user is shown, so that the apply deploys that one."""
    return (f"not live yet. On 'Current state' save and apply are one step: show the user "
            f"every staged value, old and new; on their explicit yes {apply} saves and deploys "
            f"that revision, and refuses if the profile changed after it; on a no {discard} "
            "drops it - never save 'Current state' alone")


# Whose staged edits. The Cloud keeps no author of a profile revision, an apply of "Current
# state" deploys every unsaved edit and a discard drops every one - a colleague's from the
# portal as well. So this process remembers the revisions its own writes made, each with
# the revision the profile was at just before: {(kind, profileId): {new: (before, what)}}.
# The unsaved edits of a profile are all this server's when the way from lastRevision down
# to lastSavedRevision runs through remembered writes only. A restart forgets them: then no
# edit is known to be this server's, and a discard asks first. An edit someone stages
# between the read before a write and the write itself is not seen.
_OWN_WRITES: dict[tuple[str, int], dict[int, tuple[int, str]]] = {}
_OTHERS_STAGED = ("the profile also holds staged edits that are not known to be yours: an "
                  "apply deploys them too, so show them to the user as well; on a no undo "
                  "only your own - a discard would drop theirs")


async def _profile_now(kind: str, profile_id: int) -> dict[str, Any]:
    """The profile's own row - profileId, profileName, lastRevision, lastSavedRevision -
    read by its id alone: profile/details with no revision answers for the newest one and
    needs no bridge or set id. {} when the Cloud does not answer it. kind: "bridge" / "set"."""
    path = "/api/v1/config/bridge/profile/details" if kind == "bridge" \
        else _SET_PROFILE + "/details"
    try:
        result = await _post(path, {"profileId": profile_id})
    except httpx.HTTPError:
        return {}
    profile = result.get("profile") if isinstance(result, dict) else None
    return profile if isinstance(profile, dict) else {}


def _note_write(kind: str, profile_id: Any, before: Any, after: Any, what: str) -> None:
    """Remember that this server's write took the profile from revision `before` to `after`."""
    if _is_int(profile_id) and _is_int(before) and _is_int(after) and after != before:
        _OWN_WRITES.setdefault((kind, profile_id), {})[after] = (before, what)


def _write_label(name: Any, symbol: str | None, reset: Any = None) -> str:
    """One staged write in words, for the list of this server's own edits."""
    return (f"reset of {'/'.join(reset)}" if reset else str(name)) \
        + f" - {symbol or 'the default'}"


async def _noted(kind: str, profile_id: int, what: str, send) -> Any:
    """Run a write whose answer is the profile's row, and remember the revision it made.
    For the tools that take no bridge or set id: the profile is read by its id first."""
    before = (await _profile_now(kind, profile_id)).get("lastRevision")
    result = await send()
    if isinstance(result, dict):
        _note_write(kind, profile_id, before, result.get("lastRevision"), what)
        if _is_int(before) and not _own_staged(kind, {**result, "profileId": profile_id})[0]:
            result["othersStaged"] = _OTHERS_STAGED
    return result


def _forget_dropped(kind: str, profile_id: Any, saved: Any) -> None:
    """After a discard: the remembered writes above the saved revision are gone with it."""
    writes = _OWN_WRITES.get((kind, profile_id), {})
    for revision in [r for r in writes if _is_int(saved) and r > saved]:
        del writes[revision]


def _own_staged(kind: str, profile: dict[str, Any]) -> tuple[bool, list[str]]:
    """(whether every unsaved revision of the profile is a write of this server, what this
    server staged among them, oldest first). Nothing unsaved: (True, [])."""
    last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
    if last == saved:
        return True, []
    writes = _OWN_WRITES.get((kind, profile.get("profileId")), {})
    mine = [writes[r][1] for r in sorted(writes)
            if _is_int(saved) and _is_int(last) and saved < r <= last]
    revision, steps = last, 0
    while revision != saved and revision in writes and steps <= len(writes):
        revision, steps = writes[revision][0], steps + 1
    return revision == saved, mine


def _others_staged_refusal(profile: dict[str, Any], mine: list[str], undo: str,
                           read: str) -> str:
    """The refusal of a discard that would drop edits this server did not stage."""
    return _refusal(
        f"profile {profile.get('profileId')} holds staged edits that are not known to be "
        f"yours (its revisions above {profile.get('lastSavedRevision')}, up to "
        f"{profile.get('lastRevision')}): someone else staged them, or this server did "
        "before it was last restarted. A discard drops every unsaved edit, theirs too. To "
        f"take back only your own: {undo} for each parameter you staged - and where the "
        "parameter already held a staged value before yours, stage that value again "
        f"instead. To drop all of them: show the user every staged value ({read}) and, on "
        "their yes, call again with others_too=True.", yours=mine)


def _bridge_is_current(profile: dict[str, Any]) -> bool:
    return str(profile.get("profileName") or "").strip() == _CURRENT_STATE


async def _bridge_profile_rows(bridge_id: int) -> list[dict[str, Any]]:
    """The profiles of bridge_id: bridge/profile/all also lists other bridges' custom ones."""
    profiles = await _post("/api/v1/config/bridge/profile/all", {"bridgeId": bridge_id})
    rows = [p for p in (profiles.get("items") or []) if isinstance(p, dict)] \
        if isinstance(profiles, dict) else []
    return [p for p in rows if str(p.get("bridgeId")) == str(bridge_id)]


def _apply_revision_refusal(profile: dict[str, Any], revision: Any, current: bool,
                            read: str, save: str) -> str:
    """Why an apply must not run at `revision`, or "". The Cloud's apply names no revision:
    it deploys whatever the profile holds when it runs. So the revision whose values the
    user was shown is compared with the profile first - on "Current state" with its newest
    revision, which the apply saves; on a custom profile with the saved one, which the
    apply deploys."""
    last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
    if current:
        if revision == last:
            return ""
        return (f"'Current state' is at revision {last}, not at {revision}, the revision the "
                "user was shown: it changed since - an edit staged or dropped, by you or by "
                "someone else, or an apply, which renumbers it. Applying now would put values "
                f"live that the user has not seen. Read what is staged now ({read}), show the "
                "user every value, old and new, and only after their yes call again with "
                f"revision={last}.")
    if revision == saved:
        return ""
    return (f"the apply deploys the profile's saved revision, {saved}, and {revision} is not "
            "it" + (f": revision {last} holds edits that are staged and not saved - {save} "
                    "first" if revision == last else ": the profile was saved again since")
            + f". Show the user the values of revision {saved} ({read}), and only after "
              f"their yes call again with revision={saved}.")


async def _save_current_state(path: str, profile: dict[str, Any],
                              revision: int) -> dict[str, Any] | None:
    """Save the staged edits of a "Current state" right before its apply; None when nothing
    is staged. `revision` is the one the user approved, checked to be the profile's newest:
    it is named in the save, so an edit staged after that check is not saved with it.
    {ok, revision, httpStatus?, body?}."""
    if revision == profile.get("lastSavedRevision"):
        return None
    result = await _post_status(path, {"profileId": profile.get("profileId"),
                                       "revision": revision})
    if not result.get("ok"):
        return {"ok": False, "revision": revision, "httpStatus": result.get("httpStatus"),
                "body": result.get("body")}
    return {"ok": True, "revision": revision}


def _bridge_type_refusal(parameter_type: str) -> str:
    """The refusal for a name that is no bridge parameter type: the API would answer a 400."""
    return _refusal(f"{parameter_type!r} is not a bridge parameter type.",
                    types=list(_BRIDGE_PARAMETER_TYPES))


async def _own_profile(bridge_id: int, profile_id: int) -> tuple[str, dict[str, Any], str]:
    """(bridge type "MT4" / "MT5", the profile's row, error) for a profile of bridge_id.

    The profile must be one of the bridge's own: bridge/profile/all also lists the client's
    named profiles of other bridges, whose symbols and MT version are another bridge's.
    """
    bridges = await _post("/api/v1/config/bridge/all", {})
    kind = next((str(b.get("type")) for b in bridges.get("items") or []
                 if isinstance(b, dict) and str(b.get("id")) == str(bridge_id)), "")
    if not kind:
        return "", {}, f"bridge {bridge_id} is not one of this client's bridges (get_bridges)."
    profiles = await _post("/api/v1/config/bridge/profile/all", {"bridgeId": bridge_id})
    own = [p for p in profiles.get("items") or []
           if isinstance(p, dict) and str(p.get("bridgeId")) == str(bridge_id)]
    match = next((p for p in own if str(p.get("profileId")) == str(profile_id)), None)
    if match is None:
        names = ", ".join(f"{p.get('profileId')} ({p.get('profileName')})" for p in own)
        return kind, {}, (f"profile {profile_id} is not a profile of bridge {bridge_id}; "
                          f"its profiles: {names or 'none'}.")
    return kind, match, ""


async def _profile_row(bridge_id: int, profile_id: int, revision: Any,
                       core_symbol: str | None) -> dict[str, Any] | None:
    """The configuration row of core_symbol at `revision` of the profile - its `defaults`
    when core_symbol is None. None when no row has exactly that name (letter case aside):
    the profile lists only the symbols that are in one of the client's pools."""
    body: dict[str, Any] = {"bridgeId": bridge_id, "view": "All",
                            "pagination": {"skip": 0, "take": 1000 if core_symbol else 1},
                            "profile": {"profileId": profile_id, "revision": revision}}
    if core_symbol:
        body["coreSymbolSearchTerm"] = core_symbol
    result = await _post_500_hint("/api/v1/config/bridge/profile/configuration", body,
                                  "the bridge is Offline (get_bridge_statuses): the Cloud "
                                  "reads the configuration from the running bridge",
                                  _BRIDGE_UNREADABLE_HINT)
    if not core_symbol:
        defaults = result.get("defaults")
        return defaults if isinstance(defaults, dict) else None
    wanted = core_symbol.lower()
    return next((row for row in result.get("items") or [] if isinstance(row, dict)
                 and str(row.get("coreSymbol", "")).lower() == wanted), None)


def _field_state(row: dict[str, Any] | None, key: str | None) -> dict[str, Any] | None:
    """The value of one parameter of a configuration row, with the flags that matter."""
    field = row.get(key) if isinstance(row, dict) and key else None
    if not _is_bridge_param(field):
        return None
    state: dict[str, Any] = {"value": field.get("value")}
    for flag in ("isChanged", "isUnsaved", "isReadOnly"):
        if field.get(flag):
            state[flag] = True
    if field.get("errors"):
        state["errors"] = field["errors"]
    return state


async def _staged_write(send, bridge_id: int, profile: dict[str, Any], core_symbol: str | None,
                        key: str | None, before: dict[str, Any] | None,
                        **extra: Any) -> str:
    """Send one profile write and report it with the parameter read back from the new
    revision. A refusal comes back as {error, httpStatus, body}."""
    what = _write_label(extra.get("parameterType") or key, core_symbol, extra.get("reset"))
    result = await send()
    if not result["ok"]:
        now: dict[str, Any] | None = None
        if int(result.get("httpStatus") or 0) >= 500:
            try:
                now = (await _own_profile(bridge_id, profile["profileId"]))[1] or None
            except httpx.HTTPError:
                now = None
        _note_write("bridge", profile["profileId"], profile.get("lastRevision"),
                    (now or {}).get("lastRevision"), what)
        return _refused_write(result, profile.get("lastRevision"), now,
                              "discard_bridge_profile_changes(profile_id, lastSavedRevision).")
    written = result.get("body") if isinstance(result.get("body"), dict) else {}
    _note_write("bridge", profile["profileId"], profile.get("lastRevision"),
                written.get("lastRevision"), what)
    after = None
    unreadable = ""
    if isinstance(written.get("lastRevision"), int):
        try:
            row = await _profile_row(bridge_id, profile["profileId"],
                                     written["lastRevision"], core_symbol)
            after = _field_state(row, key)
        except httpx.HTTPStatusError as exc:
            unreadable = str(exc)[:600]
    out: dict[str, Any] = {
        "staged": True, **extra,
        "coreSymbol": core_symbol or "(default)",
        "profile": {k: written.get(k) for k in ("profileId", "lastRevision", "lastSavedRevision")},
        "before": before, "after": after,
        "next": (_next_on_current(f"apply_bridge_profile({bridge_id}, {profile['profileId']}, "
                                  f"revision={written.get('lastRevision')})",
                                  "discard_bridge_profile_changes(profile_id, "
                                  "profile.lastSavedRevision)")
                 if _bridge_is_current(profile) else
                 "save_bridge_profile(bridge_id, profile_id, profile.lastRevision), then "
                 "apply_bridge_profile"),
    }
    if not _own_staged("bridge", {**written, "profileId": profile["profileId"]})[0]:
        out["othersStaged"] = _OTHERS_STAGED
    if unreadable:
        out["next"] = "discard_bridge_profile_changes(profile_id, profile.lastSavedRevision)"
        out["warning"] = ("the value is staged, and the profile could not be read back with "
                          "it: " + unreadable)
    if after and after.get("errors"):
        out["warning"] = ("the profile reports errors for the value read back: fix it before "
                          "saving, or the apply will skip it")
    return json.dumps(out, indent=2)


@mcp.tool(title="Bridges: stage a parameter value in a profile", annotations=_CLOUD_WRITE)
async def update_bridge_parameter(
    profile_id: int,
    parameter_type: str,
    string_value: str,
    core_symbol: str | None = None,
) -> str:
    """Stage a parameter value; see get_recipe("bridge_profile_change").

    Endpoint: POST bridge/profile/parameter.

    Staged, not live: apply_bridge_profile on the user's yes (on "Current state" it
    saves and deploys). Every call creates a profile revision. Written and still not
    in force: get_faq("bridge_change_not_live").

    Gotchas:
      - core_symbol is NOT checked. A misspelt symbol is accepted (200) and staged as
        an override no read shows — copy names from get_bridge_configuration.
      - Simple values only. A structured type (a list of rules) is refused, nothing
        sent: this endpoint would store it unchecked and the apply would skip a bad
        rule. RandomMarkup, ExecutionDelay, BestExecution, SpreadBetting, PriceBands,
        ExecutionPriceBands, ApplyMin/MaxSpreadToTrades, the pool mappings:
        set_bridge_structured_parameter. MtSymbolNames, MappedSymbol*:
        set_bridge_symbol_mapping. VirtualLiquidityPool:
        set_bridge_symbol_liquidity_pool.
      - A type the bridge's MT version does not have is a 500 "... can't be set for";
        an unknown name is refused, nothing sent.
      - To clear a value use delete_bridge_parameter; an empty string is a 400.

    Args:
        profile_id: profile to edit (get_bridge_profiles).
        parameter_type: the API type name: "AskMarkup" / "BidMarkup" and
            "MinimumSpread" / "MaximumSpread" (points), "TargetSpreadPct",
            "ForceTargetSpread" ("True"/"False"), "MinimumVolume" / "MaximumVolume"
            (lots), "TotalVolumeIncrement", "ThrottleBypass",
            "EnableNegativeSpreadMarkup", ...
        string_value: the value as a string ("10", "True"). "Maximum" is sent as the
            largest number for MaximumSpread / MaximumVolume /
            BBookMinQuantityThreshold (the Cloud rejects the word with a 400).
        core_symbol: symbol for a per-symbol override, e.g. "EURUSDr1". Omit to set
            the gateway-wide default (needs the permission
            CanEditBridgeProfileDefaultParameters).

    Returns the profile: {profileId, profileName, lastRevision, lastSavedRevision, ...}.
    """
    name = _bridge_type_name(parameter_type)
    if not name:
        return _bridge_type_refusal(parameter_type)
    route = _typed_route(name)
    if route:
        tool = route[1].get("tool", "set_bridge_structured_parameter")
        return _refusal(f"{parameter_type} is a structured parameter: use {tool}. Its own "
                        "endpoint checks the value when it is written; this one would store "
                        "it unchecked, and a malformed value is only skipped at apply.")
    # The server stores "Maximum" sentinels as max ints but rejects the literal
    # word "Maximum" on write (HTTP 400). Translate for the affected params.
    if string_value.strip().lower() == "maximum":
        _maximum_int = {
            "MaximumSpread": "2147483647",
            "MaximumVolume": "21474836.47",
            "BBookMinQuantityThreshold": "21474836.47",
        }
        string_value = _maximum_int.get(name, string_value)
    body: dict[str, Any] = {
        "profileId": profile_id,
        "type": name,
        "stringValue": string_value,
    }
    if core_symbol:
        body["coreSymbol"] = core_symbol

    async def send():
        return await _post("/api/v1/config/bridge/profile/parameter", body)

    result = await _noted("bridge", profile_id, _write_label(name, core_symbol), send)
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: stage the removal of a parameter in a profile", annotations=_CLOUD_WRITE)
async def delete_bridge_parameter(
    profile_id: int,
    parameter_type: str,
    core_symbol: str | None = None,
) -> str:
    """Stage the removal of a parameter in a bridge/gateway profile.

    Endpoint: DELETE bridge/profile/parameter.

    The profile marks the parameter as deleted. After apply_bridge_profile the
    bridge drops it: a per-symbol value falls back to the
    gateway-wide default, a gateway-wide default to the bridge's built-in value.
    Staged, not live; every call creates a profile revision.

    This does not undo a staged edit — reset_bridge_parameter (one parameter) and
    discard_bridge_profile_changes (every unsaved edit) do that.

    A structured parameter goes to its own endpoint, which also deletes what it is
    written with: PriceBands with its markup mode, ExecutionPriceBands likewise,
    MtSymbolNames (MT4 symbol mapping) with the five MappedSymbol* settings, and the
    primary pool (VirtualLiquidityPool) the way remove_bridge_symbol_liquidity_pool
    does. `deletedTogether` in the answer names them.

    Args:
        profile_id: profile to edit (get_bridge_profiles).
        parameter_type: the API type name, e.g. "AskMarkup", "RandomMarkup". A name that
            is no bridge parameter type is refused, nothing sent.
        core_symbol: the symbol whose value to remove. NOT checked: a misspelt name
            is accepted (200), staged, and shown by no read. Omit to remove the
            gateway-wide default. Required for VirtualLiquidityPool, MtSymbolNames and
            ApplyMin/MaxSpreadToTrades; refused for the liquidity-pool mappings.

    Returns the profile: {profileId, profileName, lastRevision, lastSavedRevision, ...}.
    """
    name = _bridge_type_name(parameter_type)
    if not name:
        return _bridge_type_refusal(parameter_type)
    route = _typed_route(name)
    if route:
        main, entry = route
        scope_error = _scope_error(main, entry["scope"], core_symbol)
        if scope_error:
            return _refusal(scope_error)
        body: dict[str, Any] = {"profileId": profile_id}
        if core_symbol:
            body["coreSymbol"] = core_symbol

        async def send_typed():
            return await _delete(f"{_PROFILE_PARAMETER}/{entry['path']}", body)

        result = await _noted("bridge", profile_id,
                              _write_label(f"removal of {name}", core_symbol), send_typed)
        if isinstance(result, dict):
            result["deletedTogether"] = _written_together(main)
        return json.dumps(result, indent=2)
    body = {
        "profileId": profile_id,
        "type": name,
    }
    if core_symbol:
        body["coreSymbol"] = core_symbol

    async def send():
        return await _delete(_PROFILE_PARAMETER, body)

    result = await _noted("bridge", profile_id,
                          _write_label(f"removal of {name}", core_symbol), send)
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: stage a rule-type parameter in a profile", annotations=_CLOUD_WRITE)
async def set_bridge_structured_parameter(
    bridge_id: int,
    profile_id: int,
    parameter_type: str,
    value: dict[str, Any],
    core_symbol: str | None = None,
) -> str:
    """Stage a rule-type parameter; see get_recipe("bridge_profile_change").

    POST bridge/profile/parameter/<type>: a wrong rule is answered 400 with the reason
    (nothing staged). Staged, not live: apply_bridge_profile, on the user's yes.

    Args:
        bridge_id, profile_id: the bridge (get_bridges) and a profile of it.
        parameter_type and the keys of value (surest: read get_bridge_configuration(
          bridge_id, shape="full", parameters=[<type>]), change `value`, send it):
          RandomMarkup, ExecutionDelay: {ranges: [{minValue, maxValue, groups,
            logins}]}; an ExecutionDelay range may add lastLook (MT5).
          BestExecution: {enabledGroups, enabledLogins, disabledGroups, disabledLogins}.
          SpreadBetting: {type: Static, multiplier} or {type: Realtime, currency}.
          PriceBands: {markupMode: 0 or 1, priceBands: [{volume, markup}]}.
          ExecutionPriceBands: {markupMode, rules: [{groups, logins, countries,
            priceBands}]}.
          ApplyMinSpreadToTrades, ApplyMaxSpreadToTrades (per symbol): {default:
            {applyToABook, applyToBBook}, overrides}.
          Gateway-wide: VirtualLiquidityPoolsToGroupsMapping, ...ToAccountsMapping,
            ...ToStatusesMapping (MT4): {mappings: [{virtualLiquidityPoolId,
            groups / accounts / statuses}]}; DealersOverridingPrices (MT5):
            {items: [{groupPattern, logins}]}.
        value: the rule, or the whole parameter object as read. An empty rule is
            refused; delete_bridge_parameter removes a parameter.
        core_symbol: a symbol of the profile; omit for the gateway-wide value.

    Refused before sending: another type (MT symbol names: set_bridge_symbol_mapping;
    the primary pool: set_bridge_symbol_liquidity_pool), a profile of another bridge, a
    symbol the profile does not list, a wrong scope, Last Look on MT4 or a type of the
    other MT version, a parameter read-only for this PAT.

    Returns {staged, parameterType, coreSymbol, profile, before, after[, warning]};
    after is read back, with `errors` if the profile finds the value wrong.
    """
    name = _bridge_type_name(parameter_type)
    if name in _OWN_TOOL:
        return _refusal(f"{name} has a tool of its own: {_OWN_TOOL[name]['tool']}.")
    if name not in _STRUCTURED:
        return _refusal(f"{parameter_type!r} is not a structured parameter of this tool.",
                        structuredTypes=list(_STRUCTURED))
    entry = _STRUCTURED[name]
    scope_error = _scope_error(name, entry["scope"], core_symbol)
    if scope_error:
        return _refusal(scope_error)
    if _is_bridge_param(value):
        value = value["value"]
    if not isinstance(value, dict) or _is_empty_value(value):
        return _refusal("value must be the rule, as get_bridge_configuration(shape=\"full\") "
                        "shows it under `value`. An empty rule sets nothing: to remove the "
                        "parameter use delete_bridge_parameter.")
    kind, profile, error = await _own_profile(bridge_id, profile_id)
    if error:
        return _refusal(error)
    if entry.get("mt") and kind != entry["mt"]:
        return _refusal(f"{name} is a parameter of {entry['mt']} only; bridge {bridge_id} is "
                        f"{kind}.")
    if name == "ExecutionDelay" and kind != "MT5" and any(
            isinstance(r, dict) and r.get("lastLook") for r in value.get("ranges") or []):
        return _refusal(f"Last Look is honoured by MT5 gateways only; bridge {bridge_id} is "
                        f"{kind}.")
    row = await _profile_row(bridge_id, profile_id, profile.get("lastRevision"), core_symbol)
    if row is None:
        return _refusal(f"{core_symbol!r} is not a symbol of profile {profile_id}: it lists "
                        "only symbols that are in a liquidity pool (get_bridge_configuration).")
    before = _field_state(row, entry["key"])
    if before and before.get("isReadOnly"):
        return _refusal(f"the profile marks {name} read-only here for this PAT (a role "
                        "without the permission, or a setting the client may not change).")
    symbol = row.get("coreSymbol") if core_symbol else None
    body: dict[str, Any] = {"profileId": profile_id, entry["field"]: {
        "valueType": "CustomType", "isDefault": False, "isReadOnly": False, "value": value}}
    if symbol:
        body["coreSymbol"] = symbol

    async def send():
        return await _post_status(f"{_PROFILE_PARAMETER}/{entry['path']}", body)

    return await _staged_write(send, bridge_id, profile, symbol, entry["key"], before,
                               parameterType=name)


_MAPPING_FIELDS = ("bidMarkup", "askMarkup", "minSpread", "maxSpread",
                   "aBookVolumeIncrement", "totalVolumeIncrement")
_INT32_MAX = 2_147_483_647
# The Cloud multiplies an increment by 100 000 000 into a 64-bit number.
_MAPPING_INCREMENT_MAX = 92_233_720_368


def _mapping_items(mt_symbols: list[Any]) -> tuple[list[dict[str, Any]], str]:
    """The symbolMappings the endpoint takes, or the reason the list is refused."""
    if not isinstance(mt_symbols, list) or not mt_symbols:
        return [], ("mt_symbols is empty: a mapping needs at least one MT4 name. To remove "
                    "the mapping use delete_bridge_parameter(profile_id, \"MtSymbolNames\", "
                    "core_symbol).")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for number, entry in enumerate(mt_symbols, 1):
        if isinstance(entry, str):
            entry = {"takerSymbol": entry}
        if not isinstance(entry, dict):
            return [], f"entry {number}: give the MT4 name, or an object with takerSymbol."
        unknown = sorted(set(entry) - {"takerSymbol", *_MAPPING_FIELDS})
        if unknown:
            return [], (f"entry {number}: unknown field(s) {unknown}; the fields are "
                        f"takerSymbol, {', '.join(_MAPPING_FIELDS)}.")
        name = entry.get("takerSymbol")
        if not isinstance(name, str) or not name.strip() or name != name.strip() \
                or len(name) > 255:
            return [], (f"entry {number}: takerSymbol must be the MT4 symbol name, 1-255 "
                        "characters, without leading or trailing spaces.")
        if name.lower() in seen:
            return [], f"{name!r} is listed twice."
        seen.add(name.lower())
        item: dict[str, Any] = {"takerSymbol": name}
        for field in _MAPPING_FIELDS:
            number_value = entry.get(field)
            if number_value is None:
                continue
            if isinstance(number_value, bool) or not isinstance(number_value, int):
                unit = "lots" if "Increment" in field else "points"
                return [], (f"{name}: {field} must be a whole number of {unit}"
                            + (" - the Cloud takes no fraction of a lot here."
                               if unit == "lots" else "."))
            low = -_INT32_MAX - 1 if field in ("bidMarkup", "askMarkup") else 0
            high = _MAPPING_INCREMENT_MAX if "Increment" in field else _INT32_MAX
            if not low <= number_value <= high:
                return [], f"{name}: {field} must be between {low} and {high}."
            item[field] = number_value
        if item.get("minSpread", 0) > item.get("maxSpread", _INT32_MAX):
            return [], f"{name}: minSpread is above maxSpread."
        items.append(item)
    return items, ""


@mcp.tool(title="Bridges: set a core symbol's MT4 names", annotations=_CLOUD_WRITE)
async def set_bridge_symbol_mapping(
    bridge_id: int,
    profile_id: int,
    core_symbol: str,
    mt_symbols: list[str | dict[str, Any]],
) -> str:
    """Set a core symbol's MT4 names; see get_recipe("mt4_symbol_mapping").

    The mapping the portal calls "MT Symbols": an MT4 bridge serves a core symbol to
    MT4 under the names set here - one or more,
    each with markups, spreads and volume increments of its own if given. Without a
    mapping it is served under the core symbol's own name. MT4 only: an MT5 gateway has
    no such mapping, and the tool refuses it (the Cloud would stage it and skip it at
    apply).

    POST bridge/profile/parameter/symbol-mapping. Staged, not live:
    apply_bridge_profile on the user's yes (on "Current state" it saves and deploys).

    Args:
        bridge_id: the MT4 bridge (get_bridges, type "MT4").
        profile_id: a profile of that bridge (get_bridge_profiles).
        core_symbol: a symbol of the profile (get_bridge_configuration, coreSymbol).
        mt_symbols: the whole new list - it replaces the current one. Each entry is an
            MT4 name, or {takerSymbol, bidMarkup, askMarkup, minSpread, maxSpread,
            aBookVolumeIncrement, totalVolumeIncrement}: markups and spreads in points,
            increments in whole lots (the Cloud takes no fraction of a lot here).

    Refused before anything is sent: a bridge that is not MT4, a profile of another
    bridge, a symbol the profile does not list, an empty list (to remove the mapping:
    delete_bridge_parameter(profile_id, "MtSymbolNames", core_symbol)), a name listed
    twice, minSpread above maxSpread, a negative spread or increment, a mapping the
    profile marks read-only for this PAT.

    Returns {staged, coreSymbol, profile{profileId, lastRevision, lastSavedRevision},
    before, after[, warning]}: the mapping read from the profile before and after.
      - warning: a setting (markup, spread, increment) the current mapping has and the
        new list gives to no name. The Cloud then keeps it as it is, for the names it was
        set for. To start clean, delete the mapping first, then set it.
      - An increment stored as a fraction of a lot reads as its whole part.
    """
    items, error = _mapping_items(mt_symbols)
    if error:
        return _refusal(error)
    kind, profile, error = await _own_profile(bridge_id, profile_id)
    if error:
        return _refusal(error)
    if kind != "MT4":
        return _refusal(f"bridge {bridge_id} is {kind}: the MT symbol mapping exists on MT4 "
                        "bridges only. An MT5 gateway serves a core symbol under its own name.")
    row = await _profile_row(bridge_id, profile_id, profile.get("lastRevision"), core_symbol)
    if row is None:
        return _refusal(f"{core_symbol!r} is not a symbol of profile {profile_id}: it lists "
                        "only symbols that are in a liquidity pool (get_bridge_configuration).")
    before = _field_state(row, "takerSymbolMapping")
    if before and before.get("isReadOnly"):
        return _refusal("the profile marks the MT symbol mapping of this symbol read-only for "
                        "this PAT (a role without the permission).")
    current = ((before or {}).get("value") or {}).get("symbolMappings") or []
    kept = [field for field in _MAPPING_FIELDS
            if any(isinstance(m, dict) and m.get(field) is not None for m in current)
            and not any(field in item for item in items)]
    symbol = row.get("coreSymbol")
    body = {"profileId": profile_id, "coreSymbol": symbol, "parameter": {
        "valueType": "CustomType", "isDefault": False, "isReadOnly": False,
        "value": {"symbolMappings": items}}}

    async def send():
        return await _post_status(f"{_PROFILE_PARAMETER}/symbol-mapping", body)

    answer = json.loads(await _staged_write(send, bridge_id, profile, symbol,
                                            "takerSymbolMapping", before))
    if kept and answer.get("staged"):
        answer["warning"] = (f"{', '.join(kept)} of the current mapping is given to no name in "
                             "the new list: the Cloud keeps it as it is, for the MT4 names it was "
                             "set for. To start clean: delete_bridge_parameter(profile_id, "
                             "\"MtSymbolNames\", core_symbol), then this tool again.")
    return json.dumps(answer, indent=2)


@mcp.tool(title="Bridges: drop a profile's change to one parameter", annotations=_CLOUD_WRITE)
async def reset_bridge_parameter(
    bridge_id: int,
    profile_id: int,
    parameter_type: str,
    core_symbol: str | None = None,
) -> str:
    """Drop what a bridge profile changes in one parameter.

    Endpoint: POST bridge/profile/parameter/reset.

    On "Current state" this undoes one staged edit; on a named profile the profile stops
    changing that parameter. The running bridge keeps its value. Nothing else in the
    profile moves - discard_bridge_profile_changes drops every unsaved edit at once.
    Staged like any write: a new revision; save and apply as usual.

    A structured parameter is reset at its own endpoint, together with what it is
    written with: PriceBands with its markup mode, ExecutionPriceBands likewise,
    MtSymbolNames with the five MappedSymbol* settings, VirtualLiquidityPool the way
    remove_bridge_symbol_liquidity_pool(mode="reset") does. `reset` in the answer names
    them.

    Args:
        bridge_id, profile_id: the bridge (get_bridges) and a profile of it.
        parameter_type: the API type name, e.g. "AskMarkup", "RandomMarkup",
            "MtSymbolNames".
        core_symbol: a symbol of the profile; omit for the gateway-wide value. Required
            for VirtualLiquidityPool, MtSymbolNames and ApplyMin/MaxSpreadToTrades;
            refused for the liquidity-pool mappings.

    Refused before anything is sent: a type the API does not have, a profile of another
    bridge, a symbol the profile does not list.

    Returns {staged, reset[], coreSymbol, profile{profileId, lastRevision,
    lastSavedRevision}, before, after}: the parameter read from the profile before and
    after (null for the types a configuration row does not show). isChanged false in
    `after` means the profile no longer changes it.
    """
    name = _bridge_type_name(parameter_type)
    if not name:
        return _bridge_type_refusal(parameter_type)
    route = _typed_route(name)
    if route:
        main, entry = route
        path, key, scope = f"{_PROFILE_PARAMETER}/{entry['path']}/reset", entry["key"], \
            entry["scope"]
        together = _written_together(main)
        body: dict[str, Any] = {"profileId": profile_id}
    else:
        main, path, key, scope = name, f"{_PROFILE_PARAMETER}/reset", _ROW_KEYS.get(name), "any"
        together = [name]
        body = {"profileId": profile_id, "type": name}
    scope_error = _scope_error(main, scope, core_symbol)
    if scope_error:
        return _refusal(scope_error)
    _, profile, error = await _own_profile(bridge_id, profile_id)
    if error:
        return _refusal(error)
    row = await _profile_row(bridge_id, profile_id, profile.get("lastRevision"), core_symbol)
    if row is None:
        return _refusal(f"{core_symbol!r} is not a symbol of profile {profile_id}: it lists "
                        "only symbols that are in a liquidity pool (get_bridge_configuration). "
                        "A staged edit of a name it does not list goes with "
                        "discard_bridge_profile_changes.")
    symbol = row.get("coreSymbol") if core_symbol else None
    if symbol:
        body["coreSymbol"] = symbol

    async def send():
        return await _post_status(path, body)

    return await _staged_write(send, bridge_id, profile, symbol, key, _field_state(row, key),
                               reset=together)


async def _per_symbol(call, core_symbols: list[str], profile_id: int,
                      what: str) -> dict[str, Any]:
    """Run one profile write per symbol and fold the results into one summary.

    Each write creates its own revision, so the last successful response carries
    the lastRevision that save_bridge_profile needs. A refusal does not stop the run;
    it is returned with its HTTP status and body (a PAT hint once, not per symbol).

    A call the Cloud does not answer (timeout, dropped connection) does stop it: that
    write may or may not have landed, and without this the exception would throw away
    the record of the symbols already written. The symbol goes to `failed` with
    httpStatus null and the ones not tried to `notAttempted`.
    """
    done: list[str] = []
    failed: list[dict[str, Any]] = []
    not_attempted: list[str] = []
    profile: Any = None
    hint = ""
    # Each write is remembered as this server's, from the revision the one before it left.
    revision = (await _profile_now("bridge", profile_id)).get("lastRevision")
    for index, sym in enumerate(core_symbols):
        try:
            res = await call(sym)
        except httpx.TransportError as exc:
            failed.append({"coreSymbol": sym, "httpStatus": None,
                           "body": f"no answer from the Cloud ({type(exc).__name__}): this write "
                                   "may or may not have been staged"})
            not_attempted = core_symbols[index + 1:]
            break
        if res["ok"]:
            done.append(sym)
            profile = res.get("body")
            if isinstance(profile, dict):
                _note_write("bridge", profile_id, revision, profile.get("lastRevision"),
                            _write_label(what, sym))
                revision = profile.get("lastRevision", revision)
        else:
            failed.append({"coreSymbol": sym, "httpStatus": res["httpStatus"], "body": res.get("body")})
            hint = hint or res.get("hint", "")
    out = {"done": len(done), "failed": failed, "profile": profile}
    if isinstance(profile, dict) and \
            not _own_staged("bridge", {**profile, "profileId": profile_id})[0]:
        out["othersStaged"] = _OTHERS_STAGED
    if not_attempted:
        out["notAttempted"] = not_attempted
    if hint:
        out["hint"] = hint
    return out


@mcp.tool(title="Bridges: set the primary liquidity pool of symbols", annotations=_CLOUD_WRITE)
async def set_bridge_symbol_liquidity_pool(
    profile_id: int,
    core_symbols: list[str],
    matching_engine_id: int,
    liquidity_pool_id: int,
    base_stream_id: int = 1,
) -> str:
    """Set symbols' primary pool in a bridge; see get_recipe("mt5_symbol_quotes").

    This is what makes a core symbol ACTIVE on an MT4 bridge / MT5 gateway:
    isActive in get_bridge_configuration is derived from having a primary pool
    and is not writable itself. Calls the typed endpoint
    POST /bridge/profile/parameter/liquidity-pool once per symbol.

    update_bridge_parameter refuses this parameter (VirtualLiquidityPool).

    Changes are staged. Live only by apply_bridge_profile on the user's yes (on
    "Current state" it saves and deploys). It is one step of several before a symbol
    is quoted: get_recipe("mt5_symbol_quotes") gives them in order.

    One request and one profile revision per symbol, in sequence: hundreds of
    symbols take minutes. Setting the pool a symbol already has is harmless, so a
    run can be repeated.

    Args:
        profile_id: Profile to edit (get_bridge_profiles, or profile.profileId
            from get_bridge_configuration).
        core_symbols: Core symbol names, e.g. ["EURUSD.rs", "GBPUSD.rs"]. Take
            them from get_bridge_configuration items[].coreSymbol.
        matching_engine_id, liquidity_pool_id, base_stream_id: the pool. Copy the
            three from items[].virtualLiquidityPool of a symbol that has it (with
            shape="full" they are under its `value`), or from refs.liquidityPools
            of get_bridge_configuration(shape="full", verbose=True).
            liquidity_pool_id is the pool's stream id (e.g. 1000), NOT its table Id.

    Returns {done, failed:[{coreSymbol, httpStatus, body}], profile[, notAttempted]}:
    done counts the symbols written, profile carries lastRevision after the last.
      - 404 "Liquidity pool with id=N not found": the three ids do not name a pool
        this PAT may use. 404 "Symbol ... not found in liquidity pool": the pool
        does not carry that symbol.
      - httpStatus null + notAttempted: the Cloud stopped answering and the run
        stopped there; that symbol may or may not be staged.
    """
    pool = {
        "matchingEngineId": matching_engine_id,
        "liquidityPoolId": liquidity_pool_id,
        "baseStreamId": base_stream_id,
    }

    async def call(sym: str) -> dict[str, Any]:
        return await _post_status("/api/v1/config/bridge/profile/parameter/liquidity-pool", {
            "profileId": profile_id,
            "coreSymbol": sym,
            "bridgeParameter": {
                "valueType": "CustomType",
                "isDefault": False,
                "isReadOnly": False,
                "value": pool,
            },
        })

    return json.dumps(await _per_symbol(call, core_symbols, profile_id, "primary pool"),
                      indent=2)


@mcp.tool(title="Bridges: remove or reset the primary liquidity pool of symbols",
          annotations=_CLOUD_WRITE)
async def remove_bridge_symbol_liquidity_pool(
    profile_id: int,
    core_symbols: list[str],
    mode: str = "delete",
) -> str:
    """Remove or reset the primary liquidity pool of symbols on a bridge profile.

    Staged like any other profile write: live only by apply_bridge_profile on the
    user's yes (on "Current state" it saves and deploys). One request and one
    profile revision per symbol.

    Args:
        profile_id: Profile to edit (get_bridge_profiles).
        core_symbols: Core symbol names, e.g. ["EURUSD.rs"]. NOT checked: a
            misspelt name is accepted (200) and changes nothing on the bridge.
        mode: "delete" marks the pool as deleted (DELETE
            .../parameter/liquidity-pool): once saved and applied the symbol has no
            pool, is inactive on the bridge, and its quotes and trading stop on the
            MT server. "reset" drops what the profile staged for the symbol, so it
            keeps the pool the running bridge has (POST .../liquidity-pool/reset).

    Returns {done, failed:[{coreSymbol, httpStatus, body}], profile[, notAttempted]};
    done counts the symbols written. httpStatus null + notAttempted: the Cloud stopped
    answering and the run stopped there; that symbol may or may not be staged.
    """
    if mode not in ("delete", "reset"):
        return json.dumps({"error": "mode must be 'delete' or 'reset'"})
    path = "/api/v1/config/bridge/profile/parameter/liquidity-pool"

    async def call(sym: str) -> dict[str, Any]:
        body = {"profileId": profile_id, "coreSymbol": sym}
        if mode == "reset":
            return await _post_status(path + "/reset", body)
        return await _delete_status(path, body)

    return json.dumps(await _per_symbol(call, core_symbols, profile_id,
                                        f"{mode} of the primary pool"), indent=2)


@mcp.tool(title="Bridges: discard a profile's staged changes", annotations=_CLOUD_WRITE)
async def discard_bridge_profile_changes(
    profile_id: int,
    revision: int,
    others_too: bool = False,
) -> str:
    """Drop every staged (unsaved) edit of a bridge profile.

    Endpoint: DELETE bridge/profile/revision.

    The profile goes back to its saved revision; nothing reaches the bridge. It
    drops EVERY unsaved edit, whoever staged it - a colleague's from the portal too.

    Refused with {error}, nothing sent:
      - The profile holds staged edits that are not known to be yours: ones this
        server did not stage since it started. `yours` lists what it did stage. To
        take back only your own use reset_bridge_parameter per parameter - and
        where the parameter already held a staged value before yours, stage that
        value again.
      - `revision` is not the profile's lastSavedRevision. The Cloud would keep a
        higher one and make it the saved revision, as a save does - on "Current
        state" that breaks the portal's Apply - and refuses a lower one.

    Args:
        profile_id: the profile (get_bridge_profiles).
        revision: its lastSavedRevision, read now (get_bridge_profiles).
        others_too: True drops the edits that are not yours as well. Only after
            the user has seen every staged value
            (get_bridge_configuration(view="Overrides")) and said to drop them.

    Returns {httpStatus, ok, profile?, body?}: on success only the profile
    revision info (the full configuration echo is ~10k tokens and dropped). With
    nothing unsaved it is a harmless 200.
    """
    now = await _profile_now("bridge", profile_id)
    if not now:
        return _refusal(f"profile {profile_id} could not be read (get_bridge_profiles lists "
                        "a bridge's profiles), so what a discard would drop is not known.")
    saved = now.get("lastSavedRevision")
    if revision != saved:
        return _refusal(f"revision must be the profile's lastSavedRevision, {saved}: the Cloud "
                        "would keep a higher revision and make it the saved one, as a save "
                        "does, and refuses a lower one.", profile={
                            k: now.get(k) for k in ("profileId", "profileName", "lastRevision",
                                                    "lastSavedRevision")})
    all_mine, mine = _own_staged("bridge", now)
    if not all_mine and not others_too:
        return _others_staged_refusal(
            now, mine, "reset_bridge_parameter(bridge_id, profile_id, parameter_type, "
            "core_symbol)", "get_bridge_configuration(bridge_id, view=\"Overrides\")")
    result = await _delete_status("/api/v1/config/bridge/profile/revision",
                                  {"profileId": profile_id, "revision": revision})
    body = result.get("body")
    if result["ok"]:
        _forget_dropped("bridge", profile_id, saved)
    if result["ok"] and isinstance(body, dict) and "profile" in body:
        result = {"httpStatus": result["httpStatus"], "ok": True, "profile": body["profile"]}
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: save a custom profile's revision (deploys nothing)",
          annotations=_CLOUD_WRITE)
async def save_bridge_profile(
    bridge_id: int,
    profile_id: int,
    revision: int,
    verbose: bool = False,
) -> str:
    """Save a custom bridge profile's revision; it deploys nothing.

    Endpoint: POST bridge/profile/revision.

    Marks `revision` as the profile's saved revision — the one apply_bridge_profile
    deploys. For a custom profile, where saved but not applied is normal.

    Refused with {error}, nothing sent: "Current state". There, as in the portal, a
    change is saved and applied in one step after the user's yes -
    apply_bridge_profile saves the staged edits and deploys them; on a no,
    discard_bridge_profile_changes. A "Current state" saved and not applied breaks
    the portal's Apply: get_faq("current_state_saved"). Also refused: a profile of
    another bridge.

    Gotcha: the Cloud does not check that `revision` is the newest one. An older
    revision of the same profile is accepted and becomes the saved one, so the next
    apply would deploy that older configuration and leave the newer edits out. Pass
    the lastRevision returned by the last profile write (or by get_bridge_profiles),
    never a remembered number. The result carries `warning` when the saved revision
    is not the newest.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).
        profile_id: a custom profile of that bridge (get_bridge_profiles).
        revision: the profile's current lastRevision.
        verbose: False (default) returns only {saved, profile} — the revision info
            needed next. True returns the whole configuration echo (~33k chars);
            read the result with get_bridge_configuration instead.

    Returns {saved: true, profile: {profileId, lastRevision, lastSavedRevision, ...},
    next[, warning]}. A revision that is not this profile's -> 404 "Profile with id=N
    not found" (the message names the profile; the cause is the revision).
    """
    own = await _bridge_profile_rows(bridge_id)
    row = next((p for p in own if str(p.get("profileId")) == str(profile_id)), None)
    if row is None:
        return _refusal(f"profile {profile_id} is not a profile of bridge {bridge_id}.",
                        profilesOfBridge=[{"profileId": p.get("profileId"),
                                           "profileName": p.get("profileName")} for p in own])
    if _bridge_is_current(row):
        return _refusal(_CURRENT_STATE_NO_SAVE.format(
            apply=f"apply_bridge_profile({bridge_id}, {profile_id}, "
                  f"revision={row.get('lastRevision')})",
            discard=f"discard_bridge_profile_changes({profile_id}, "
                    f"{row.get('lastSavedRevision')})"))
    body = {"profileId": profile_id, "revision": revision}
    result = await _post("/api/v1/config/bridge/profile/revision", body)
    if verbose:
        return json.dumps(_compact_config(result, False), indent=2)
    profile = result.get("profile") if isinstance(result, dict) else None
    out: dict[str, Any] = {"saved": True, "profile": profile}
    if isinstance(profile, dict):
        last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
        if isinstance(last, int) and isinstance(saved, int) and saved < last:
            out["warning"] = (f"saved revision {saved} is older than lastRevision {last}: the "
                              "newer staged edits are NOT saved and apply_bridge_profile would "
                              "not deploy them. Save lastRevision to include them.")
    out["next"] = _ASK_BEFORE_APPLY.format(tool="apply_bridge_profile")
    return json.dumps(out, separators=(",", ":"))


@mcp.tool(title="Bridges: deploy a profile's saved revision", annotations=_CLOUD_WRITE)
async def apply_bridge_profile(
    bridge_id: int,
    profile_id: int,
    revision: int,
    run_name: str = "MCP apply",
) -> str:
    """Deploy a bridge profile to the running bridge/gateway.

    CHANGES THE LIVE CONFIGURATION AT ONCE (POST bridge/profile/schedule). ASK FIRST:
    show the user every value that goes live, old and new, and call only after their
    explicit yes; the request for the change is not that yes. On a no, on "Current
    state": discard_bridge_profile_changes. The steps in order:
    get_recipe("bridge_profile_change").

    Gotchas:
      - "Current state": saves `revision`, then deploys it - one step, as the
        portal's Save & Apply. `saved` in the answer. Every staged edit of that
        revision goes live, a colleague's too.
      - A custom profile: deploys lastSavedRevision; edits staged but not saved
        (save_bridge_profile) are left out.
      - Refused, nothing sent: the profile is no longer at `revision` - it changed
        after the user saw it. Read it, show it and ask again.
      - Refused, nothing sent: a profile of another bridge.
      - Not idempotent: every call starts another run. If a call timed out, look at
        get_bridge_profile_past_runs before repeating it.
      - status "Completed" (get_operation_status) means the run ended, not that every
        parameter landed: single ones can fail. Confirm with
        get_bridge_configuration and stage again what did not land.
      - After a run on "Current state" the Cloud rebuilds that profile from the
        running bridge: unsaved edits are gone and its revision ids are new.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).
        profile_id: a profile of that bridge (get_bridge_profiles).
        revision: the revision whose values the user approved: on "Current state"
            the lastRevision of your last staged write, on a custom profile its
            lastSavedRevision.
        run_name: label of the run in the deployment history.

    Returns {operationId, status, created[, saved]}; follow with get_operation_status.
    A refusal: {error[, profile, profilesOfBridge]}; a refused save adds httpStatus
    and body, and nothing is deployed.
    """
    own = await _bridge_profile_rows(bridge_id)
    row = next((p for p in own if str(p.get("profileId")) == str(profile_id)), None)
    if row is None:
        return json.dumps({
            "error": f"profile {profile_id} is not a profile of bridge {bridge_id} - nothing was "
                     "sent. The Cloud deploys a profile to the bridge it belongs to, whatever "
                     "bridge is named, so a mismatch would deploy to another bridge.",
            "profilesOfBridge": [{"profileId": p.get("profileId"),
                                  "profileName": p.get("profileName")} for p in own],
        }, indent=2)
    current = _bridge_is_current(row)
    refusal = _apply_revision_refusal(
        row, revision, current,
        f"get_bridge_configuration({bridge_id}, view=\"Overrides\")" if current else
        f"get_bridge_configuration({bridge_id}, profile_id={profile_id}, revision="
        f"{row.get('lastSavedRevision')})",
        f"save_bridge_profile({bridge_id}, {profile_id}, {row.get('lastRevision')})")
    if refusal:
        return _refusal(refusal, profile={k: row.get(k) for k in (
            "profileId", "profileName", "lastRevision", "lastSavedRevision")})
    saved = None
    if current:
        saved = await _save_current_state("/api/v1/config/bridge/profile/revision", row,
                                          revision)
        if saved and not saved.get("ok"):
            return json.dumps({"error": "the Cloud refused to save the staged edits of "
                                        "'Current state' - nothing was deployed", **saved},
                              indent=2)
    # The command takes no bridge id: the target is the profile's own bridge.
    body = {"profileId": profile_id, "runName": run_name}
    result = await _post("/api/v1/config/bridge/profile/schedule", body)
    if saved and isinstance(result, dict):
        result = {**result, "saved": {"revision": saved["revision"]}}
    return json.dumps(result, indent=2)


# Every operation status the past-runs query accepts; the API requires the list.
_RUN_STATUSES = ["Unknown", "Pending", "InProgress", "Completed", "Failed",
                 "Scheduled", "Canceled", "Disabled"]


@mcp.tool(title="Bridges: deployment history of profiles", annotations=_READ_ONLY)
async def get_bridge_profile_past_runs(
    bridge_id: int | None = None,
    profile_id: int | None = None,
    statuses: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    skip: int = 0,
    take: int = 20,
) -> str:
    """Deployment history: past apply runs of bridge profiles, newest first.

    Args:
        bridge_id: filter to one bridge/gateway (get_bridges `id` — NOT its
            senderId). Omit for every bridge.
        profile_id: filter to one profile (get_bridge_profiles / the
            profile.profileId of get_bridge_configuration). Omit for all.
        statuses: default all of Unknown, Pending, InProgress, Completed, Failed,
            Scheduled, Canceled, Disabled — the API rejects a query without it.
        date_from, date_to: optional ISO UTC bounds on the run's start, e.g.
            "2026-09-29T00:00:00.000Z".
        skip, take: page (take 1-1000).

    Returns {items[], metaData, refs} — one entry per run: operationId, status,
    runName, createdBy, profileId, componentId (the bridge id), started, completed.
      - metaData.total stops at 1000. metaData.hasMore is computed here: the Cloud
        says false while pages are left.
      - A bridge or profile id that does not exist, or is another client's, gives an
        empty list, not an error.
      - A PAT without an admin role sees only the runs its own user started.
      - status tells that the run ended, not that every parameter was applied.
    """
    body: dict[str, Any] = {
        "skip": skip,
        "take": max(1, min(take, 1000)),
        "statuses": statuses or _RUN_STATUSES,
        "sorting": "Desc",
    }
    if bridge_id is not None:
        body["components"] = [bridge_id]
    if profile_id is not None:
        body["profiles"] = [profile_id]
    if date_from:
        body["from"] = {"type": "Absolute", "value": date_from}
    if date_to:
        body["to"] = {"type": "Absolute", "value": date_to}
    result = await _post("/api/v1/config/bridge/profile/past-runs", body)
    return json.dumps(_true_has_more(result, skip), indent=2)


_GUID = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_RESULT_STATUSES = ("Success", "Failed", "Skip")
# A Skip with one of these messages changed nothing because nothing had to change. Any
# other Skip is a value the bridge did not take: a malformed rule, a type the bridge's MT
# version does not have, a value the bridge refuses.
_NOTHING_TO_DO = ("is already set to", "is already absent in the configuration",
                  "Primary liquidity pool is not found", "skipping parameter processing")


def _result_kind(row: dict[str, Any]) -> str:
    if row.get("status") == "Success":
        return "applied"
    if row.get("status") == "Skip" and any(text in str(row.get("message") or "")
                                            for text in _NOTHING_TO_DO):
        return "unchanged"
    return "notApplied"


async def _profile_result(operation_id: str, skip: int = 0, take: int = 200,
                          **filters: Any) -> Any:
    """The rows bridge/profile/schedule/result holds for one operation - an apply or an
    import - oldest first, with metaData.hasMore computed. Empty filters are left out."""
    body: dict[str, Any] = {"operations": [operation_id], "skip": skip,
                            "take": max(1, min(take, 1000)), "sorting": "Asc"}
    body.update({key: value for key, value in filters.items() if value})
    return _true_has_more(await _post("/api/v1/config/bridge/profile/schedule/result", body),
                          skip)


@mcp.tool(title="Bridges: what a profile deployment changed", annotations=_READ_ONLY)
async def get_bridge_profile_apply_result(
    operation_id: str,
    statuses: list[str] | None = None,
    core_symbols: list[str] | None = None,
    parameter_types: list[str] | None = None,
    skip: int = 0,
    take: int = 200,
) -> str:
    """Read what a profile apply did to each parameter.

    Endpoint: POST bridge/profile/schedule/result.

    `Completed` from get_operation_status says only that the run ended: single
    parameters can fail inside it. Read this after every apply_bridge_profile, once the
    operation is Completed or Failed - rows are written while the run goes, so a run
    still in progress shows part of them.

    Args:
        operation_id: the operationId apply_bridge_profile returned, or one of
            get_bridge_profile_past_runs.
        statuses: narrow to "Success", "Failed", "Skip"; default all.
        core_symbols: narrow to symbols whose name contains one of these, letter case
            aside; "default" matches the gateway-wide parameters.
        parameter_types: narrow to API type names, e.g. ["VirtualLiquidityPool"].
        skip, take: page over the rows, take 1-1000.

    Returns {operationId, run{runName, componentId, profileId, triggered, executed},
    counts{applied, unchanged, notApplied}, notApplied[], items[], metaData}; a row is
    {coreSymbol, parameterType, status, previousValue, newValue, message}.
      - applied: status Success - the running bridge took the value.
      - unchanged: a Skip because nothing had to change ("is already set to", "is
        already absent").
      - notApplied: every Failed row and every other Skip. A malformed value, or a type
        the bridge's MT version does not have, is a Skip, not a Failed - the message
        says why. Fix it, stage, save and apply again.
      - counts cover this page. metaData.hasMore says whether rows are left; the Cloud
        reads at most 1000 rows of one operation.
      - No rows: no parameter reached yet, nothing to change, or not this client's id.
    """
    operation_id = operation_id.strip()
    if not _GUID.match(operation_id):
        return _refusal(f"{operation_id!r} is not an operation id (a GUID, as "
                        "apply_bridge_profile returns it).")
    unknown = [s for s in statuses or [] if s not in _RESULT_STATUSES]
    if unknown:
        return _refusal(f"unknown status(es) {unknown}: the statuses are "
                        f"{', '.join(_RESULT_STATUSES)}.")
    types = [_bridge_type_name(t) or t for t in parameter_types or []]
    unknown = [t for t in types if t not in _BRIDGE_PARAMETER_TYPES]
    if unknown:
        return _refusal(f"unknown parameter type(s) {unknown}.",
                        types=list(_BRIDGE_PARAMETER_TYPES))
    skip = max(0, skip)
    result = await _profile_result(operation_id, skip, take, statuses=statuses,
                                   coreSymbols=core_symbols, parameterTypes=types)
    rows = [r for r in (result.get("items") or []) if isinstance(r, dict)]
    items = [{"coreSymbol": r.get("coreSymbol") or "(default)",
              **{k: r[k] for k in ("parameterType", "status", "previousValue", "newValue",
                                   "message") if r.get(k) is not None}} for r in rows]
    kinds = [_result_kind(r) for r in rows]
    out: dict[str, Any] = {"operationId": operation_id}
    if rows:
        out["run"] = {k: rows[0].get(k) for k in ("runName", "componentId", "profileId",
                                                   "triggered", "executed")}
    out["counts"] = {kind: kinds.count(kind) for kind in ("applied", "unchanged", "notApplied")}
    out["notApplied"] = [item for item, kind in zip(items, kinds, strict=True)
                         if kind == "notApplied"]
    out["items"] = items
    out["metaData"] = result.get("metaData")
    if not rows and not skip:
        out["note"] = ("No rows: the run has not reached a parameter yet "
                       "(get_operation_status), it had nothing to change, or the id is not "
                       "an apply of this client.")
    return json.dumps(out, indent=2)


# --- The profile as an Excel file ----------------------------------------------------------
#
# bridge/profile/export answers a link to an .xlsx of one revision of a profile (404 without
# a revision). bridge/profile/import takes such a file back (multipart: profileId, revision,
# file) and stages ONE revision for the whole of it, built on the revision sent - without
# one, on the newest - and only when a row went through. Both read the running bridge. What
# the import does with a sheet:
#   - Parameters: a row per symbol and one for "Default values". A column is found by its
#     caption, and one left out is left alone; the pool is read from the second column. A
#     changed cell is written; "delete" deletes the bridge's value; an empty cell deletes
#     it on "Current state" and stops the profile changing it on a named profile.
#   - every other sheet first drops every change the profile makes to its parameter type,
#     for every symbol, then writes what it lists, symbol by symbol, the columns read by
#     position. A symbol the sheet leaves out, or whose rows fail, loses its change without
#     a line in the log. On "Current state" a symbol without rules deletes its rules.
#   - "Managed by Support (read-only)" is not read, nor is a sheet the profile does not
#     have.
# The answer is {operationId}; the log under it (schedule/result) has a row per change,
# Success or Failed with the reason - Success even when the revision could not be saved.
# Hence import_bridge_profile compares the file with an export of the same revision,
# uploads the Parameters rows and columns that change and every other changed sheet whole
# (the export's rows, the changed symbols' rows replaced), names the revision, and reports
# by the log and a second export.

_PROFILE_EXPORT = "/api/v1/config/bridge/profile/export"
_PROFILE_IMPORT = "/api/v1/config/bridge/profile/import"
_PROFILE_IMPORT_TIMEOUT = 120.0
_CURRENT_STATE = "Current state"
_DEFAULTS_ROW = "Default values"
_DELETE_MARKER = "delete"
_PARAMETERS_SHEET = "Parameters"
_READ_ONLY_SHEET = "Managed by Support (read-only)"
_OFFLINE_HINT = ("the bridge is Offline (get_bridge_statuses): the Cloud reads the running "
                 "bridge for an export")
_LISTED = 100   # entries of one list in an answer; the rest are counted

# The other sheets the import reads: the parameter type each sets, and where a
# "Default values" row may stand - "yes"; "no" (the Cloud refuses it, or takes it for a
# symbol); "only" (a gateway-wide setting: the Cloud refuses a symbol row).
_PROFILE_SHEETS: dict[str, tuple[str, str]] = {
    "Taker symbols": ("MtSymbolNames", "no"),
    "Price bands": ("PriceBands", "yes"),
    "Execution price bands": ("ExecutionPriceBands", "yes"),
    "Random markups": ("RandomMarkup", "yes"),
    "Best executions": ("BestExecution", "yes"),
    "Execution delays": ("ExecutionDelay", "yes"),
    "Apply min spread to trades": ("ApplyMinSpreadToTrades", "no"),
    "Apply max spread to trades": ("ApplyMaxSpreadToTrades", "no"),
    "Spread betting": ("SpreadBetting", "yes"),
    "LP to groups mapping": ("VirtualLiquidityPoolsToGroupsMapping", "only"),
    "LP to accounts mapping": ("VirtualLiquidityPoolsToAccountsMapping", "only"),
    # MT5 only (an MT4 export has no such sheet): a group pattern and its dealer logins
    # per row; a row without a pattern applies to every client group.
    "Dealers overriding prices": ("DealersOverridingPrices", "only"),
}

# The parameter type behind a column of the Parameters sheet, by caption, letter case aside
# (the log names the type). The A-book increment is Mt4- or Mt5ABookVolumeIncrement.
_PARAMETER_COLUMNS: dict[str, str] = {
    "primary liquidity pool": "VirtualLiquidityPool", "bid markup": "BidMarkup",
    "ask markup": "AskMarkup", "minimum spread": "MinimumSpread",
    "maximum spread": "MaximumSpread", "target spread, %": "TargetSpreadPct",
    "force target spread": "ForceTargetSpread",
    "negative spread rejection": "EnableNegativeSpreadProtection",
    "enable negative spread markup": "EnableNegativeSpreadMarkup",
    "minimum volume": "MinimumVolume", "maximum volume": "MaximumVolume",
    "included groups": "IncludedGroups", "excluded groups": "ExcludedGroups",
    "a-book min quantity threshold": "MinQuantityThreshold",
    "b-book min quantity threshold": "BBookMinQuantityThreshold",
    "a-book volume increment": "ABookVolumeIncrement",
    "total volume increment": "TotalVolumeIncrement",
    "market data snapshot interval": "MarketDataSnapshotInterval",
    "use opening hedging multiplier": "UseOpeningHedgingMultiplier",
    "throttle bypass": "ThrottleBypass",
}

_NUMBER_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


def _sheet_cell(value: Any) -> str:
    """A cell as the comparison sees it: the same text for 0.5 and "0.5", for TRUE and
    "True", for None and "". Any other text is kept as it stands."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    text = repr(value) if isinstance(value, float) else str(value)
    if text.strip().lower() in ("true", "false"):
        return text.strip().capitalize()
    if not _NUMBER_TEXT.fullmatch(text.strip()):
        return text
    number = decimal.Decimal(text.strip())
    return format(number.normalize(), "f") if number else "0"


def _sheet_symbol(value: Any) -> str:
    """The core symbol of a row as the Cloud reads it: the text of the cell, untrimmed."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def _has_value(cells: list[Any]) -> bool:
    return any(cell not in (None, "") for cell in cells)


def _read_profile_book(path: str) -> tuple[dict[str, list[list[Any]]], str]:
    """Every sheet of an .xlsx as {name: rows}, or ({}, what is wrong with the file)."""
    import pathlib
    import warnings

    import openpyxl

    if not pathlib.Path(path).is_file():
        return {}, f"no such file: {path}"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # an export carries data-validation extensions
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                return {sheet.title: [list(row) for row in sheet.iter_rows(values_only=True)]
                        for sheet in workbook.worksheets}, ""
            finally:
                workbook.close()
    except Exception as exc:  # noqa: BLE001 - whatever is wrong, the file is not a sheet
        return {}, f"the file cannot be read as an .xlsx ({type(exc).__name__})"


def _sheet_rows(rows: list[list[Any]]) -> tuple[list[str], list[dict[str, Any]], str]:
    """(the header, the rows under it that hold a value as [{row, cells}], what is wrong).
    The Cloud reads most sheets by column position: a value right of the header is wrong."""
    header = ["" if cell is None else str(cell).strip() for cell in (rows[0] if rows else [])]
    while header and not header[-1]:
        header.pop()
    width = len(header)
    out: list[dict[str, Any]] = []
    for number, cells in enumerate(rows[1:], start=2):
        cells = list(cells) + [None] * max(0, width - len(cells))
        if _has_value(cells[width:]):
            return header, [], f"row {number} has a value right of the last column"
        if _has_value(cells[:width]):
            out.append({"row": number, "cells": cells[:width]})
    return header, out, ""


def _symbol_problem(symbol: str, defaults: str) -> str:
    """What is wrong with the core-symbol cell of a row, or ""."""
    if not symbol.strip():
        return "the core symbol is empty"
    if symbol.strip().lower() == _DEFAULTS_ROW.lower() and symbol != _DEFAULTS_ROW:
        return (f"write {_DEFAULTS_ROW!r} as the export does: the Cloud takes another "
                "spelling for a symbol")
    if symbol == _DEFAULTS_ROW and defaults == "no":
        return "this sheet has no Default values row: the Cloud refuses one or takes it for a symbol"
    if symbol != _DEFAULTS_ROW and defaults == "only":
        return "this sheet is gateway-wide: only Default values rows (the Cloud refuses a symbol)"
    if symbol != symbol.strip():
        return "the core symbol has spaces around it"
    return ""


def _cell_kind(new: str, current: bool) -> str:
    """change, delete (the bridge's value goes at apply) or reset (a named profile stops
    changing the parameter) - for a cell or a symbol whose content became `new`."""
    if new.lower() == _DELETE_MARKER:
        return "delete"
    if not new:
        return "delete" if current else "reset"
    return "change"


def _symbol_groups(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in rows:
        groups.setdefault(_sheet_symbol(item["cells"][0]), []).append(item)
    return groups


def _rule_cell(value: Any) -> str:
    """A cell of a rule sheet as compared. A list cell (groups, logins, countries) as the
    Cloud reads it - split at commas, trimmed, empty entries dropped - and written back
    with ", " as the export writes it, so "1001,1002" and "1001, 1002" are one value."""
    text = _sheet_cell(value)
    if "," not in text:
        return text
    return ", ".join(part.strip() for part in text.split(",") if part.strip())


def _rule_rows(items: list[dict[str, Any]]) -> list[list[str]]:
    """The rules of one symbol on a sheet: its rows that hold a value, as compared."""
    return [[_rule_cell(cell) for cell in item["cells"][1:]] for item in items
            if _has_value(item["cells"][1:])]


def _plan_parameters(header: list[str], mine: list[dict[str, Any]],
                     export: list[dict[str, Any]], current: bool,
                     refusals: list[dict[str, Any]], unknown: list[dict[str, Any]],
                     ) -> list[dict[str, Any]]:
    """The rows of the Parameters sheet that change something, cell by cell."""
    base = {_sheet_symbol(item["cells"][0]): item["cells"] for item in export}
    seen: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    for item in mine:
        cells, symbol = item["cells"], _sheet_symbol(item["cells"][0])
        where = {"sheet": _PARAMETERS_SHEET, "row": item["row"], "symbol": symbol}
        problem = _symbol_problem(symbol, "yes")
        if not problem and symbol in seen:
            problem = f"the symbol is in row {seen[symbol]} as well"
        if problem:
            refusals.append({**where, "problem": problem})
            continue
        seen[symbol] = item["row"]
        before = base.get(symbol)
        if before is None:
            unknown.append(where)
            before = [symbol] + [None] * (len(header) - 1)
        changed: dict[str, list[str]] = {}
        kinds: dict[str, str] = {}
        for index in range(1, len(header)):
            old, new = _sheet_cell(before[index]), _sheet_cell(cells[index])
            if old == new:
                continue
            kind = _cell_kind(new, current)
            if index == 1 and symbol == _DEFAULTS_ROW:
                refusals.append({**where, "problem": "the Default values row has no "
                                 "primary liquidity pool"})
            elif index == 1 and not new and current:
                refusals.append({**where, "problem": "an empty primary liquidity pool does "
                                 "not take the symbol out of its pool on 'Current state' (the "
                                 "Cloud only drops a staged pool change): write 'delete'"})
            changed[header[index]] = [old, new]
            kinds[header[index]] = kind
        if changed:
            entries.append({"symbol": symbol, "row": item["row"], "cells": cells,
                            "changed": changed, "kinds": kinds})
    return entries


_BRIDGE_NO_RESET = ("the import cannot take a rule out of a named profile: "
                    "reset_bridge_parameter does, and 'delete' deletes the bridge's rules at "
                    "apply")


def _plan_sheet(name: str, defaults: str, mine: list[dict[str, Any]],
                export: list[dict[str, Any]], current: bool, refusals: list[dict[str, Any]],
                unknown: list[dict[str, Any]], no_reset: str = _BRIDGE_NO_RESET,
                ) -> list[dict[str, Any]]:
    """The symbols of a sheet other than Parameters whose rules change. no_reset: what to
    say of rules emptied on a named profile (the session-set import has its own tools)."""
    base = _symbol_groups(export)
    entries: list[dict[str, Any]] = []
    for symbol, items in _symbol_groups(mine).items():
        where = {"sheet": name, "row": items[0]["row"], "symbol": symbol}
        problem = _symbol_problem(symbol, defaults)
        if problem:
            refusals.append({**where, "problem": problem})
            continue
        if symbol not in base and symbol != _DEFAULTS_ROW:
            unknown.append(where)
        old, new = _rule_rows(base.get(symbol, [])), _rule_rows(items)
        if old == new:
            continue
        marked = any(cell.lower() == _DELETE_MARKER for row in new for cell in row)
        kind = "delete" if marked else _cell_kind("x" if new else "", current)
        if kind == "reset":
            # The Cloud drops the change of a symbol a sheet leaves out, but logs nothing for
            # it - alone in a file, that stages no revision at all.
            refusals.append({**where, "problem": no_reset})
            continue
        entries.append({"symbol": symbol, "row": items[0]["row"], "kind": kind,
                        "rows": [item["cells"] for item in items if _has_value(item["cells"][1:])],
                        "from": old, "to": new})
    return entries


def _profile_plan(mine: dict[str, list[list[Any]]], export: dict[str, list[list[Any]]],
                  current: bool) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]],
                                          list[dict[str, Any]], list[str]]:
    """Compare a person's book with an export of the same revision: (the plan by sheet, the
    refusals, the symbols the export does not list, notes). Sheets and rows the person left
    out change nothing."""
    plan: dict[str, list[dict[str, Any]]] = {}
    refusals: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    notes: list[str] = []
    for name, rows in mine.items():
        known = name == _PARAMETERS_SHEET or name in _PROFILE_SHEETS
        if not known and name != _READ_ONLY_SHEET and name not in export:
            notes.append(f"sheet {name!r} is not one the import reads - left out")
            continue
        header, data, problem = _sheet_rows(rows)
        if name not in export:
            if data:
                refusals.append({"sheet": name, "problem": "this profile has no such sheet "
                                 "(an MT5 gateway has no Taker symbols, an MT4 bridge has no "
                                 "Dealers overriding prices; Random markups and Best "
                                 "executions are switched off for some clients): the Cloud "
                                 "would not import it"})
            continue
        export_header, export_data, _ = _sheet_rows(export[name])
        if problem:
            refusals.append({"sheet": name, "problem": problem})
            continue
        if [h.lower() for h in header] != [h.lower() for h in export_header]:
            refusals.append({"sheet": name, "problem": "the columns are not the export's "
                             f"{export_header}: the Cloud reads them by position"})
            continue
        if not known:
            if [[_sheet_cell(c) for c in i["cells"]] for i in data] != \
                    [[_sheet_cell(c) for c in i["cells"]] for i in export_data]:
                refusals.append({"sheet": name, "problem": "the Cloud does not import this "
                                 "sheet: undo the edit or take the sheet out of the file"})
            continue
        if name == _PARAMETERS_SHEET:
            entries = _plan_parameters(header, data, export_data, current, refusals, unknown)
        else:
            entries = _plan_sheet(name, _PROFILE_SHEETS[name][1], data, export_data, current,
                                  refusals, unknown)
        if entries:
            plan[name] = entries
    return plan, refusals, unknown, notes


def _plan_items(plan: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The plan as one change per Parameters cell and per symbol of another sheet."""
    items: list[dict[str, Any]] = []
    for name, entries in plan.items():
        for entry in entries:
            if name == _PARAMETERS_SHEET:
                items += [{"sheet": name, "symbol": entry["symbol"], "column": column,
                           "kind": entry["kinds"][column], "from": old, "to": new}
                          for column, (old, new) in entry["changed"].items()]
            else:
                items.append({"sheet": name, "symbol": entry["symbol"], "kind": entry["kind"],
                              "from": entry["from"], "to": entry["to"]})
    return items


def _upload_cell(value: Any) -> Any:
    """A cell as the upload carries it: a flag as the export writes one."""
    return str(value) if isinstance(value, bool) else value


def _write_profile_upload(plan: dict[str, list[dict[str, Any]]],
                          export: dict[str, list[list[Any]]], path: str) -> dict[str, int]:
    """Write the sheets the plan changes, in the export's order; returns {sheet: rows}.

    Parameters: the changed rows, with the core symbol, the pool (read by position) and the
    changed columns. Another sheet: whole - the export's rows with the changed symbols'
    rows in their place - since the Cloud replaces every rule of its type with the sheet's.
    On "Current state" a symbol row without values deletes the symbol's rules.
    """
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    sent: dict[str, int] = {}
    for name in export:
        if name not in plan:
            continue
        header, data, _ = _sheet_rows(export[name])
        sheet = workbook.create_sheet(name)
        rows: list[list[Any]] = []
        if name == _PARAMETERS_SHEET:
            changed = {column for entry in plan[name] for column in entry["changed"]}
            keep = [0, 1] + [i for i in range(2, len(header)) if header[i] in changed]
            sheet.append([header[i] for i in keep])
            rows = [[entry["cells"][i] for i in keep] for entry in plan[name]]
        else:
            sheet.append(header)
            changed_symbols = {entry["symbol"]: entry for entry in plan[name]}

            def replaced(entry: dict[str, Any]) -> list[list[Any]]:
                return entry["rows"] or [[entry["symbol"]] + [None] * (len(header) - 1)]

            for symbol, items in _symbol_groups(data).items():
                entry = changed_symbols.pop(symbol, None)
                rows += replaced(entry) if entry else [item["cells"] for item in items]
            for entry in changed_symbols.values():   # symbols the export does not list
                rows += replaced(entry)
        for row in rows:
            sheet.append([_upload_cell(cell) for cell in row])
        sent[name] = len(rows)
    _save_book(workbook, path)
    return sent


def _profile_differences(before: dict[str, list[list[Any]]],
                         after: dict[str, list[list[Any]]],
                         sheets: Any = None) -> dict[tuple[str, str, str], list[Any]]:
    """Every difference between two exports, as {(sheet, symbol, column): [before, after]};
    the column is "" outside Parameters, where a symbol's rules are compared whole. sheets:
    the rule sheets of the book (default: a bridge profile's)."""
    sheets = _PROFILE_SHEETS if sheets is None else sheets
    out: dict[tuple[str, str, str], list[Any]] = {}
    for name in [n for n in before if n == _PARAMETERS_SHEET or n in sheets]:
        header, old_rows, _ = _sheet_rows(before[name])
        _, new_rows, _ = _sheet_rows(after.get(name, []))
        if name == _PARAMETERS_SHEET:
            old = {_sheet_symbol(i["cells"][0]): i["cells"] for i in old_rows}
            new = {_sheet_symbol(i["cells"][0]): i["cells"] for i in new_rows}
            for symbol in [*old, *[s for s in new if s not in old]]:
                for index in range(1, len(header)):
                    was = _sheet_cell(old[symbol][index]) if symbol in old else ""
                    now = _sheet_cell(new[symbol][index]) if symbol in new else ""
                    if was != now:
                        out[(name, symbol, header[index])] = [was, now]
        else:
            old_groups, new_groups = _symbol_groups(old_rows), _symbol_groups(new_rows)
            for symbol in [*old_groups, *[s for s in new_groups if s not in old_groups]]:
                was = _rule_rows(old_groups.get(symbol, []))
                now = _rule_rows(new_groups.get(symbol, []))
                if was != now:
                    out[(name, symbol, "")] = [was, now]
    return out


def _log_matches(row: dict[str, Any], item: dict[str, Any]) -> bool:
    """Whether a row of the import's log is about a planned change: its symbol (None or
    "Default values" for the defaults) and its parameter type."""
    symbol = row.get("coreSymbol")
    if item["symbol"] == _DEFAULTS_ROW:
        same = symbol in (None, "", _DEFAULTS_ROW)
    else:
        same = str(symbol or "").lower() == item["symbol"].lower()
    if not same:
        return False
    wanted = (_PARAMETER_COLUMNS.get(str(item.get("column", "")).lower())
              if item["sheet"] == _PARAMETERS_SHEET else _PROFILE_SHEETS[item["sheet"]][0])
    kind = str(row.get("parameterType") or "")
    return wanted is None or kind == wanted or (wanted == "ABookVolumeIncrement"
                                                and kind.endswith(wanted))


def _listed(entries: list[Any]) -> dict[str, Any]:
    return {"count": len(entries), "items": entries[:_LISTED]}


# Why the Cloud logged nothing for a planned change: it compares the file with what is in
# force and writes only what differs; an emptied cell deletes only a value set somewhere.
_NOT_LOGGED = {
    "change": "the Cloud logged nothing for it: it found the value already in force",
    "delete": ("nothing to delete: no value is set for it - the cell showed the parameter's "
               "built-in default"),
    "reset": "the Cloud logged nothing for it: the profile did not change this parameter",
}


def _profile_verdict(items: list[dict[str, Any]], differences: dict[tuple[str, str, str], list[Any]],
                     log: list[dict[str, Any]]) -> dict[str, Any]:
    """Sort the planned changes by what the second export and the log show: staged,
    failed (the Cloud's reason), notLanded; and list what changed outside the plan."""
    staged, failed, not_landed, used = [], [], [], set()
    planned = set()
    for item in items:
        key = (item["sheet"], item["symbol"], item.get("column", ""))
        planned.add(key)
        actual = differences.get(key)
        now = actual[1] if actual else item["from"]
        rows = [i for i, row in enumerate(log) if _log_matches(row, item)]
        used.update(rows)
        reasons = sorted({str(log[i].get("message") or "") for i in rows
                          if log[i].get("status") == "Failed"} - {""})
        logged = any(log[i].get("status") == "Success" for i in rows)
        # A deletion or a reset can show the value the bridge falls back to: the log says it.
        landed = now == item["to"] if item["kind"] == "change" else (logged or bool(actual))
        if landed:
            staged.append(item if item["kind"] == "change" else {**item, "now": now})
        elif reasons:
            failed.append({**item, "message": " | ".join(reasons), "now": now,
                           **({"previousLost": True} if actual else {})})
        else:
            not_landed.append({**item, "now": now, **({} if rows else {"why": _NOT_LOGGED[
                item["kind"]]})})
    other = [{"sheet": sheet, "symbol": symbol, **({"column": column} if column else {}),
              "from": was, "now": now} for (sheet, symbol, column), (was, now)
             in differences.items() if (sheet, symbol, column) not in planned]
    outside = [{k: row.get(k) for k in ("coreSymbol", "parameterType", "status", "message",
                                         "previousValue", "newValue")}
               for i, row in enumerate(log) if i not in used]
    return {"staged": staged, "failed": failed, "notLanded": not_landed, "otherChanges": other,
            "loggedOutsidePlan": outside}


async def _export_book(profile_id: int, revision: int) -> dict[str, list[list[Any]]]:
    """An export of one revision, read. Raises when it cannot be had."""
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "profile.xlsx")
        saved = await _save_signed_url(await _post_500_hint(
            _PROFILE_EXPORT, {"profileId": profile_id, "revision": revision}, _OFFLINE_HINT), path)
        if not (isinstance(saved, dict) and saved.get("savedTo")):
            why = saved.get("saveError") if isinstance(saved, dict) else None
            raise RuntimeError("the export of the profile could not be downloaded"
                               + (f" ({why})" if why else ""))
        book, problem = _read_profile_book(path)
    if problem:
        raise RuntimeError(f"the export of the profile cannot be read: {problem}")
    return book


async def _bridge_symbols(bridge_id: int) -> set[str] | None:
    """The symbols of the bridge's pools, from an export of its "Current state"; None when
    the bridge has no such profile yet."""
    profiles = await _post("/api/v1/config/bridge/profile/all", {"bridgeId": bridge_id})
    state = next((p for p in profiles.get("items") or [] if isinstance(p, dict)
                  and str(p.get("bridgeId")) == str(bridge_id)
                  and p.get("profileName") == _CURRENT_STATE), None)
    if state is None:
        return None
    _, rows, _ = _sheet_rows((await _export_book(state["profileId"], state["lastRevision"]))
                             .get(_PARAMETERS_SHEET, []))
    return {_sheet_symbol(item["cells"][0]) for item in rows} - {_DEFAULTS_ROW}


def _import_error(answer: dict[str, Any]) -> str:
    body = answer.get("body")
    if isinstance(body, dict):
        parts = [str(body[k]) for k in ("title", "detail") if body.get(k)]
        if body.get("errors"):
            parts.append(json.dumps(body["errors"], separators=(",", ":")))
        return " | ".join(parts) or json.dumps(body)[:500]
    return str(answer.get("error") or body or "no answer")[:500]


async def _run_profile_import(bridge_id: int, profile_id: int, revision: int,
                              plan: dict[str, list[dict[str, Any]]],
                              before: dict[str, list[list[Any]]],
                              current: bool = False) -> dict[str, Any]:
    """Upload the planned sheets and report by the import's log and a second export.

    The answer of the import is only an operation id - or an error, even when its log
    already reads Success - so what was staged is read back: the log under the operation,
    the profile's revisions, and an export of the new revision compared with the one the
    plan was made from.
    """
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "profile.xlsx")
        sent = _write_profile_upload(plan, before, path)
        try:
            answer = await _post_file(_PROFILE_IMPORT, path,
                                      {"profileId": profile_id, "revision": revision},
                                      timeout=_PROFILE_IMPORT_TIMEOUT)
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the import "
                               "may still have been applied"}
    body = answer.get("body") if isinstance(answer.get("body"), dict) else {}
    operation = body.get("operationId") if answer.get("ok") else None
    out: dict[str, Any] = {"ok": False, "operationId": operation,
                           "revision": {"before": revision},
                           "import": {"httpStatus": answer.get("httpStatus"), "sheetsSent": sent}}
    if not answer.get("ok"):
        out["import"]["error"] = _import_error(answer)
        if answer.get("hint"):
            out["import"]["hint"] = answer["hint"]
    try:
        log = [row for row in ((await _profile_result(operation, take=1000)).get("items") or [])
               if isinstance(row, dict)] if operation else []
        profiles = await _post("/api/v1/config/bridge/profile/all", {"bridgeId": bridge_id})
        own = next((p for p in profiles.get("items") or [] if isinstance(p, dict)
                    and str(p.get("profileId")) == str(profile_id)), {})
        last, saved = own.get("lastRevision"), own.get("lastSavedRevision")
        after = last if isinstance(last, int) and last != revision else None
        out["revision"].update(after=after, lastSavedRevision=saved)
        differences = _profile_differences(before, await _export_book(profile_id, after)) \
            if after else {}
    except (httpx.HTTPError, RuntimeError) as exc:
        out["readBack"] = (f"the file was sent, but what the profile holds could not be read "
                           f"back ({exc}): read get_bridge_profiles and export_bridge_profile "
                           "before repeating anything")
        return out
    verdict = _profile_verdict(_plan_items(plan), differences, log)
    out["ok"] = bool(answer.get("ok")) and after is not None and not any(
        verdict[key] for key in ("failed", "notLanded", "otherChanges"))
    for key in ("staged", "failed", "notLanded", "otherChanges", "loggedOutsidePlan"):
        out[key] = _listed(verdict[key]) if verdict[key] else []
    if after is None:
        out["note"] = ("no new revision: nothing was staged (every row was refused, or the "
                       "Cloud found nothing to change, or it could not save the revision)")
    else:
        _note_write("bridge", profile_id, revision, after, "the file import")
        if not _own_staged("bridge", own)[0]:
            out["othersStaged"] = _OTHERS_STAGED
        out["next"] = (_next_on_current(f"apply_bridge_profile({bridge_id}, {profile_id}, "
                                        f"revision={after})",
                                        f"discard_bridge_profile_changes({profile_id}, {saved})")
                       if current else
                       f"save_bridge_profile({bridge_id}, {profile_id}, {after}) to save it, "
                       f"then apply_bridge_profile({bridge_id}, {profile_id}, revision={after})")
        out["undo"] = (f"discard_bridge_profile_changes({profile_id}, {saved}) drops every "
                       "unsaved edit of the profile"
                       + (", the ones staged before this import too" if saved != revision
                          else ""))
    return out


@mcp.tool(title="Bridges: export a profile to an Excel file", annotations=_FILE_WRITE)
async def export_bridge_profile(
    bridge_id: int,
    profile_id: int,
    save_to: str = "",
    revision: int | None = None,
    overwrite: bool = False,
) -> str:
    """Export a bridge / gateway profile as an Excel file.

    Endpoint: POST bridge/profile/export.

    The Cloud answers a link valid for one hour; save_to downloads the file. It is the sheet
    a person edits and import_bridge_profile takes back.

    Gotchas:
      - "Current state" lists every symbol of the bridge's pools with the values in force,
        staged edits included; a named profile lists only the changes it makes.
      - The Cloud reads the running bridge: a bare 500 = the bridge is Offline
        (get_bridge_statuses).
      - Sheets: Parameters (a row per symbol and one for Default values), Taker symbols (MT4
        only), Price bands, Execution price bands, Random markups, Best executions,
        Execution delays, Apply min / max spread to trades, Spread betting, LP to groups /
        accounts mapping, Dealers overriding prices (MT5, Default values rows only: a
        group pattern and its dealer logins); "Managed by Support (read-only)" is not
        imported.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).
        profile_id: a profile of that bridge (get_bridge_profiles).
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
        revision: default the profile's lastRevision - the only one the import takes. The
            Cloud answers 404 without a revision, and for one of another profile.

    Returns {profile{profileId, profileName, lastRevision, lastSavedRevision}, revision,
    originalFileName, signedUrl[, savedTo, savedBytes, sheets{name: rows}][, warning],
    next}. `rows` counts the Default values row too: symbols = rows - 1 on Parameters.
    Needs MT4BridgeViewPricing or MT5GatewayView.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    _, profile, problem = await _own_profile(bridge_id, profile_id)
    if problem:
        return _refusal(problem)
    last = profile.get("lastRevision")
    revision = revision or last
    result = await _save_signed_url(await _post_500_hint(
        _PROFILE_EXPORT, {"profileId": profile_id, "revision": revision}, _OFFLINE_HINT),
        save_to)
    out: dict[str, Any] = {
        "profile": {k: profile.get(k) for k in ("profileId", "profileName", "lastRevision",
                                                  "lastSavedRevision")},
        "revision": revision, **(result if isinstance(result, dict) else {"answer": result})}
    if isinstance(result, dict) and result.get("savedTo"):
        book, _ = _read_profile_book(result["savedTo"])
        out["sheets"] = {name: len(_sheet_rows(rows)[1]) for name, rows in book.items()
                         if name in (_PARAMETERS_SHEET, _READ_ONLY_SHEET)
                         or name in _PROFILE_SHEETS}
    if revision != last:
        out["warning"] = (f"revision {revision} is not the profile's lastRevision {last}: "
                          "import_bridge_profile refuses a file of another revision")
    out["next"] = (f"edit the file, then import_bridge_profile({bridge_id}, {profile_id}, "
                   f"revision={revision}, file_path=...)")
    return json.dumps(out, indent=2)


@mcp.tool(title="Bridges: import an edited profile sheet", annotations=_CLOUD_WRITE)
async def import_bridge_profile(
    bridge_id: int,
    profile_id: int,
    revision: int,
    file_path: str,
    allow_deletes: bool = False,
    dry_run: bool = False,
) -> str:
    """Import a bridge / gateway profile sheet a person edited.

    STAGES one revision: nothing reaches the bridge before save and apply.
    Endpoint: POST bridge/profile/import.

    The file is an export_bridge_profile file, edited. The tool exports the same revision
    again, compares and uploads only what changes: the Parameters rows and columns that
    change, and any other changed sheet whole (the Cloud replaces every rule of a sheet's
    type with the sheet's). Rows left out of the file change nothing.

    Cells: a new value is written; "delete" deletes the bridge's value; an emptied cell
    deletes a value set on the bridge ("Current state"; a built-in default stays) and drops
    the change on a named profile. On another sheet a symbol's rows replace its rules;
    emptied rows delete them on "Current state".

    Args:
        bridge_id, profile_id: the bridge and one of its profiles.
        revision: the revision the file was exported from (export_bridge_profile
            `revision`); it must still be the profile's lastRevision.
        file_path: the .xlsx: a file name or a full path in the user's folder for files.
        allow_deletes: needed when the file deletes a value.
        dry_run: True returns the plan and sends nothing.

    Nothing is sent, and {error, ...} returned, when: the profile is not the bridge's, or
    revision is not its lastRevision (export again); a sheet's columns are not the
    export's; a sheet the profile lacks, or the read-only one, is edited; a symbol is empty,
    twice, not of the bridge, or Default values is misspelt or misplaced; a pool is emptied
    on "Current state" (write "delete"); rules are emptied on a named profile (use
    reset_bridge_parameter); a deletion lacks allow_deletes. The Cloud checks the values.

    Returns {ok, operationId, revision{before, after, lastSavedRevision}, staged, failed,
    notLanded, otherChanges, loggedOutsidePlan, import, next, undo}, read from the log of
    the operation and a second export. failed: the Cloud refused the symbol; outside
    Parameters its previous rules are gone with it (previousLost).
    """
    file_path = _local_path(file_path)
    mine, problem = _read_profile_book(file_path)
    if problem:
        return _refusal(f"{problem}.")
    _, profile, problem = await _own_profile(bridge_id, profile_id)
    if problem:
        return _refusal(problem)
    last = profile.get("lastRevision")
    if revision != last:
        return _refusal(f"revision {revision} is not the profile's lastRevision {last}: the "
                        "profile changed since the file was exported (an edit, a save, or an "
                        "apply, which renumbers 'Current state'). Export it again and repeat "
                        "the edits.", lastRevision=last)
    current = profile.get("profileName") == _CURRENT_STATE
    before = await _export_book(profile_id, revision)
    plan, refusals, unknown, notes = _profile_plan(mine, before, current)
    if unknown:
        symbols = None if current else await _bridge_symbols(bridge_id)
        refusals += [{**where, "problem": "not a symbol of this bridge's pools: the Cloud "
                      "would stage a change for a name nothing has"}
                     for where in unknown if symbols is None or where["symbol"] not in symbols]
    if refusals:
        return json.dumps({"error": f"{len(refusals)} problem(s) in the file. Nothing was sent.",
                           "problems": refusals[:_LISTED],
                           "fix": "correct the file, or export the profile again"}, indent=2)
    items = _plan_items(plan)
    if not items:
        return json.dumps({"ok": True, "note": "the file changes nothing - nothing was sent",
                           **({"notes": notes} if notes else {})}, indent=2)
    deletes = [item for item in items if item["kind"] == "delete"]
    if dry_run or (deletes and not allow_deletes):
        out: dict[str, Any] = {"plan": _listed(items), "deletes": len(deletes)}
        if notes:
            out["notes"] = notes
        if not dry_run:
            return _refusal(f"the file deletes {len(deletes)} value(s) of the bridge: pass "
                            "allow_deletes=True to stage that.", **out)
        return json.dumps({"dryRun": True, **out, "note": "nothing was sent"
                           + (" - the deletions need allow_deletes=True" if deletes else "")},
                          indent=2)
    result = await _run_profile_import(bridge_id, profile_id, revision, plan, before, current)
    if notes:
        result["notes"] = notes
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: read the hedging multipliers", annotations=_READ_ONLY)
async def get_bridge_hedging(
    bridge_id: int,
) -> str:
    """Read a bridge's A/B book rules; see get_recipe("bridge_ab_book").

    The hedging multipliers of an MT4 bridge or MT5 gateway, as the portal shows
    them under Hedging > A/B book routing.

    Endpoint: POST bridge/hedging.

    Read from the running bridge, not from a profile: this is what is in effect now.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).

    Returns {login[], colour[], country[], comment[], group[]} — one list per kind
    of rule, in the shape set_bridge_hedging takes. hedgingMultiplier is the % of the
    volume hedged to the LP (0 = B-book, 100 = A-book); minVolume / maxVolume are in
    lots; coreSymbols null = every symbol. objectHash / __hash are computed by the
    Cloud.

    404 "Bridge with id=N not found": no such bridge for this client. 404
    "Configuration for bridge with id=N not found": the bridge is Offline -
    get_faq("bridge_offline"). A multiplier that does not seem to apply:
    get_faq("hedging_rule_ignored").
    Needs the permission MT4BridgeConfigureAAndBBook or MT5GatewayEdit.
    """
    result = await _post("/api/v1/config/bridge/hedging", {"bridgeId": bridge_id})
    return json.dumps(result, indent=2)


@mcp.tool(title="Bridges: set the hedging multipliers", annotations=_CLOUD_WRITE)
async def set_bridge_hedging(
    bridge_id: int,
    login: list[dict[str, Any]] | None = None,
    colour: list[dict[str, Any]] | None = None,
    country: list[dict[str, Any]] | None = None,
    comment: list[dict[str, Any]] | None = None,
    group: list[dict[str, Any]] | None = None,
) -> str:
    """Set a bridge's A/B book rules; see get_recipe("bridge_ab_book").

    MT4 bridge or MT5 gateway; the portal's Hedging > A/B book routing. PUT
    bridge/hedging.

    APPLIES AT ONCE to the running bridge: no save/apply, no undo. ASK FIRST: show
    the user the rules before and after, and call only after their explicit yes. Keep
    the get_bridge_hedging answer from before the call to put it back.

    hedgingMultiplier: int 0-100, the % of the volume hedged to the LP (0 = B-book,
    100 = A-book).

    Five lists, one per kind of rule. A list you pass REPLACES that kind: a rule
    left out of it is DELETED; a list left as None is kept. So to add one login rule,
    take `login` from get_bridge_hedging, append the rule and pass the full list.

    Fields per kind:
      login:   {logins:[int], coreSymbols:[str]|null, hedgingMultiplier:int}
      group:   {includedGroups:[str], excludedGroups:[str], coreSymbols:[str]|null,
                minVolume:number, maxVolume:number, hedgingMultiplier:int}  # lots
      colour:  {colour:int, hedgingMultiplier:int}                       # MT4 only
      country: {country:str, coreSymbols:[str]|null, hedgingMultiplier:int}
      comment: {login:int, coreSymbols:[str]|null, hedgingMultiplier:int}
               # login = the comment: a whole number only
    objectHash / __hash are ignored.

    NOT ATOMIC. Refused as a whole, nothing written (400): a duplicate login, colour,
    country or comment; group rules overlapping on symbol + volume + groups;
    minVolume > maxVolume. Found only while writing, kind after kind (login,
    colour, country, comment, group): a coreSymbol the client does not have, a
    bridge error, a timeout — the kinds already written stay changed. After any
    error re-read get_bridge_hedging.

    Args:
        bridge_id: bridge/gateway id (get_bridges, field `id`).
        login/colour/country/comment/group: the full list for that kind, or None
            to keep it.

    Returns {status: 202, ok: true} — the Cloud sends no body. Read the result back
    with get_bridge_hedging. Which rule wins, and why an order was B-booked anyway:
    get_faq("hedging_rule_ignored").
    """
    # The endpoint replaces each category wholesale, so a category we don't
    # explicitly set must be echoed back from current state or it gets deleted.
    current = await _post("/api/v1/config/bridge/hedging", {"bridgeId": bridge_id})

    def _keep(provided: list[dict[str, Any]] | None, key: str) -> list[dict[str, Any]]:
        if provided is not None:
            return provided
        val = current.get(key) if isinstance(current, dict) else None
        return val or []

    body = {
        "bridgeId": bridge_id,
        "login": _keep(login, "login"),
        "colour": _keep(colour, "colour"),
        "country": _keep(country, "country"),
        "comment": _keep(comment, "comment"),
        "group": _keep(group, "group"),
    }
    result = await _put("/api/v1/config/bridge/hedging", body)
    return json.dumps(result, indent=2)


# ===========================================================================
# Floating Leverage Tools
# ===========================================================================

# Floating leverage works on both platforms, but almost every field around it differs.
# These two constants are the difference, in one place, because getting either wrong
# fails silently rather than loudly.
_FLL_SERVER_TYPES = ("Mt4", "Mt5")

# Symbol-mask separator per platform. MT4 parses "*/EURUSD.v", MT5 "*\EURUSD.1".
# A mask carrying the other platform's slash imports with a 200 and then never
# matches a position — no error anywhere. Confirmed on a test stand: the MT5 plugin's own
# symbolGroups read back as "*\\EURUSDr1".
_FLL_MASK_SEP = {"Mt4": "/", "Mt5": "\\"}


def _fll_server_type(server_type: str) -> str:
    """Normalise and validate a serverType, or raise ValueError.

    Accepts any casing ("mt4", "MT4") and returns the exact spelling the Cloud wants.
    Worth doing locally: the API's own rejection of a bad value is a bare 400.
    """
    match = {s.lower(): s for s in _FLL_SERVER_TYPES}.get(str(server_type).strip().lower())
    if match is None:
        raise ValueError(
            f"server_type {server_type!r} is not valid — use one of {list(_FLL_SERVER_TYPES)}"
        )
    return match


def _fll_is_equity(rule: dict[str, Any]) -> bool:
    """An Equity rule, in the builder's or the /config read-back spelling."""
    calc = rule.get("calculation_type", rule.get("calculationType"))
    return _fll_alias(calc, _FLL_CALC_ALIASES) == "Equity"


def _fll_mask_warnings(rules: list[dict[str, Any]], server_type: str) -> list[dict[str, str]]:
    """Flag symbol masks that carry the other platform's slash.

    Returns one entry per suspect rule rather than raising: a mask legitimately may
    carry no separator at all ("*EURUSD*" matches on both), so this is advice, not a
    rejection. Equity rules are skipped: the importer ignores their Symbols cell and
    stores "*/*" on both platforms, so a rule set read from an MT5 plugin and passed
    back would otherwise be refused for a mask nobody wrote.
    """
    want = _FLL_MASK_SEP[server_type]
    other = _FLL_MASK_SEP["Mt5" if server_type == "Mt4" else "Mt4"]
    out = []
    for i, r in enumerate(rules):
        if _fll_is_equity(r):
            continue
        mask = str(r.get("symbols", "") or "")
        if other in mask and want not in mask:
            out.append({
                "rule": r.get("name") or f"rules[{i}]",
                "symbols": mask,
                "warning": f"mask uses {other!r} but {server_type} matches on {want!r} — "
                           f"it will import cleanly and then never match a position",
                "suggested": mask.replace(other, want),
            })
    return out


async def _fll_read(path: str, body: dict[str, Any], as_role: str = "full") -> Any:
    """POST a floating-leverage read; a 500 gets a hint.

    The Cloud keeps no copy of the rules: it asks the running bridge / plugin, and
    answers a bare 500 {status, traceId} when the component does not reply.

    With a permission-test PAT (as_role other than "full") a refusal is the result of
    the test, so it is returned, not raised: {"refused": {request, httpStatus, body,
    hint?}}. An unknown as_role still raises before anything is sent.
    """
    if as_role != "full":
        res = await _post_status(path, body, as_role=as_role)
        if not res["ok"]:
            return {"refused": {"request": path.rsplit("/", 1)[-1], **res}}
        return res.get("body")
    try:
        return await _post(path, body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 500:
            raise
        raise httpx.HTTPStatusError(
            f"{exc} | hint: a 500 here means the component is offline - the Cloud reads "
            "the rules from the running MT4 bridge / MT5 plugin (get_bridge_statuses, "
            "get_floating_leverage_status)",
            request=exc.request, response=exc.response) from None


def _fll_compact_rule(rule: dict[str, Any]) -> dict[str, Any]:
    """Drop empty/false fields and flatten tiers. Keeps numeric 0 (see below)."""
    out = {}
    for k, v in rule.items():
        # `v not in (None, "", False)` would also delete 0 — and priority 0 or a
        # leverage of 0 is exactly the value worth seeing.
        if v is None or v is False or v == "" or v == []:
            continue
        if k == "positionTiers" and isinstance(v, list):
            out[k] = "|".join(f"{t.get('leverage')}-{t.get('position')}" for t in v)
        else:
            out[k] = v
    return out


@mcp.tool(title="Floating leverage: read the rules and symbol groups", annotations=_READ_ONLY)
async def get_floating_leverage_config(
    component_id: int,
    server_type: str = "Mt5",
    name_contains: str = "",
    limit: int = 100,
    compact: bool = False,
    as_role: str = "full",
) -> str:
    """Read floating-leverage rules and symbol groups of an MT4 bridge or MT5 plugin.

    Read from the running component (POST floating-leverage/config).

    Args:
        component_id: DIFFERS BY PLATFORM:
              Mt4 -> the MT4 **bridge** id, from get_bridges() or the Cloud UI URL
                     /mt-bridge/<bridgeId>/mt4-floating-leverage.
              Mt5 -> the floating-leverage **plugin** id, from the UI URL
                     /mt5-floating-leverage/<pluginId>/rule, or from
                     get_floating_leverage_plugins (`id`).
                     The MT5 *gateway* id -> 404.
            Ids change when a bridge or plugin is registered again: on a 404 look
            the id up before assuming the service is down.
        server_type: "Mt4" or "Mt5" (any casing). It must match the component: Mt4
            with an MT5 gateway id answers 200 with NO rules, not an error.
        name_contains: case-insensitive substring of the rule `name` ONLY — not of
            symbols or groups.
        limit: max rules returned (default 100); totalRules is the full count.
        compact: drop empty/false fields and render positionTiers as
            "leverage-position" strings. About a third smaller.
        as_role: "full" (default); "lp" / "me" send the permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME), and a refusal is then returned as
            {request, httpStatus, body, hint?} instead of raised.

    Returns {componentId, serverType, totalRules, shownRules, rules[], symbolGroups[]}.
    isDisabled true = the rule is switched off. start / end: [day.]hh:mm:ss, MT server
    time, Sunday = 0 ("1.22:00:00" = Mon 22:00, "00:00:00" = Sun 0:00); both "00:00:00" =
    always active.

    Refusals: 404 unknown id; 403 "No access" a bridge outside the PAT's role or another
    client's, or a missing permission (named); 500 = the component is offline.

    Gotcha: symbol masks use OPPOSITE slashes: MT4 "*/EURUSD.v" vs MT5
    "*\\EURUSD.1". The wrong slash imports with a 200 and then never matches;
    set_floating_leverage_rules refuses it. An Equity rule always reads "*/*": the
    Cloud ignores its mask.
    """
    try:
        stype = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)

    body = {"componentId": component_id, "serverType": stype}
    result = await _fll_read("/api/v1/config/floating-leverage/config", body, as_role)
    if isinstance(result, dict) and "refused" in result:
        return json.dumps(result["refused"], indent=2)

    rules = result.get("rules", []) if isinstance(result, dict) else []
    total = len(rules)
    if name_contains:
        needle = name_contains.lower()
        rules = [r for r in rules if needle in str(r.get("name", "")).lower()]
    rules = rules[:limit]
    if compact:
        rules = [_fll_compact_rule(r) for r in rules]

    return json.dumps({
        "componentId": component_id,
        "serverType": stype,
        "totalRules": total,
        "shownRules": len(rules),
        "rules": rules,
        "symbolGroups": result.get("symbolGroups", []) if isinstance(result, dict) else [],
    }, indent=2)


@mcp.tool(title="Floating leverage: online status of the MT5 plugin", annotations=_READ_ONLY)
async def get_floating_leverage_status(
    plugin_id: int,
) -> str:
    """Get the MT5 floating-leverage plugin's online status. MT5 ONLY.

    Args:
        plugin_id: the floating-leverage PLUGIN id — the number in the Cloud UI URL
            /mt5-floating-leverage/<pluginId>/rule. Not a gateway or bridge id.

    Returns {online: bool[, hint]} — true when the plugin answered the Cloud just now;
    false carries a hint: get_faq("fl_plugin_offline") has the checks.
    404 = no such plugin; 403 "No access" = another client's.

    Gotchas:
      - There is no MT4 equivalent. The Cloud exposes this for the MT5 plugin only
        (its own spec titles it "Gets MT5 floating leverage plugin status"); for an
        MT4 bridge, check the bridge itself with get_bridge_statuses.
      - The request field is `floatingLeveragePluginId`, not `componentId`. An earlier
        version of this tool sent `componentId` and got a 404 for every id.
    """
    body = {"floatingLeveragePluginId": plugin_id}
    result = await _post("/api/v1/config/floating-leverage/status", body)
    if isinstance(result, dict) and result.get("online") is False:
        result["hint"] = _FAQ_HINTS["fl_plugin_offline"]
    return json.dumps(result, indent=2)


_FLL_PLUGINS = "/api/v1/config/floating-leverage/plugin/all"
_FLL_PLUGIN_STATUS = "/api/v1/config/floating-leverage/plugin/status"
_FLL_PLUGIN_TIMES = ("connectedAt", "lastReceivedMessage", "configurationCreatedAt",
                     "configurationLastUpdatedAt", "configurationLastAccessedAt")


def _json_kind(value: Any) -> str:
    """How a JSON value was typed on the wire: "string", "number" or "null"."""
    if value is None:
        return "null"
    if isinstance(value, str):
        return "string"
    return "number" if isinstance(value, (int, float)) and not isinstance(value, bool) else "other"


@mcp.tool(title="Floating leverage: list the MT5 plugins", annotations=_READ_ONLY)
async def get_floating_leverage_plugins(as_role: str = "full") -> str:
    """List MT5 floating-leverage plugins; setup: get_recipe("mt5_floating_leverage").

    MT5 ONLY. Endpoints: POST floating-leverage/plugin/all + plugin/status, joined by
    senderId. A Cloud build without the routes is named in the hint of `refused`; the
    plugin id is then the number in the portal address
    /mt5-floating-leverage/<pluginId>/rule.

    `id` is the component id the other FL tools take with server_type "Mt5". senderId is
    the id the plugin connects to the YB Plugin Proxy with; it can exceed 2^53, so it is
    returned as a string and the two lists are joined as strings.

    Args:
        as_role: "full" (default); "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME). Any other value is refused, nothing sent.

    Returns {items[{id, name, senderId, status, version, connectedAt, lastReceivedMessage,
    configurationCreatedAt, configurationLastUpdatedAt, configurationLastAccessedAt}],
    statusWithoutPlugin[], senderIdTypes{plugins, statuses}[, hint]}. status: Online /
    Offline / Unknown ("Online" = the plugin proxy lists it now); null when the status
    answer has no row for the plugin. An Offline plugin: get_faq("fl_plugin_offline").
    connectedAt / lastReceivedMessage of an Online plugin can read as dates in 1970:
    the Cloud's values, not a disconnect - `status` is the answer. Offline, they and
    `version` are null: that does not show whether it was ever connected.
    senderIdTypes = how each answer typed senderId in its JSON.
    Both routes are always asked, so a permission test sees each one's own answer. A
    refusal is returned, not raised: {refused[{request, httpStatus, body, hint?}],
    plugins? | statuses?} — the items of the route that was not refused; a 403 names the
    missing permission (MTBridgeFloatingLeverageRulesSetup).
    """
    plugins = await _post_status(_FLL_PLUGINS, {}, as_role=as_role)
    statuses = await _post_status(_FLL_PLUGIN_STATUS, {}, as_role=as_role)
    p_items = (plugins.get("body") or {}).get("items") or [] if plugins["ok"] else []
    s_items = (statuses.get("body") or {}).get("items") or [] if statuses["ok"] else []
    refused = [{"request": name, **res}
               for name, res in (("plugin/all", plugins), ("plugin/status", statuses))
               if not res["ok"]]
    if refused:
        # The same fields as the joined rows below, never the raw items, so that no
        # connection token is returned.
        out: dict[str, Any] = {"refused": refused}
        if plugins["ok"]:
            out["plugins"] = [{"id": p.get("id"), "name": p.get("name"),
                               "senderId": None if p.get("senderId") is None
                               else str(p.get("senderId"))} for p in p_items]
        if statuses["ok"]:
            out["statuses"] = [{"senderId": None if s.get("senderId") is None
                                else str(s.get("senderId")),
                                **{k: s.get(k) for k in ("status", "version", *_FLL_PLUGIN_TIMES)}}
                               for s in s_items]
        return json.dumps(out, indent=2)

    by_sender = {str(s.get("senderId")): s for s in s_items}
    items = []
    for p in p_items:
        sender = p.get("senderId")
        state = by_sender.pop(str(sender), None) or {}
        row = {"id": p.get("id"), "name": p.get("name"),
               "senderId": None if sender is None else str(sender),
               "status": state.get("status"), "version": state.get("version")}
        row.update({k: state.get(k) for k in _FLL_PLUGIN_TIMES})
        items.append(row)
    orphans = [{**s, "senderId": str(s.get("senderId"))} for s in by_sender.values()]
    out = {
        "items": items,
        "statusWithoutPlugin": orphans,
        "senderIdTypes": {
            "plugins": sorted({_json_kind(p.get("senderId")) for p in p_items}),
            "statuses": sorted({_json_kind(s.get("senderId")) for s in s_items}),
        },
    }
    if any(row["status"] == "Offline" for row in items):
        out["hint"] = _FAQ_HINTS["fl_plugin_offline"]
    return json.dumps(out, indent=2)


# Register, read and unregister an MT5 FL plugin, and force update one rule (a Cloud build
# without these routes is named by _error_hint, as for any tool). A plugin's connection token
# never leaves this server in a tool result: it is masked and described by its length and a
# hash prefix, so two reads can be compared, and save_token_to writes it to a local file for
# whoever sets up the plugin on the MT5 server.
_FLL_PLUGIN = "/api/v1/config/floating-leverage/plugin"
_FLL_PLUGIN_DETAILS = _FLL_PLUGIN + "/details"
_FLL_FORCE_UPDATE = "/api/v1/config/floating-leverage/rule/force-update"


def _fll_token_facts(token: Any) -> dict[str, Any]:
    """What can be said of a plugin token without showing it."""
    if not token:
        return {"tokenPresent": False}
    text = str(token)
    return {"tokenPresent": True, "tokenLength": len(text),
            "tokenSha256Prefix": hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]}


def _fll_plugin_answer(result: dict[str, Any], save_token_to: str,
                       registered: bool = False) -> dict[str, Any]:
    """Mask the token of a plugin answer in place, describe it, and save it when asked.

    senderId goes out as a string: the Cloud makes it a random long, which may exceed 2^53.
    `next` says where the values of the MT5 side come from; registered = the plugin was
    created by this call, so it is Offline.
    """
    plugin = result.get("body")
    if not (result["ok"] and isinstance(plugin, dict)):
        return result
    if plugin.get("senderId") is not None:
        plugin["senderId"] = str(plugin["senderId"])
    token = plugin.get("token")
    if save_token_to:
        if token:
            params = {k: plugin.get(k) for k in ("id", "name", "senderId", "token")}
            try:
                _write_secret_json(save_token_to, params)
                result["tokenSavedTo"] = save_token_to
            except OSError as exc:
                result["tokenSaveError"] = (
                    f"{exc}. The token is not lost: call get_floating_leverage_plugin_details("
                    f"plugin_id={plugin.get('id')}, save_token_to=...).")
        else:
            result["tokenSaveError"] = "The answer carries no token - no file written."
    if token:
        plugin["token"] = "***"
    result["token"] = _fll_token_facts(token)
    result["next"] = _fll_plugin_next(registered, "tokenSavedTo" in result)
    return result


# What a person still needs once a plugin is registered or read, said in the answer itself:
# Claude Desktop's chat passes the model a tool's result, and of a description only its
# first line until the tool is loaded. The Cloud's API returns two of the three values the
# plugin on the MT5 server takes; the third, Hostname, and the download link of the plugin
# file are shown only by a portal page. Customer-facing, under the rules of a recipe.
_FLL_PLUGIN_NEXT = (
    "{state} takes three values: SenderId, Hostname and Token. {token} Hostname is not "
    "in this answer and no tool returns it, nor the download link of the plugin file: the "
    "user opens the Cloud portal - Plugins, MT5 Floating Leverage, this plugin's menu, View "
    "configuration instructions - and that page shows both. Hostname is the address and "
    "port of the Cloud's own plugin endpoint, not the address of the MT5 server. The whole "
    "list for the person on the MT5 server: get_recipe(\"mt5_floating_leverage\"), step 3.")
_FLL_PLUGIN_NEXT_STATE = {
    True: ("Registered, and Offline until a person sets the plugin up on the MT5 server, "
           "where it"),
    False: "The plugin on the MT5 server",
}
_FLL_PLUGIN_NEXT_TOKEN = {
    True: "SenderId and Token are in the file `tokenSavedTo` names.",
    False: ("SenderId is in `body`; the token is masked - "
            "get_floating_leverage_plugin_details(<id>, save_token_to=<a file path>) writes "
            "both to a file."),
}


def _fll_plugin_next(registered: bool, token_saved: bool) -> str:
    """The `next` of a plugin answer: where the three values of the MT5 side come from."""
    return _FLL_PLUGIN_NEXT.format(state=_FLL_PLUGIN_NEXT_STATE[registered],
                                   token=_FLL_PLUGIN_NEXT_TOKEN[token_saved])


def _fll_refusal_hint(result: dict[str, Any], what: str) -> dict[str, Any]:
    """Name the cause of a refusal of the plugin and force-update routes.

    An empty 404 / 405 keeps the hint _status_result gave it (_error_hint: a Cloud build
    without the route, or a PAT the Cloud did not accept).
    """
    if result["ok"]:
        return result
    status = result.get("httpStatus")
    body = result.get("body")
    detail = (" ".join(str(body.get(k) or "") for k in ("title", "detail"))
              if isinstance(body, dict) else str(body or ""))
    if status == 403 and "No access" in detail:
        result["hint"] = ("the component, not the PAT: the plugin or bridge belongs to another "
                          "client, or is an MT4 bridge the PAT's role does not grant - "
                          "get_faq(\"empty_list\")")
    elif status == 403 and "permission" in detail:
        result["hint"] = "the PAT's role lacks the permission MTBridgeFloatingLeverageRulesSetup"
    elif status == 404 and detail.strip():
        result["hint"] = (f"no such {what} for this PAT's client - ids change when a component "
                          "is registered again; look it up before repeating the call")
    elif status == 500:
        result["hint"] = ("a 500 here usually means the bridge / plugin is offline: the Cloud "
                          "reads its rules from the running component first")
    return result


@mcp.tool(title="Floating leverage: register a new MT5 plugin", annotations=_CLOUD_WRITE)
async def register_floating_leverage_plugin(
    name: str,
    save_token_to: str = "",
    as_role: str = "full",
    overwrite: bool = False,
) -> str:
    """Register an MT5 floating-leverage plugin: get_recipe("mt5_floating_leverage").

    Endpoint: POST floating-leverage/plugin. Writes to the Cloud. A Cloud build without
    the route changes nothing, and the hint says so.

    Gotchas:
      - Not idempotent: every call creates another plugin, and the Cloud does not
        refuse a duplicate name. After a timeout, check get_floating_leverage_plugins
        before repeating.
      - It is created in the client the PAT acts for at the moment of the call (a user
        of several clients: their default client).
      - Registration only issues an identity: the plugin is Offline, and reads of its
        rules answer 500, until a person installs it on the MT5 server and enters
        SenderId, Hostname and Token there. Hostname is in no answer of this server:
        `next` names the portal page that shows it - pass it on to the user.
      - The token is masked (`***`); `token` describes it (length, SHA-256 prefix) so a
        later read can be compared. save_token_to writes it to a file;
        get_floating_leverage_plugin_details does the same later.

    Args:
        name: the plugin's name, 1-256 characters. Sent as given: the Cloud answers 400
            "The name is missing or too long".
        save_token_to: local path for {id, name, senderId, token} as JSON. Its folder
            must exist - checked before anything is sent. The file holds a secret: keep
            it out of repositories and delete it once used.
        as_role: "full" (default); "lp" / "me" send the permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME).

    Returns {httpStatus, ok, body{id, name, senderId (a string), token: "***"},
    token{tokenPresent, tokenLength?, tokenSha256Prefix?}, next[, tokenSavedTo |
    tokenSaveError]}. `id` is the component id the other FL tools take with server_type
    "Mt5". A refusal is returned (ok false, body = the Cloud's error, hint), not raised;
    a 403 naming a permission = MTBridgeFloatingLeverageRulesSetup is missing.
    """
    save_token_to = _local_path(save_token_to)
    _check_target(save_token_to, overwrite)
    if save_token_to and not os.path.isdir(os.path.dirname(os.path.abspath(save_token_to))):
        return json.dumps({"error": f"The folder of save_token_to does not exist: {save_token_to}. "
                                    "Nothing was sent."}, indent=2)
    result = await _post_status(_FLL_PLUGIN, {"name": name}, as_role=as_role)
    _fll_plugin_answer(result, save_token_to, registered=True)
    return json.dumps(_fll_refusal_hint(result, "plugin"), indent=2)


@mcp.tool(title="Floating leverage: read one MT5 plugin, or save its token to a file",
          annotations=_FILE_WRITE)
async def get_floating_leverage_plugin_details(
    plugin_id: int,
    save_token_to: str = "",
    as_role: str = "full",
    overwrite: bool = False,
) -> str:
    """Read one MT5 floating-leverage plugin with its sender id and token.

    Endpoint: POST floating-leverage/plugin/details. A Cloud build without the route is
    named in the hint.

    The token is masked (`***`); `token` describes it (length, SHA-256 prefix), so this
    read and the one register_floating_leverage_plugin returned compare without showing
    it. save_token_to writes it to a local file for whoever sets up the plugin. The
    Hostname the plugin also needs is in no answer of this server: `next` names the
    portal page that shows it (the plugin list, View configuration instructions) - pass
    it on to the user.

    Args:
        plugin_id: the floating-leverage PLUGIN id - get_floating_leverage_plugins (`id`)
            or the UI URL /mt5-floating-leverage/<pluginId>/rule. Not a gateway id.
        save_token_to: local path for {id, name, senderId, token} as JSON. The file holds
            a secret: keep it out of repositories and delete it once used.
        as_role: "full" (default); "lp" / "me" send the permission-test PATs.

    Returns {httpStatus, ok, body{id, name, senderId (a string), token: "***"},
    token{tokenPresent, tokenLength?, tokenSha256Prefix?}, next[, tokenSavedTo |
    tokenSaveError]}. Refusals are returned, not raised, with a hint: 403 "No access" =
    another client's plugin; 404 = no such plugin; 400 = plugin_id below 1.
    """
    save_token_to = _local_path(save_token_to)
    _check_target(save_token_to, overwrite)
    result = await _post_status(_FLL_PLUGIN_DETAILS, {"floatingLeveragePluginId": plugin_id},
                                as_role=as_role)
    _fll_plugin_answer(result, save_token_to)
    return json.dumps(_fll_refusal_hint(result, "plugin"), indent=2)


@mcp.tool(title="Floating leverage: unregister (delete) an MT5 plugin",
          annotations=_CLOUD_WRITE)
async def unregister_floating_leverage_plugin(plugin_id: int, as_role: str = "full") -> str:
    """Unregister (delete) an MT5 floating-leverage plugin from the Cloud.

    Endpoint: DELETE floating-leverage/plugin. Writes to the Cloud. A Cloud build without
    the route changes nothing, and the hint says so.

    ASK FIRST: name the plugin to the user, and call only after their explicit yes.

    Permanent: the plugin's sender id and token go with it, so the plugin on the MT5 server
    can no longer connect, and registering again issues new ones. The Cloud keeps no copy
    of the rules - they live in the running plugin: export them first
    (export_floating_leverage) if they may be needed again.

    The DELETE is sent as asked, with no read before it: the Cloud itself answers 404 for
    an unknown id and 403 "No access" for another client's plugin, and deletes nothing
    then.

    Args:
        plugin_id: the floating-leverage PLUGIN id (get_floating_leverage_plugins, `id`).
            Not a gateway id.
        as_role: "full" (default); "lp" / "me" send the permission-test PATs.

    Returns {httpStatus, ok[, body][, hint]}: 200 = unregistered - check that the plugin
    left get_floating_leverage_plugins. A refusal is returned (ok false), not raised; 400 =
    plugin_id below 1.
    """
    result = await _delete_status(_FLL_PLUGIN, {"floatingLeveragePluginId": plugin_id},
                                  as_role=as_role)
    return json.dumps(_fll_refusal_hint(result, "plugin"), indent=2)


@mcp.tool(title="Floating leverage: force update one rule on open positions",
          annotations=_CLOUD_WRITE)
async def force_update_floating_leverage_rule(
    component_id: int,
    server_type: str,
    rule_name: str,
    as_role: str = "full",
) -> str:
    """Force update one floating-leverage rule on an MT4 bridge or MT5 plugin.

    Endpoint: POST floating-leverage/rule/force-update. A Cloud build without the route
    changes nothing, and the hint says so.

    CHANGES THE MARGIN OF OPEN POSITIONS AT ONCE. ASK FIRST: name the rule and the
    positions it reaches, and call only after the user's explicit yes.

    Gotchas:
      - It re-evaluates positions on the MT server. On some MT5 plugin builds a force
        update of ANY rule re-priced every open position of the server under the rule
        covering it now, not only this rule's. On a shared server, check which positions
        it reaches first.
      - component_id: Mt5 -> the FL PLUGIN id; Mt4 -> the MT4 BRIDGE id. Never an MT5
        gateway id, whatever the server type.
      - The Cloud reads the rules from the running component first: an offline bridge /
        plugin answers 500.
      - A rule that is saved and changes no margin: get_faq("fl_rule_no_effect").

    Args:
        component_id: see above (get_floating_leverage_plugins, get_bridges).
        server_type: "Mt4" or "Mt5" (any casing).
        rule_name: the saved rule's name, matched ignoring case; the component gets the
            name as stored.
        as_role: "full" (default); "lp" / "me" send the permission-test PATs.

    Returns {httpStatus, ok[, body][, hint]}: 200 = sent - the proof is the bridge /
    plugin journal line, not this answer. Refusals are returned, not raised: 404 = no
    such rule, bridge or plugin; 403 "No access" = another client's component, or an MT4
    bridge the PAT's role does not grant; 400 = a field missing.
    """
    try:
        stype = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)
    if not str(rule_name or "").strip():
        return json.dumps({"error": "rule_name is empty - nothing was sent."}, indent=2)
    body = {"componentId": component_id, "serverType": stype, "ruleName": rule_name}
    result = await _post_status(_FLL_FORCE_UPDATE, body, as_role=as_role)
    return json.dumps(_fll_refusal_hint(result, "rule, bridge or plugin"), indent=2)


# The Rules sheet's column order, exactly as the Cloud's own export writes it. Keep it: the
# import reads cells by position. The identical order also makes an exported and a generated
# file diffable, which is how you check a rule went in as intended.
_FLL_COLUMNS = [
    "Name", "Symbols", "Groups", "Currency", "Calculation Type",
    "Position Range Type", "Start", "End", "Change On Interval End",
    "Apply to new positions", "Position Tiers", "Force Update", "Disabled", "Priority",
]

# Accepted values for the two enumerated columns, taken from the export's Hidden_1
# sheet (which backs the UI's dropdowns). Anything else is rejected on import.
_FLL_CALC_TYPES = ("Leverage", "Margin multiplier", "Margin percent", "Equity")
_FLL_RANGE_TYPES = ("MetaTrader lots", "Notional value")


def _fll_tiers_to_cell(tiers: Any) -> str:
    """Render position tiers into the Excel cell format: "1-1|2-1|3-1".

    Accepts either the string form (passed through) or a list of
    {"leverage": L, "position": P} / [L, P] pairs.

    Each pair is written "<leverage>-<position>", pipe-separated — leverage FIRST.
    Confirmed by round-trip on a test stand's MT5 FL plugin (2026-09-09): writing the cell
    "100-5|200-10" reads back as
    [{"position": 5, "leverage": 100}, {"position": 10, "leverage": 200}].
    Do not "correct" this to position-first: the reversed form imports cleanly with a
    200 and silently inverts every tier.
    """
    if isinstance(tiers, str):
        return tiers
    parts = []
    for t in tiers:
        if isinstance(t, dict):
            lev, pos = t.get("leverage"), t.get("position")
        else:
            lev, pos = t[0], t[1]
        if lev is None or pos is None:
            raise ValueError(f"tier needs both leverage and position: {t!r}")
        parts.append(f"{_fll_num(lev)}-{_fll_num(pos)}")
    return "|".join(parts)


def _fll_num(v: Any) -> str:
    """Format a tier number without a trailing .0 (the sheet writes 1, not 1.0)."""
    f = float(v)
    return str(int(f)) if f == int(f) else str(f)


# Keys build_floating_leverage_rules_file reads. Anything else used to be dropped
# silently: on 2026-09-30 rules passed in the /config read-back shape (positionTiers,
# isDisabled, calculationType) were built with empty tiers, ATNP off and Disabled off
# on every row — the Cloud rejected them only because the tiers were empty.
_FLL_BUILDER_KEYS = (
    "name", "symbols", "groups", "currency", "calculation_type",
    "position_range_type", "start", "end", "change_on_interval_end",
    "apply_to_new_positions", "tiers", "force_update", "disabled", "priority",
)

# The /config read-back field names, so a rule read with get_floating_leverage_config
# (compact or not) can be edited and passed straight back.
_FLL_READBACK_KEYS = {
    "calculationType": "calculation_type",
    "positionRangeType": "position_range_type",
    "changeOnIntervalEnd": "change_on_interval_end",
    "applyToNewPositions": "apply_to_new_positions",
    "isDisabled": "disabled",
    "positionTiers": "tiers",
    "forceUpdate": "force_update",
}

# Enum spellings -> the sheet's label. /config reads back "MarginMultiplier", "Lots";
# the spec declares ints (0-3, 0-1) in the same order as the sheet's dropdowns.
_FLL_CALC_ALIASES = {
    "leverage": "Leverage", "0": "Leverage",
    "marginmultiplier": "Margin multiplier", "1": "Margin multiplier",
    "marginpercent": "Margin percent", "marginpercentage": "Margin percent",
    "2": "Margin percent",
    "equity": "Equity", "3": "Equity",
}
_FLL_RANGE_ALIASES = {
    "metatraderlots": "MetaTrader lots", "lots": "MetaTrader lots", "0": "MetaTrader lots",
    "notionalvalue": "Notional value", "notional": "Notional value", "1": "Notional value",
}
_FLL_DAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
_FLL_DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")


def _fll_alias(value: Any, aliases: dict[str, str]) -> Any:
    """Map an enum spelling onto the sheet's label; unknown values pass through."""
    key = str(value).strip().lower().replace(" ", "").replace("_", "")
    return aliases.get(key, value)


def _fll_time_to_cell(value: Any) -> Any:
    """Turn a rule's Start / End into the sheet's "Mon 22:0", or raise ValueError.

    Accepts a /config TimeSpan ("1.22:00:00", "00:00:00": the day is the number before
    the dot, Sunday = 0 — verified on a test stand: "Mon 22:00" read back as "1.22:00:00") and
    the sheet's own form, "Mon 22:00" or "monday 22:0". An empty value passes through:
    it is 00:00, as the importer reads it.

    Anything else is refused here, because the importer does not refuse it: a cell it
    cannot parse ("Xyz 25:99", "mon 22:00" in lower case, "22:00") is stored as
    Sun 0:0 without an error, and a rule whose Start and End are both Sun 0:0 is
    active all week.
    """
    text = "" if value is None else str(value).strip()
    if not text:
        return value
    m = re.fullmatch(r"(?:(\d+)\.)?(\d{1,2}):(\d{2}):(\d{2})", text)
    if m:
        day, hh, mm, ss = int(m.group(1) or 0), int(m.group(2)), int(m.group(3)), int(m.group(4))
        if day > 6 or ss:
            raise ValueError(f"{value!r}: day must be 0-6 and seconds 0 — write it as 'Mon 22:0'")
        return f"{_FLL_DAYS[day]} {hh}:{mm}"
    m = re.fullmatch(r"([A-Za-z]{3,9}) (\d{1,2}):(\d{1,2})", text)
    days = [i for i, name in enumerate(_FLL_DAY_NAMES)
            if m and name.lower().startswith(m.group(1).lower())]
    if not days or int(m.group(2)) > 23 or int(m.group(3)) > 59:
        raise ValueError(
            f"{value!r} is not a weekday and time like 'Mon 22:00' — the Cloud would store "
            "it as 'Sun 0:0' without an error, and a rule with Start and End both at "
            "'Sun 0:0' is active all week")
    return f"{_FLL_DAYS[days[0]]} {int(m.group(2))}:{int(m.group(3))}"


def _fll_normalize_rule(rule: dict[str, Any], raw: bool = False) -> dict[str, Any]:
    """Accept builder keys or the /config read-back shape; refuse any other key.

    Raises ValueError naming the unknown or doubled keys rather than dropping them.
    raw=True renames the keys only: values (enums, Start/End) stay exactly as given.
    """
    out: dict[str, Any] = {}
    unknown = []
    for k, v in rule.items():
        key = _FLL_READBACK_KEYS.get(k, k)
        if key not in _FLL_BUILDER_KEYS:
            unknown.append(k)
            continue
        if key in out:
            raise ValueError(f"{key!r} given twice (as {k!r} and its other spelling)")
        out[key] = v
    if unknown:
        raise ValueError(
            f"unknown key(s) {unknown} — use {list(_FLL_BUILDER_KEYS)} "
            f"or the get_floating_leverage_config field names"
        )
    if raw:
        return out
    if "calculation_type" in out:
        out["calculation_type"] = _fll_alias(out["calculation_type"], _FLL_CALC_ALIASES)
    if "position_range_type" in out:
        out["position_range_type"] = _fll_alias(out["position_range_type"], _FLL_RANGE_ALIASES)
    for key in ("start", "end"):
        if key in out:
            out[key] = _fll_time_to_cell(out[key])
    return out


def _fll_raw_row(r: dict[str, Any], i: int) -> list[Any]:
    """One sheet row with every given value written as is (raw=True): no enum check,
    no bool/int coercion, an empty or missing name allowed. Absent keys take the
    same defaults as a checked row, so a negative case names only the field under test.
    """
    tiers = r.get("tiers", "")
    if not isinstance(tiers, str):
        tiers = _fll_tiers_to_cell(tiers)
    return [
        r.get("name", ""),
        r.get("symbols", "*"),
        r.get("groups", "*"),
        r.get("currency", ""),
        r.get("calculation_type", "Margin multiplier"),
        r.get("position_range_type", "MetaTrader lots"),
        r.get("start", "Sun 0:0"),
        r.get("end", "Sun 0:0"),
        r.get("change_on_interval_end", False),
        r.get("apply_to_new_positions", False),
        tiers,
        r.get("force_update", False),
        r.get("disabled", False),
        r.get("priority", i + 1),
    ]


@mcp.tool(title="Floating leverage: write rules to an Excel file", annotations=_FILE_WRITE)
async def build_floating_leverage_rules_file(
    rules: list[dict[str, Any]],
    output_path: str,
    raw: bool = False,
    omit_columns: list[str] = [],
    symbol_groups: list[Any] | None = None,
    overwrite: bool = False,
) -> str:
    """Write floating-leverage rules to an .xlsx the Cloud importer accepts.

    GOTCHAS: masks are platform-specific — MT4 "*/EURUSD.v", MT5 "*\\EURUSD.1";
    the wrong slash imports with 200 and never matches ("*EURUSD*" works on both).

    Prefer set_floating_leverage_rules (build + import + mask check).

    Args:
        rules: one dict per rule; only "name" is required, the rest default as in
            the UI. Keys [Excel column]:
              name [Name]; symbols [Symbols]; groups [Groups], e.g. "QA_*";
              currency [Currency]: "" or a 3-letter code;
              calculation_type: Leverage | Margin multiplier | Margin percent | Equity;
              position_range_type: MetaTrader lots | Notional value;
              start / end: "Mon 22:00" (weekday time); both "Sun 0:0", the
                  default, = always active; an unparsable value is refused;
              change_on_interval_end, apply_to_new_positions, disabled: bool;
              tiers [Position Tiers]: "1-1|2-1" (leverage-position, leverage FIRST)
                  or [{"leverage": L, "position": P}] — dicts avoid the order mistake;
                  P = the tier's WIDTH, widths add up;
              force_update: bool — apply to open positions now; not stored;
              priority [Priority]: int, 1 = highest.
            The get_floating_leverage_config shape is accepted too (positionTiers,
            isDisabled, ...); other keys are errors.
        output_path: where to write the .xlsx
        raw: True writes every value as passed (no enum check, alias or coercion;
            empty name allowed) — negative import tests only.
        omit_columns: headers to leave out (any case); needs raw=True. The importer
            wants 14 columns, so expect the WHOLE file to be rejected.
        symbol_groups: None (default) = no SymbolGroups sheet; a list = that sheet as
            exported (one group per row, masks comma-separated); [] = header only =
            every group deleted. Cloud v26.11.6 and newer; non-empty strings unless raw=True.

    Returns {path, ruleCount, rows (as written)[, groups, raw, note, omittedColumns]}.
    """
    output_path = _local_path(output_path)
    _check_target(output_path, overwrite)
    return await _write_fll_rules_file(rules, output_path, raw=raw,
                                       omit_columns=omit_columns,
                                       symbol_groups=symbol_groups)


async def _write_fll_rules_file(
    rules: list[dict[str, Any]],
    output_path: str,
    raw: bool = False,
    omit_columns: list[str] = [],
    symbol_groups: list[Any] | None = None,
) -> str:
    """build_floating_leverage_rules_file without the folder check: for a file of the
    server's own, such as set_floating_leverage_rules' temporary upload file."""
    try:
        import openpyxl
    except ImportError:
        return json.dumps({
            "error": "openpyxl is not installed",
            "fix": "pip install openpyxl (it is a dependency of this server; see pyproject.toml)",
        }, indent=2)

    if not rules:
        return json.dumps({"error": "rules is empty — nothing to write"}, indent=2)

    if symbol_groups is not None:
        if not isinstance(symbol_groups, list):
            return json.dumps({"error": "symbol_groups must be a list of group strings "
                                        "(or None for no SymbolGroups sheet)"}, indent=2)
        if not raw:
            bad = [i for i, g in enumerate(symbol_groups) if not (isinstance(g, str) and g.strip())]
            if bad:
                return json.dumps({
                    "error": f"symbol_groups{bad}: a group is a non-empty string of masks, "
                             "e.g. \"*EURUSD*,*GBPUSD*\" (raw=True writes it anyway)",
                }, indent=2)

    omitted: set[str] = set()
    if omit_columns:
        if not raw:
            return json.dumps({
                "error": "omit_columns needs raw=True — a file without a column is only "
                         "for negative import tests",
            }, indent=2)
        by_name = {c.lower(): c for c in _FLL_COLUMNS}
        unknown = [c for c in omit_columns if str(c).strip().lower() not in by_name]
        if unknown:
            return json.dumps({
                "error": f"omit_columns: unknown column(s) {unknown}",
                "allowed": _FLL_COLUMNS,
            }, indent=2)
        omitted = {by_name[str(c).strip().lower()] for c in omit_columns}
    columns = [c for c in _FLL_COLUMNS if c not in omitted]
    keep = [j for j, c in enumerate(_FLL_COLUMNS) if c not in omitted]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Rules"
    ws.append(columns)

    rendered = []
    for i, r in enumerate(rules):
        try:
            r = _fll_normalize_rule(r, raw=raw)
            if raw:
                row = _fll_raw_row(r, i)
        except (ValueError, IndexError, TypeError) as exc:
            return json.dumps({"error": f"rules[{i}] {exc}"}, indent=2)
        if raw:
            row = [row[j] for j in keep]
            ws.append(row)
            rendered.append(dict(zip(columns, row)))
            continue
        name = r.get("name")
        if not name:
            return json.dumps({"error": f"rules[{i}] has no name"}, indent=2)

        calc = r.get("calculation_type", "Margin multiplier")
        if calc not in _FLL_CALC_TYPES:
            return json.dumps({
                "error": f"rules[{i}] calculation_type {calc!r} is not valid",
                "allowed": list(_FLL_CALC_TYPES),
            }, indent=2)

        rng = r.get("position_range_type", "MetaTrader lots")
        if rng not in _FLL_RANGE_TYPES:
            return json.dumps({
                "error": f"rules[{i}] position_range_type {rng!r} is not valid",
                "allowed": list(_FLL_RANGE_TYPES),
            }, indent=2)

        try:
            tiers = _fll_tiers_to_cell(r.get("tiers", ""))
        except (ValueError, IndexError, TypeError) as exc:
            return json.dumps({"error": f"rules[{i}] tiers: {exc}"}, indent=2)

        row = [
            name,
            r.get("symbols", "*"),
            r.get("groups", "*"),
            r.get("currency", ""),
            calc,
            rng,
            r.get("start", "Sun 0:0"),
            r.get("end", "Sun 0:0"),
            bool(r.get("change_on_interval_end", False)),
            bool(r.get("apply_to_new_positions", False)),
            tiers,
            bool(r.get("force_update", False)),
            bool(r.get("disabled", False)),
            int(r.get("priority", i + 1)),
        ]
        ws.append(row)
        rendered.append(dict(zip(_FLL_COLUMNS, row)))

    if symbol_groups is not None:
        # The export's own shape: sheet "SymbolGroups", A1 "Symbols", one group per row. No
        # sheet at all is a different case: the import keeps the groups.
        gs = wb.create_sheet("SymbolGroups")
        gs.append(["Symbols"])
        for i, g in enumerate(symbol_groups):
            try:
                gs.append([g])
            except (ValueError, TypeError) as exc:
                return json.dumps({"error": f"symbol_groups[{i}] cannot be written: {exc}"}, indent=2)

    _save_book(wb, output_path)
    out = {"path": output_path, "ruleCount": len(rules), "rows": rendered}
    if symbol_groups is not None:
        out["groups"] = list(symbol_groups)
    if raw:
        out["raw"] = True
        out["note"] = "rows written unvalidated - import with import_floating_leverage"
    if omitted:
        out["omittedColumns"] = [c for c in _FLL_COLUMNS if c in omitted]
        out["note"] = (f"rows written unvalidated, {len(columns)} of {len(_FLL_COLUMNS)} "
                       "columns - the importer checks the column count, so expect the "
                       "whole file to be rejected")
    return json.dumps(out, indent=2)


@mcp.tool(title="Floating leverage: export the rules to an Excel file", annotations=_FILE_WRITE)
async def export_floating_leverage(
    component_id: int,
    server_type: str = "Mt5",
    save_to: str = "",
    as_role: str = "full",
    overwrite: bool = False,
) -> str:
    """Export floating leverage rules — returns a signed URL to an .xlsx download.

    Despite the name this does NOT return JSON rules: the Cloud answers with
    {originalFileName, contentType: "XLSX", signedUrl}. Use get_floating_leverage_config
    to read the rules as JSON; use this when you want the round-trippable file, since
    the .xlsx is the only format the /import endpoint accepts.

    Args:
        component_id: platform-dependent, same rule as get_floating_leverage_config —
            Mt4 takes the MT4 **bridge** id (/mt-bridge/<id>/mt4-floating-leverage),
            Mt5 takes the FL **plugin** id (/mt5-floating-leverage/<id>/rule), never
            the MT5 gateway id.
        server_type: "Mt4" or "Mt5" (any casing).
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it;
            a missing folder is created (createdFolder). Do this promptly: the signed
            URL expires in one hour.
        as_role: as in get_floating_leverage_config (a refusal is then returned).

    Returns the export metadata, plus savedTo/savedBytes (or saveError) with save_to.
    Refusals as in get_floating_leverage_config (404 / 403 / 500 = offline).

    Gotchas:
      - "Force Update" is always False in an export. It is not a stored setting but
        an action of the import: True makes the component apply that rule to the
        open positions at once.
      - Start / End are written "Sun 0:0" (weekday h:m); /config reads the same
        values as "0.00:00:00".
      - An Equity rule is exported with empty Symbols, Currency, Position Range Type
        and Apply-to-new cells; the import fills them itself.
      - From Cloud v26.11.6 the file also has a SymbolGroups sheet (A1
        "Symbols", one group per row) and lists the rules by priority.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    try:
        server_type = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)

    body = {"componentId": component_id, "serverType": server_type}
    result = await _fll_read("/api/v1/config/floating-leverage/export", body, as_role)
    if isinstance(result, dict) and "refused" in result:
        return json.dumps(result["refused"], indent=2)
    return json.dumps(await _save_signed_url(result, save_to), indent=2)


@mcp.tool(title="Floating leverage: import rules from an Excel file", annotations=_CLOUD_WRITE)
async def import_floating_leverage(
    component_id: int,
    file_path: str,
    server_type: str = "Mt5",
    as_role: str = "full",
) -> str:
    """Import floating-leverage rules from an .xlsx; they take effect at once.

    A multipart upload to the running bridge / plugin: there is no save or apply step.
    ASK FIRST: show the user what the file adds, changes and deletes, and call only
    after their explicit yes.

    GOTCHAS:
      - It REPLACES the component's whole rule set: every rule the file does not
        carry is deleted - get_faq("fl_import_replaces_rules"). Export first.
      - Before Cloud v26.11.6 a rejected row counts as absent: the rule of that name
        is DELETED with the rest; with no row accepted nothing changes.
      - From v26.11.6 (measured on v26.11.10): any rejected row (rule or group)
        changes nothing; a SymbolGroups sheet replaces the groups (header only = all
        deleted), a file without one keeps them; a Rules sheet with the header only
        deletes every rule. groupsOk / groupsFailed judge the group rows.
      - 200 is not a verdict: a rejected row still answers 200, and metaData reads
        {total: 0, success: 0, failed: 0} when every row was rejected. Read
        rowsFailed, then verify with get_floating_leverage_config.
      - Rules are sent one by one: an error on the way (not a rejected row) can leave
        the earlier ones written.
      - Masks are platform-specific (MT4 "*/X", MT5 "*\\X"); the wrong slash imports
        and never matches. This tool only sees a file and cannot check that, nor a
        mistyped Start / End (stored as "Sun 0:0") — prefer
        set_floating_leverage_rules, which checks both.

    Args:
        component_id: Mt5 -> the FL **plugin** id (UI URL
            /mt5-floating-leverage/<pluginId>/rule); Mt4 -> the MT4 **bridge** id
            (/mt-bridge/<bridgeId>/mt4-floating-leverage). An MT5 gateway id -> 404.
        file_path: the .xlsx (as export_floating_leverage writes it), in the user's folder for files.
        server_type: "Mt4" or "Mt5"
        as_role: "full" (default); "lp" / "me" = the permission-test PATs.

    Returns {httpStatus, ok, body, rowsOk, rowsFailed[, error]}: ok = the request
    succeeded AND every row is Success; rowsFailed = [{row, message[, name]}].
    """
    file_path = _local_path(file_path)
    try:
        server_type = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)

    result = await _post_file(
        "/api/v1/config/floating-leverage/import",
        file_path,
        {"componentId": component_id, "serverType": server_type},
        as_role=as_role,
    )
    return json.dumps(_fll_import_verdict(result), indent=2)


def _fll_import_verdict(result: dict[str, Any]) -> dict[str, Any]:
    """Judge an FL import by its per-row statuses, not by the HTTP code or metaData.

    A rejected row still answers HTTP 200, and `metaData` then reads
    {total: 0, success: 0, failed: 0} — verified on a test stand 2026-09-24 with a zero and a
    negative tier. The only truthful signal is each item's `status`. So `ok` here is
    true only when the request succeeded AND no row was rejected; `rowsFailed` names
    each rejected row with the server's message — and the rule's name when the item
    carries one: a rule the Cloud could not write or could not delete (row 0) has it,
    a row that failed validation has only its number.

    Cloud v26.11.6 and newer adds `symbolGroups{items, metaData}` — one item per row
    of the file's SymbolGroups sheet — judged the same way (groupsOk / groupsFailed).
    """
    body = result.get("body")
    if not isinstance(body, dict):
        return result
    out = dict(result)
    items = body.get("items")
    failed = []
    if isinstance(items, list):
        for it in items:
            if str(it.get("status", "")).lower() == "success":
                continue
            resource = it.get("resource") or {}
            entry = {"row": resource.get("rowNumber"), "message": it.get("message")}
            if resource.get("name"):
                entry["name"] = resource["name"]
            failed.append(entry)
        out.update(rowsOk=len(items) - len(failed), rowsFailed=failed)
    groups = body.get("symbolGroups")
    g_items = groups.get("items") if isinstance(groups, dict) else None
    g_failed = []
    if isinstance(g_items, list):
        for it in g_items:
            if str(it.get("status", "")).lower() == "success":
                continue
            resource = it.get("resource") or {}
            g_failed.append({"row": resource.get("rowNumber"), "message": it.get("message"),
                             "symbols": ",".join(resource.get("symbols") or [])})
        out.update(groupsOk=len(g_items) - len(g_failed), groupsFailed=g_failed)
    if failed or g_failed:
        out["ok"] = False
        out["error"] = (
            f"{len(failed)} rule row(s) and {len(g_failed)} symbol-group row(s) were "
            "REJECTED although the request answered 200 — see rowsFailed / groupsFailed. "
            "From Cloud v26.11.6 a file with any rejected row changes nothing. "
            "On older builds a rejected rule row counts as absent: if any other row was "
            "accepted, the component's rule of that name was deleted with every rule the "
            "file did not carry. Read the configuration back to see what the component "
            "holds now. Do not trust metaData.failed, which can read 0 here."
        )
    return out


@mcp.tool(title="Floating leverage: replace the rules", annotations=_CLOUD_WRITE)
async def set_floating_leverage_rules(
    component_id: int,
    rules: list[dict[str, Any]],
    server_type: str = "Mt5",
    allow_mask_mismatch: bool = False,
    backup_to: str = "",
    save_file_to: str = "",
    verbose: bool = False,
    symbol_groups: list[str] | None = None,
    overwrite: bool = False,
) -> str:
    """Replace a component's floating-leverage rules from rule dicts, in one call.

    Builds the .xlsx, uploads it and reads back what the server stored.

    Gotchas:
      - It takes effect on the running bridge / plugin at once — no save or apply. ASK
        FIRST: show the user the rules before and after, and call only after their
        explicit yes.
      - It REPLACES the whole rule set. To add a rule, read the existing ones with
        get_floating_leverage_config and pass them back with the new one — the
        read-back shape is accepted. A rejected row: from Cloud v26.11.6 nothing
        changes; before it that rule is gone (import.rowsFailed, configAfter).
      - MT4 and MT5 take opposite mask slashes ("*/EURUSD.v" vs "*\\EURUSD.1"). A
        mismatch is refused here: the Cloud would accept it and the rule never fire.
        Equity rules are exempt: the Cloud stores "*/*" for them whatever is sent.
      - An unknown rule key is an error, not silently dropped.

    Args:
        component_id: Mt4 -> the MT4 **bridge** id (/mt-bridge/<bridgeId>/
            mt4-floating-leverage); Mt5 -> the FL **plugin** id
            (/mt5-floating-leverage/<pluginId>/rule). Never the MT5 gateway id.
        rules: rule dicts — keys in build_floating_leverage_rules_file.
        server_type: "Mt4" or "Mt5" (any casing).
        allow_mask_mismatch: True writes masks with the other platform's slash.
        backup_to: path to save the CURRENT rules to before overwriting.
        save_file_to: keep the uploaded .xlsx here (else a temp path the next call
            overwrites) — for an auditable run.
        verbose: True adds the rendered rows and the raw import body;
            False: compact configAfter, import keeps metaData / groupsMetaData.
        symbol_groups: None (default) = no SymbolGroups sheet, so Cloud v26.11.6+ keeps
            the groups; a list replaces them ([] deletes all). Masks get the slash check.

    Returns {backup?, built, import, configAfter} — compare configAfter with what you
    asked for; import.ok is false if any row was rejected.
    """
    backup_to = _local_path(backup_to)
    save_file_to = _local_path(save_file_to)
    _check_target(backup_to, overwrite)
    _check_target(save_file_to, overwrite)
    import tempfile, pathlib

    out: dict[str, Any] = {}

    try:
        server_type = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)

    warnings = _fll_mask_warnings(rules, server_type)
    if isinstance(symbol_groups, list) and symbol_groups:
        # A group is a comma-separated mask list: the same slash rule applies to it.
        warnings += _fll_mask_warnings(
            [{"name": f"symbol_groups[{i}]", "symbols": g} for i, g in enumerate(symbol_groups)],
            server_type)
    if warnings:
        out["maskWarnings"] = warnings
        if not allow_mask_mismatch:
            out["error"] = (
                f"{len(warnings)} rule(s) use the wrong slash for {server_type} and would "
                f"never match. Fix them, or pass allow_mask_mismatch=True to write anyway."
            )
            return json.dumps(out, indent=2)

    if backup_to and save_file_to and (os.path.normcase(os.path.abspath(backup_to))
                                       == os.path.normcase(os.path.abspath(save_file_to))):
        out["error"] = ("backup_to and save_file_to are the same file: the new rules would "
                        "overwrite the backup. Nothing was sent.")
        return json.dumps(out, indent=2)

    if backup_to:
        backup = json.loads(
            await export_floating_leverage(component_id, server_type, save_to=backup_to,
                                    overwrite=overwrite)
        )
        if not verbose:
            backup.pop("signedUrl", None)
        out["backup"] = backup
        if not backup.get("savedTo"):
            # The import replaces the whole rule set: without the copy that was asked for,
            # the old rules could not be put back.
            out["error"] = ("the backup was not taken ("
                            + (backup.get("saveError") or "the export gave no file")
                            + "). No rule was changed.")
            return json.dumps(out, indent=2)

    if save_file_to:
        target = pathlib.Path(save_file_to)
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        target = pathlib.Path(tempfile.gettempdir()) / f"fll_rules_{component_id}.xlsx"

    # The inner writer and the request itself, not the build and import tools: those
    # check the folder for files, and the temporary file lies outside it.
    built = json.loads(await _write_fll_rules_file(
        rules, str(target), symbol_groups=symbol_groups))
    if "error" in built:
        out["built"] = built
        return json.dumps(out, indent=2)
    out["built"] = built if verbose else {"path": built["path"], "ruleCount": built["ruleCount"]}
    if not verbose and "groups" in built:
        out["built"]["groups"] = built["groups"]

    imported = _fll_import_verdict(await _post_file(
        "/api/v1/config/floating-leverage/import",
        str(target),
        {"componentId": component_id, "serverType": server_type},
    ))
    ok_http = 200 <= int(imported.get("httpStatus") or 0) < 300
    if not verbose and ok_http and "rowsOk" in imported:
        # The body echoes every row back; rowsOk / rowsFailed already carry the verdict.
        # The Cloud's own counters stay: they are small, and they can disagree with the
        # rows (all 0 when a row was rejected), which is worth seeing without verbose.
        body = imported.pop("body", None)
        if isinstance(body, dict):
            imported["metaData"] = body.get("metaData")
            groups = body.get("symbolGroups")
            if isinstance(groups, dict):
                imported["groupsMetaData"] = groups.get("metaData")
    out["import"] = imported
    # Read back whenever the request went through, even if rows were rejected, so the
    # caller sees what the component actually holds rather than what was sent.
    if ok_http:
        out["configAfter"] = json.loads(
            await get_floating_leverage_config(component_id, server_type, compact=not verbose)
        )
    return json.dumps(out, indent=2)


_FLL_CONFIG = "/api/v1/config/floating-leverage/config"
# The Cloud makes one plugin call per changed rule or group; an MT4 delete can take minutes.
_FLL_PUT_TIMEOUT = 120.0


def _fll_rule_key(rule: Any) -> str:
    """A rule's identity as the Cloud matches it: the name, ignoring case."""
    return str(rule.get("name", "")).strip().lower() if isinstance(rule, dict) else ""


def _fll_config_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[Any]]:
    """What changed between two /config reads: groups by exact string, rules by name."""
    bg, ag = before.get("symbolGroups") or [], after.get("symbolGroups") or []
    br = {_fll_rule_key(r): r for r in before.get("rules") or []}
    ar = {_fll_rule_key(r): r for r in after.get("rules") or []}
    return {
        "groupsAdded": [g for g in ag if g not in bg],
        "groupsRemoved": [g for g in bg if g not in ag],
        "rulesAdded": [r.get("name") for k, r in ar.items() if k not in br],
        "rulesRemoved": [r.get("name") for k, r in br.items() if k not in ar],
        "rulesChanged": [r.get("name") for k, r in ar.items() if k in br and br[k] != r],
    }


# A rule's fields in the /config read and in the PUT. upsert_rules takes these names and no
# other.
_FLL_RULE_FIELDS = ("name", "symbols", "groups", "currency", "calculationType",
                    "positionRangeType", "start", "end", "changeOnIntervalEnd",
                    "applyToNewPositions", "priority", "isDisabled", "positionTiers")
# What a new rule must carry: the model's required fields, and priority — its minimum is
# 1, so an omitted priority (0) is refused by the Cloud, and no two rules may share one.
_FLL_RULE_NEW_REQUIRED = ("name", "symbols", "groups", "positionTiers", "priority")


def _fll_rule_edit_problems(upsert_rules: list[Any] | None,
                            remove_rules: list[Any] | None) -> list[str]:
    """Refusals of upsert_rules / remove_rules that need no read: an entry that is not an
    object, an unknown key, a missing name, a name given twice or in both lists."""
    problems: list[str] = []
    seen: set[str] = set()
    for i, r in enumerate(upsert_rules or []):
        if not isinstance(r, dict):
            problems.append(f"upsert_rules[{i}] is not an object")
            continue
        unknown = [k for k in r if k not in _FLL_RULE_FIELDS]
        if unknown:
            problems.append(f"upsert_rules[{i}]: unknown key(s) {unknown} - use "
                            f"{list(_FLL_RULE_FIELDS)}")
        key = _fll_rule_key(r)
        if not isinstance(r.get("name"), str) or not key:
            problems.append(f"upsert_rules[{i}] has no name")
        elif key in seen:
            problems.append(f"upsert_rules names {r['name']!r} twice")
        seen.add(key)
    removing = [str(n).strip().lower() for n in remove_rules or []]
    both = sorted({n for n in removing if n in seen})
    if both:
        problems.append(f"both upserted and removed: {both}")
    if any(not n for n in removing):
        problems.append("remove_rules holds an empty name")
    return problems


def _fll_apply_rule_edits(as_read: list[dict[str, Any]], upsert_rules: list[dict[str, Any]],
                          remove_rules: list[Any]) -> tuple[list[Any], dict[str, Any]]:
    """The rules to PUT: the rules as read with upsert_rules merged in by name (letter case
    aside) and remove_rules taken out. A rule not named is the very object read, so it goes
    back unchanged. Raises ValueError (nothing to send) for a remove of a name that is not
    there or a new rule without a field the Cloud requires.

    Returns (rules, plan{updated, unchanged, added, removed[, defaultedFields]}).
    """
    index = {_fll_rule_key(r): i for i, r in enumerate(as_read)}
    problems: list[str] = []
    missing = [n for n in remove_rules if str(n).strip().lower() not in index]
    if missing:
        problems.append(f"remove_rules not in the config: {missing}")
    rules: list[Any] = list(as_read)
    plan: dict[str, Any] = {"updated": [], "unchanged": [], "added": [], "removed": []}
    defaulted: dict[str, list[str]] = {}
    for u in upsert_rules:
        i = index.get(_fll_rule_key(u))
        if i is None:
            lacking = [f for f in _FLL_RULE_NEW_REQUIRED if f not in u]
            if lacking:
                problems.append(f"{u['name']!r} matches no rule, and a new rule needs "
                                f"{lacking} as well")
                continue
            rules.append(dict(u))
            plan["added"].append(u["name"])
            left = [f for f in _FLL_RULE_FIELDS if f not in u]
            if left:
                defaulted[u["name"]] = left
        else:
            old = as_read[i]
            # The name is the key, not a field: the stored spelling stays.
            new = {**old, **{k: v for k, v in u.items() if k != "name"}}
            rules[i] = new
            plan["updated" if new != old else "unchanged"].append(old.get("name"))
    if problems:
        raise ValueError("; ".join(problems))
    drop = {str(n).strip().lower() for n in remove_rules}
    plan["removed"] = [r.get("name") for r in as_read if _fll_rule_key(r) in drop]
    rules = [r for r in rules if _fll_rule_key(r) not in drop]
    if defaulted:
        plan["defaultedFields"] = defaulted
    return rules, plan


def _fll_config_view(read: dict[str, Any], verbose: bool) -> dict[str, Any]:
    """A /config read for a write tool's result: names and groups, or why it failed."""
    if not read.get("ok"):
        return {k: read[k] for k in ("httpStatus", "body", "hint") if k in read}
    body = read.get("body") or {}
    rules = body.get("rules") or []
    view: dict[str, Any] = {"ruleNames": [r.get("name") for r in rules],
                            "symbolGroups": body.get("symbolGroups") or []}
    if verbose:
        view["rules"] = [_fll_compact_rule(r) for r in rules]
    return view


@mcp.tool(title="Floating leverage: set the rules and symbol groups", annotations=_CLOUD_WRITE)
async def set_floating_leverage_config(
    component_id: int,
    server_type: str = "Mt5",
    rules: list[dict[str, Any]] | None = None,
    upsert_rules: list[dict[str, Any]] | None = None,
    remove_rules: list[str] | None = None,
    symbol_groups: list[str] | None = None,
    add_groups: list[str] | None = None,
    remove_groups: list[str] | None = None,
    skip_validation: bool = False,
    raw_body: dict[str, Any] | None = None,
    as_role: str = "full",
    verbose: bool = False,
) -> str:
    """Set all floating-leverage rules AND symbol groups of a bridge or FL plugin.

    One PUT floating-leverage/config, applied at once. ASK FIRST: show the user the rule
    before and after, and call only after their explicit yes. On a Cloud without the
    route nothing changes (the hint in `result`).

    A rule or group missing from the PUT is DELETED, so the tool reads /config first and
    sends back what you leave out. Rules, one way per call (none -> as read):
      - upsert_rules: [{"name", <fields to change>}] matched by name, case ignored; only
        the given fields change ({"name": "X", "priority": 7}). No match -> a new rule:
        needs symbols, groups, positionTiers, priority. Keys: the /config field names.
      - remove_rules: names to delete (case ignored).
      - rules: the whole list.
    Groups: symbol_groups replaces them all; or add_groups / remove_groups (exact strings).
    An unknown key, a missing field, removing what is absent: refused, nothing sent.
    raw_body: NEGATIVE TESTS ONLY, sent verbatim. skip_validation adds
    "__skipValidation": true.

    Two rules with one priority -> 400: the check came with this route (v26.11.6). A group
    is masks joined by commas ("*\\EURUSD*,*\\XAUUSD*"; MT4 "/"); a reordered or re-cased one is a new group.
    Accounts see a group change only after a plugin restart. Last save wins.
    Saved, no margin change: get_faq("fl_rule_no_effect"). Masks: get_faq("fl_rule_masks").

    Args:
        component_id: Mt4 -> the bridge id; Mt5 -> the FL plugin id
            (get_floating_leverage_plugins). Never the MT5 gateway id, whatever
            the server type.
        server_type: "Mt4" or "Mt5".
        as_role: PAT for the PUT ("full", "lp", "me"); reads use full.
        verbose: full rules in before / after and sent.

    Returns {sent, result{httpStatus, ok, body?}, before, after, diff}; sent.ruleChanges
    with upsert / remove. 200 + empty body = accepted, even with no change; 4xx bodies
    are returned. httpStatus null = no answer in 120 s: do NOT repeat, read /config.
    Delivery shows only in the plugin journal.
    """
    try:
        stype = _fll_server_type(server_type)
    except ValueError as exc:
        return json.dumps({"error": str(exc)}, indent=2)
    _get_headers(as_role)  # an unknown role raises here, before anything is sent
    ident = {"componentId": component_id, "serverType": stype}
    edits = upsert_rules is not None or remove_rules is not None
    lists = (rules, upsert_rules, remove_rules, symbol_groups, add_groups, remove_groups)
    if raw_body is not None and (any(x is not None for x in lists) or skip_validation):
        return json.dumps({"error": "raw_body is sent verbatim - do not pass rules, "
                                    "upsert_rules, remove_rules, symbol_groups, add_groups, "
                                    "remove_groups or skip_validation with it. Nothing was "
                                    "sent."}, indent=2)
    if rules is not None and edits:
        return json.dumps({"error": "rules replaces every rule - do not combine it with "
                                    "upsert_rules / remove_rules. Nothing was sent."}, indent=2)
    if symbol_groups is not None and (add_groups or remove_groups):
        return json.dumps({"error": "symbol_groups replaces every group - do not combine it "
                                    "with add_groups / remove_groups. Nothing was sent."}, indent=2)
    problems = _fll_rule_edit_problems(upsert_rules, remove_rules)
    if problems:
        return json.dumps({"error": "nothing was sent: " + "; ".join(problems)}, indent=2)

    before = await _post_status(_FLL_CONFIG, ident)
    if raw_body is not None:
        body = raw_body
    else:
        if not before["ok"]:
            return json.dumps({"error": "could not read the configuration first - nothing "
                                        "was sent", "before": _fll_config_view(before, False)},
                              indent=2)
        current = before.get("body") or {}
        as_read = list(current.get("symbolGroups") or [])
        if symbol_groups is not None:
            groups = list(symbol_groups)
        else:
            missing = [g for g in remove_groups or [] if g not in as_read]
            present = [g for g in add_groups or [] if g in as_read]
            if missing or present:
                return json.dumps({"error": "nothing was sent: "
                                   + (f"remove_groups not in the config: {missing}. " if missing else "")
                                   + (f"add_groups already in it: {present}." if present else ""),
                                   "groupsAsRead": as_read}, indent=2)
            groups = [g for g in as_read if g not in (remove_groups or [])] + list(add_groups or [])
        rules_read = list(current.get("rules") or [])
        if edits:
            try:
                kept_rules, rule_plan = _fll_apply_rule_edits(
                    rules_read, upsert_rules or [], remove_rules or [])
            except ValueError as exc:
                return json.dumps({"error": f"nothing was sent: {exc}",
                                   "ruleNamesAsRead": [r.get("name") for r in rules_read
                                                       if isinstance(r, dict)]}, indent=2)
        else:
            kept_rules = rules_read if rules is None else rules
        body = {**ident, "rules": kept_rules, "symbolGroups": groups}
        if skip_validation:
            body["__skipValidation"] = True

    try:
        result = await _put_status(_FLL_CONFIG, body, as_role=as_role, timeout=_FLL_PUT_TIMEOUT)
    except httpx.TransportError as exc:
        result = {"ok": False, "httpStatus": None,
                  "error": f"no answer from the Cloud ({type(exc).__name__}): it may still be "
                           "applying this write - do NOT repeat it; read "
                           "get_floating_leverage_config"}
    after = await _post_status(_FLL_CONFIG, ident)

    if raw_body is not None or verbose:
        sent: Any = body
    else:
        sent = {**ident, "ruleNames": [r.get("name") if isinstance(r, dict) else r
                                       for r in body["rules"]],
                "symbolGroups": body["symbolGroups"]}
        if skip_validation:
            sent["__skipValidation"] = True
    if edits:
        sent = {**sent, "ruleChanges": rule_plan}
    out: dict[str, Any] = {"sent": sent, "result": result,
                           "before": _fll_config_view(before, verbose),
                           "after": _fll_config_view(after, verbose)}
    if raw_body is not None:
        out["raw"] = True
    if before.get("ok") and after.get("ok"):
        out["diff"] = _fll_config_diff(before.get("body") or {}, after.get("body") or {})
    return json.dumps(out, indent=2)


# ===========================================================================
# MT5 Coverage Plugin Tools
# ===========================================================================

# A plugin's connection token never leaves this server in a tool result: it is masked, and
# save_token_to writes it to a local file for whoever installs the plugin on the MT5 server.

def _coverage_mask_tokens(plugins: list[Any]) -> int:
    """Mask the token of each plugin dict in place; return how many were masked."""
    masked = 0
    for plugin in plugins:
        if isinstance(plugin, dict) and plugin.get("token"):
            plugin["token"] = "***"
            masked += 1
    return masked


def _coverage_save_token(plugin: dict[str, Any], save_token_to: str) -> dict[str, Any]:
    """Write a plugin's connection parameters to a local JSON file.

    Returns {tokenSavedTo}, or {tokenSaveError} when the file cannot be written.
    """
    params = {k: plugin.get(k) for k in ("coveragePluginId", "name", "senderId", "token")}
    try:
        _write_secret_json(save_token_to, params)
    except OSError as exc:
        return {"tokenSaveError": f"{exc}. The token is not lost: call get_coverage_plugins("
                                  f"coverage_plugin_id={plugin.get('coveragePluginId')}, save_token_to=...)."}
    return {"tokenSavedTo": save_token_to}


def _coverage_failure(result: dict[str, Any]) -> dict[str, Any]:
    """A failed configuration call, with a hint when the cause is an offline plugin.

    The Cloud holds no copy of a plugin's configuration: it asks the plugin, and when the
    plugin is not connected it answers 404 "Unable to get coverage plugin configuration
    for id N" — the same status as an unknown id.
    """
    body = result.get("body")
    detail = body.get("detail") if isinstance(body, dict) else body
    if result.get("httpStatus") == 404 and "Unable to get coverage plugin configuration" in str(detail):
        result["hint"] = (
            "The plugin is registered but not connected to the Cloud (isOnline false in "
            "get_coverage_plugins). Its configuration lives in the plugin on the MT5 server, "
            "so it can be read or written only while the plugin is online."
        )
    return result


def _coverage_unknown_id_hint(result: dict[str, Any], what: str) -> dict[str, Any]:
    """Name the likely cause of a bare 500 from register / link / unlink.

    For a plugin or gateway id that is not one of the client's, the Cloud answers 500 with
    only {status, traceId} — no message (seen on a test stand, 2026-10-08).
    """
    if result.get("httpStatus") == 500:
        result["hint"] = (
            f"The Cloud answers 500 without a message when {what} is not one of this client's. "
            "Check the ids with get_coverage_plugins / get_bridges before repeating the call."
        )
    return result


async def _coverage_configuration(coverage_plugin_id: int) -> dict[str, Any]:
    """{httpStatus, ok, body} of coverage/configuration/details; a failure carries its hint."""
    result = await _post_status("/api/v1/config/coverage/configuration/details",
                                {"coveragePluginId": coverage_plugin_id})
    return result if result["ok"] else _coverage_failure(result)


@mcp.tool(title="Coverage plugin: list the plugins, or save one's token to a file",
          annotations=_FILE_WRITE)
async def get_coverage_plugins(
    coverage_plugin_id: int | None = None,
    save_token_to: str = "",
    overwrite: bool = False,
) -> str:
    """List the MT5 Coverage plugins of the PAT's client, or one of them.

    Each plugin's connection token comes back as `***` (`maskedTokens` says how many). To
    hand it to whoever installs the plugin, pass save_token_to.

    Args:
        coverage_plugin_id: one plugin (POST coverage/details); omit for all of them
            (POST coverage/all). An unknown id is an empty `items`, not a 404.
        save_token_to: local path; needs coverage_plugin_id. Writes {coveragePluginId,
            name, senderId, token} there as JSON — senderId and token are the SenderId
            and Token parameters of MT5Coverage.dll on the MT5 server. The file holds a
            secret: keep it out of repositories and delete it once used.

    Returns {metaData, items[{coveragePluginId, name, senderId, isOnline, token,
    gatewayId, coverageAccountConfigured, version, isLpAccountMappingSupported}],
    maskedTokens[, tokenSavedTo | tokenSaveError]}.
      - isOnline: the plugin on the MT5 server is connected to the Cloud. The
        configuration tools (get/set_coverage_configuration, export/import) work only
        then.
      - gatewayId: the linked MT5 gateway (link_coverage_plugin); null = not linked.
      - coverageAccountConfigured: the plugin has its `groups` set.
      - version: the plugin build, null while offline. isLpAccountMappingSupported:
        true from build 26.2.55.

    Every coverage tool needs the permission Mt5CoveragePluginSetup.
    """
    save_token_to = _local_path(save_token_to)
    _check_target(save_token_to, overwrite)
    if save_token_to and coverage_plugin_id is None:
        return json.dumps({"error": "save_token_to needs coverage_plugin_id: one file holds "
                                    "one plugin's token."}, indent=2)
    if coverage_plugin_id is None:
        result = await _post("/api/v1/config/coverage/all", {})
    else:
        result = await _post("/api/v1/config/coverage/details",
                             {"coveragePluginId": coverage_plugin_id})
    items = result.get("items") or []
    if save_token_to:
        if not items:
            return json.dumps({"error": f"Coverage plugin {coverage_plugin_id} not found for this "
                                        "PAT's client — no file written."}, indent=2)
        result.update(_coverage_save_token(items[0], save_token_to))
    result["maskedTokens"] = _coverage_mask_tokens(items)
    return json.dumps(result, indent=2)


@mcp.tool(title="Coverage plugin: register a new plugin", annotations=_CLOUD_WRITE)
async def register_coverage_plugin(
    name: str,
    gateway_id: int | None = None,
    save_token_to: str = "",
    overwrite: bool = False,
) -> str:
    """Register a new MT5 Coverage plugin. Writes to the Cloud.

    Endpoint: POST coverage.

    Gotchas:
      - Not idempotent: every call creates another plugin, and the Cloud accepts a
        duplicate name. If a call timed out, check get_coverage_plugins before
        repeating it.
      - Registration only issues the plugin's identity. A person still installs
        MT5Coverage.dll on the MT5 server and enters SenderId and Token there; until
        then the plugin is offline and has no configuration.
      - The token is masked in the result (`***`). Pass save_token_to to get it as a
        local file; get_coverage_plugins(coverage_plugin_id, save_token_to) does the
        same later.
      - The plugin also needs ConfigurationServerHost and ConfigurationServerPort. No
        API returns them: they are on the plugin's configuration-instructions
        page in the portal.

    Args:
        name: plugin name, up to 256 characters.
        gateway_id: optional MT5 gateway to link at once (get_bridges, field `id`).
            An id that is not this client's answers 500 with no message, and nothing
            is created.
        save_token_to: local path for {coveragePluginId, name, senderId, token} as
            JSON. Its folder must exist — checked before anything is sent. The file
            holds a secret: keep it out of repositories and delete it once used.

    Returns {httpStatus, ok, body{coveragePluginId, name, senderId, token: "***",
    gatewayId}, maskedTokens[, tokenSavedTo | tokenSaveError]}; gatewayId 0 = not
    linked. A refusal is returned (ok false, body = the Cloud's error), not raised.
    """
    save_token_to = _local_path(save_token_to)
    _check_target(save_token_to, overwrite)
    if save_token_to and not os.path.isdir(os.path.dirname(os.path.abspath(save_token_to))):
        return json.dumps({"error": f"The folder of save_token_to does not exist: {save_token_to}. "
                                    "Nothing was sent."}, indent=2)
    body: dict[str, Any] = {"name": name}
    if gateway_id is not None:
        body["gatewayId"] = gateway_id
    result = await _post_status("/api/v1/config/coverage", body)
    if gateway_id is not None:
        _coverage_unknown_id_hint(result, "gateway_id")
    plugin = result.get("body")
    if result["ok"] and isinstance(plugin, dict):
        if save_token_to:
            result.update(_coverage_save_token(plugin, save_token_to))
        result["maskedTokens"] = _coverage_mask_tokens([plugin])
    return json.dumps(result, indent=2)


@mcp.tool(title="Coverage plugin: unregister (delete) a plugin", annotations=_CLOUD_WRITE)
async def unregister_coverage_plugin(coverage_plugin_id: int) -> str:
    """Unregister (delete) an MT5 Coverage plugin. Writes to the Cloud.

    Endpoint: DELETE coverage.

    ASK FIRST: name the plugin to the user, and call only after their explicit yes.

    Permanent: the plugin's senderId and token go with it, and registering again issues
    new ones, so the plugin on the MT5 server would have to be set up anew.

    The Cloud answers 202 for an id it does not have — it deletes nothing and says
    nothing. So this tool reads the plugin first (coverage/details) and sends the
    DELETE only when it exists.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.

    Returns {httpStatus, ok, plugin{coveragePluginId, name, gatewayId, isOnline}}:
    202 = deleted, `plugin` is what was deleted. For an id the PAT's client does not
    have: {ok: false, error}, and no DELETE is sent. A refusal is returned (ok false,
    body = the Cloud's error), not raised.
    """
    found = await _post("/api/v1/config/coverage/details", {"coveragePluginId": coverage_plugin_id})
    items = found.get("items") or []
    if not items:
        return json.dumps({"ok": False, "error": f"Coverage plugin {coverage_plugin_id} not found for "
                                                 "this PAT's client — nothing was deleted."}, indent=2)
    result = await _delete_status("/api/v1/config/coverage", {"coveragePluginId": coverage_plugin_id})
    result["plugin"] = {k: items[0].get(k) for k in ("coveragePluginId", "name", "gatewayId", "isOnline")}
    return json.dumps(result, indent=2)


@mcp.tool(title="Coverage plugin: link a plugin to an MT5 gateway", annotations=_CLOUD_WRITE)
async def link_coverage_plugin(coverage_plugin_id: int, gateway_id: int) -> str:
    """Link an MT5 Coverage plugin to an MT5 gateway. Writes to the Cloud.

    Endpoint: POST coverage/link.

    A plugin has one gateway: linking an already linked plugin replaces the link.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.
        gateway_id: from get_bridges, field `id` — take an MT5 gateway: the id of an MT4
            bridge is not refused.

    Returns {httpStatus, ok[, body, hint]}: 202 with an empty body = linked; verify
    with get_coverage_plugins (`gatewayId`). A plugin or gateway id that is not this
    client's answers 500 with no message — returned with a hint (ok false), not raised.
    """
    result = await _post_status("/api/v1/config/coverage/link",
                                {"coveragePluginId": coverage_plugin_id, "gatewayId": gateway_id})
    return json.dumps(_coverage_unknown_id_hint(result, "coverage_plugin_id or gateway_id"), indent=2)


@mcp.tool(title="Coverage plugin: unlink a plugin from its MT5 gateway", annotations=_CLOUD_WRITE)
async def unlink_coverage_plugin(coverage_plugin_id: int) -> str:
    """Unlink an MT5 Coverage plugin from its MT5 gateway. Writes to the Cloud.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: DELETE coverage/unlink.

    The plugin stays registered and keeps its token and configuration; only its
    `gatewayId` is cleared. Unlinking a plugin that has no gateway is a 202 as well.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.

    Returns {httpStatus, ok[, body, hint]}: 202 with an empty body = unlinked; verify
    with get_coverage_plugins (`gatewayId: null`). A plugin id that is not this
    client's answers 500 with no message — returned with a hint (ok false), not raised.
    """
    result = await _delete_status("/api/v1/config/coverage/unlink",
                                  {"coveragePluginId": coverage_plugin_id})
    return json.dumps(_coverage_unknown_id_hint(result, "coverage_plugin_id"), indent=2)


# Mt5CoverageConfigurationModel, as the Cloud names its fields on the wire.
_COVERAGE_CONFIG_LISTS = ("symbolMappings", "exposureHedgingRules", "liquidityProviderMappings")
_COVERAGE_CONFIG_KEYS = _COVERAGE_CONFIG_LISTS + (
    "aBookCoverageAccount", "bBookCoverageAccount", "dealerLogin", "autoHedgingLogin",
    "groups", "manualHedgingGroups", "bBookSameSide", "doNotUseApiData",
    "delayedHedgingLogin", "delayedHedgingRules",
)


@mcp.tool(title="Coverage plugin: read the configuration", annotations=_READ_ONLY)
async def get_coverage_configuration(coverage_plugin_id: int) -> str:
    """Read an MT5 Coverage plugin's configuration.

    Endpoint: POST coverage/configuration/details.

    The Cloud keeps no copy: it asks the plugin on the MT5 server. An offline plugin
    (isOnline false in get_coverage_plugins) is a 404 "Unable to get coverage plugin
    configuration" — returned with a hint, not raised.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.

    Returns the configuration:
      - aBookCoverageAccount, bBookCoverageAccount: MT5 logins that mirror the open
        positions of the A-book / B-book trading accounts.
      - dealerLogin: coverage orders are placed on behalf of this login.
      - autoHedgingLogin: moves open trades from the B-book coverage account to the
        A-book one.
      - groups, manualHedgingGroups: MT5 group masks.
      - bBookSameSide, doNotUseApiData: booleans.
      - delayedHedgingLogin; delayedHedgingRules: a string "min-max:group,'login'|...".
      - symbolMappings[{symbolFrom, symbolTo}].
      - exposureHedgingRules[{symbol, hedgingLotIncrement, maxUnhedgedExposureLots,
        hedgingMultiplier}]: the two lot fields are lots x 100,000,000
        (1 lot = 100000000; the portal shows them divided).
      - liquidityProviderMappings[{account, liquidityProviderIds[]}]: only on plugins
        with isLpAccountMappingSupported.
    On a failure: {httpStatus, ok: false, body[, hint]}.
    """
    result = await _coverage_configuration(coverage_plugin_id)
    return json.dumps(result.get("body") if result["ok"] else result, indent=2)


@mcp.tool(title="Coverage plugin: change the configuration", annotations=_CLOUD_WRITE)
async def set_coverage_configuration(
    coverage_plugin_id: int,
    changes: dict[str, Any],
) -> str:
    """Change an MT5 Coverage plugin's configuration. Writes to the plugin.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: POST coverage/configuration.

    Gotchas:
      - The Cloud's endpoint REPLACES the whole configuration: a field left out is
        cleared, a list left out is emptied. So this tool READ-MODIFY-WRITES: it reads
        the current configuration and sends it back with only the keys of `changes`
        replaced.
      - A list key (symbolMappings, exposureHedgingRules, liquidityProviderMappings)
        is replaced as a whole: to add a row, pass the existing rows plus the new one.
      - It takes effect at once — there is no save/apply step.
      - The plugin must be online; for an offline one nothing is sent.
      - The Cloud drops liquidityProviderMappings silently when the plugin is older
        than 26.2.55 (isLpAccountMappingSupported false).
      - Lot fields are lots x 100,000,000 (1 lot = 100000000).

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.
        changes: keys of get_coverage_configuration with their new values, e.g.
            {"groups": "real\\*", "dealerLogin": 1005}. null clears an optional field
            (dealerLogin, autoHedgingLogin, manualHedgingGroups, delayedHedgingLogin,
            delayedHedgingRules). An unknown key is an error, not silently dropped.
            The Cloud requires a non-empty `groups`, and unique symbols / accounts
            within each list.

    Returns {httpStatus, ok, body, changed}: body = the configuration the plugin now
    holds, changed = the keys whose value differs from before. A refusal is returned
    (ok false, body = the Cloud's error), not raised.
    """
    unknown = sorted(set(changes) - set(_COVERAGE_CONFIG_KEYS))
    if unknown or not changes:
        return json.dumps({"error": (f"Unknown configuration key(s): {unknown}. " if unknown else
                                     "`changes` is empty. ")
                           + f"Known keys: {list(_COVERAGE_CONFIG_KEYS)}. Nothing was sent."}, indent=2)

    current = await _coverage_configuration(coverage_plugin_id)
    before = current.get("body")
    if not current["ok"] or not isinstance(before, dict):
        return json.dumps(dict(current, ok=False, error="The current configuration could not be "
                               "read, so nothing was sent."), indent=2)

    configuration = {k: before.get(k) for k in _COVERAGE_CONFIG_KEYS} | changes
    for key in _COVERAGE_CONFIG_LISTS:
        # The Cloud's validation walks every list, so a null one must go as empty.
        configuration[key] = configuration[key] or []
    result = await _post_status("/api/v1/config/coverage/configuration",
                                {"coveragePluginId": coverage_plugin_id, "configuration": configuration})
    result["changed"] = sorted(k for k, v in changes.items() if v != before.get(k))
    return json.dumps(result, indent=2)


@mcp.tool(title="Coverage plugin: export the settings to an Excel file", annotations=_FILE_WRITE)
async def export_coverage_settings(
    coverage_plugin_id: int,
    save_to: str = "",
    overwrite: bool = False,
) -> str:
    """Export an MT5 Coverage plugin's settings to .xlsx.

    Endpoint: POST coverage/settings/export.

    Returns a signed URL, not the settings: {originalFileName, contentType: "XLSX",
    signedUrl}. For JSON use get_coverage_configuration; use this for a backup, or for
    the file import_coverage_settings takes.

    The plugin must be online (isOnline in get_coverage_plugins); an offline one is a
    404, returned with a hint. Each export leaves a line in the Cloud's client action
    log.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
            Do it in the same call: the signed URL is temporary.

    Returns the export metadata, plus savedTo/savedBytes (or saveError) when save_to is
    given. On a failure: {httpStatus, ok: false, body[, hint]}.

    Sheets: "Coverage Accounts" (one data row), "Liquidity Provider Mappings" (only
    when the plugin supports it), "Symbol Mappings", "Exposure Hedging Rules",
    "Delayed Hedging Rules". The lot columns hold lots x 100,000,000.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    result = await _post_status("/api/v1/config/coverage/settings/export",
                                {"coveragePluginId": coverage_plugin_id})
    if not result["ok"]:
        return json.dumps(_coverage_failure(result), indent=2)
    return json.dumps(await _save_signed_url(result.get("body"), save_to), indent=2)


@mcp.tool(title="Coverage plugin: import settings from an Excel file", annotations=_CLOUD_WRITE)
async def import_coverage_settings(
    coverage_plugin_id: int,
    file_path: str,
) -> str:
    """Import an MT5 Coverage plugin's settings from an .xlsx; writes to the plugin.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    A multipart upload.

    GOTCHAS:
      - It REPLACES the whole configuration with the file's content — accounts, groups
        and every list. Export first (export_coverage_settings) to keep a backup.
      - 200 is not a verdict: a rejected file still answers 200, with the reason in an
        item of status "Failed". Read `ok` / `failed` here, then verify with
        get_coverage_configuration.
      - All or nothing: the Cloud stops at the first bad row and writes nothing.
      - The plugin must be online; an offline one answers 200 with a Failed item.
      - It takes effect at once — there is no save/apply step.

    The file is what export_coverage_settings produces. Every sheet must be there with
    its exact column count: "Coverage Accounts" (row 2: A-Book and B-Book account,
    Dealer Login, Auto Hedging Login, Groups, Manual Hedging Groups, B-Book Same Side,
    Do Not Use Api Data, Delayed Hedging Login), "Symbol Mappings" (2 columns),
    "Exposure Hedging Rules" (4), "Delayed Hedging Rules" (4), and "Liquidity Provider
    Mappings" (2) when the plugin supports it.

    Args:
        coverage_plugin_id: from get_coverage_plugins, field `coveragePluginId`.
        file_path: the .xlsx: a file name or a full path in the user's folder for files.

    Returns {httpStatus, ok, body, failed[{row, message}]}: ok = the request succeeded
    AND no item is Failed.
    """
    file_path = _local_path(file_path)
    result = await _post_file("/api/v1/config/coverage/settings/import", file_path,
                              {"coveragePluginId": coverage_plugin_id})
    return json.dumps(_coverage_import_verdict(result), indent=2)


def _coverage_import_verdict(result: dict[str, Any]) -> dict[str, Any]:
    """Judge a coverage import by its items' statuses, not by the HTTP code.

    The Cloud answers 200 for a file it rejected: a missing sheet, a bad cell or an offline
    plugin is one item of status "Failed". `ok` is true only when the request succeeded and
    no item failed.
    """
    body = result.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return result
    failed = [
        {"row": (it.get("resource") or {}).get("importedRowId"), "message": it.get("message")}
        for it in items
        if str(it.get("status", "")).lower() != "success"
    ]
    out = dict(result, failed=failed)
    if failed:
        out["ok"] = False
        out["error"] = ("The import was REJECTED although the request answered 200 — see "
                        "`failed`, then read the configuration back to see what the plugin holds.")
    return out


# ===========================================================================
# FIX Session Tools
# ===========================================================================

_FIX_SESSION = "/api/v1/config/fix-session"
# The Cloud refuses a skip above this.
_MAX_SKIP = 9999


async def _every_row(path: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every row of a skip/take list, read 1 000 at a time, and the last page's answer.

    The Cloud's FIX lists filter by sender ids only, so a tool that filters by a FIX
    server's internal id reads the whole list and filters it itself.
    """
    every: list[dict[str, Any]] = []
    result: dict[str, Any] = {}
    offset = 0
    while offset <= _MAX_SKIP:
        result = await _post(path, {"skip": offset, "take": 1000})
        page = [r for r in (result.get("items") or []) if isinstance(r, dict)]
        every += page
        offset += len(page)
        if len(page) < 1000:
            break
    return every, result


async def _fix_server_id_hint(fix_server_id: int) -> str:
    """Why the Cloud found no FIX server `fix_server_id`, read from the PAT's own list.

    Its 404 "FIX server with id=N not found" names the id, not the reason: a sender id
    passed for the internal one, or an id no FIX server of this PAT has.
    """
    try:
        rows, _ = await _every_row(_FIX_SESSION + "/taker")
    except Exception:  # noqa: BLE001 - the hint must never hide the Cloud's own error
        return "fix_server_id is the internal id - takerId of get_fix_sessions_by_taker"
    servers = {str(r.get("takerId")): str(r.get("takerSenderId")) for r in rows}
    for internal, sender in servers.items():
        if sender == str(fix_server_id):
            return (f"{fix_server_id} is the sender id of FIX server {internal}; pass "
                    f"its internal id: fix_server_id={internal}")
    if not servers:
        return ("this PAT sees no FIX server with sessions: get_faq(\"empty_list\") says "
                "why and what the user does")
    return (f"no FIX server this PAT sees has the id {fix_server_id}; the internal ids "
            f"(takerId) of those with sessions: {', '.join(sorted(servers, key=str))}")


@mcp.tool(title="FIX sessions: list the sessions of the FIX servers", annotations=_READ_ONLY)
async def get_fix_sessions_by_taker(
    fix_server_id: int | None = None,
    skip: int = 0,
    take: int = 100,
) -> str:
    """List the taker-side FIX sessions of the client's FIX servers.

    The source of the two ids the FIX-session tools take (POST fix-session/taker).

    Each row has:
      - takerId       -> the FIX server's INTERNAL id (a short number). Pass this as
                         `fix_server_id` to every FIX-session tool.
      - takerSenderId -> the FIX server's component (sender) id (a ten-digit number).
                         NOT accepted as fix_server_id: 404 "FIX server not found".
      - senderCompId / fixSessionName -> the session, e.g. "Alice_7001_t" (trade) /
                         "Alice_7001_q" (quote). Pass it as `sender_comp_id`.
      - fixSessionType -> QuoteSession | TradeSession | StpSession.
    targetCompId, remoteHost and remotePort are always empty here. The session SET
    id the session-set tools need is not in these rows: get_fix_session_details.

    Args:
        fix_server_id: keep only the sessions of this FIX server (its takerId). The
            Cloud's own filter takes sender ids and ignores this one, so the tool
            reads every page and filters here.
        skip: Pagination offset (default 0).
        take: Page size, 1..1000 (default 100). The API refuses a request without it.

    Returns {items[], metaData{total, hasMore}, refs{takers[]}[, hint]}. hasMore is
    computed here: the Cloud answers false below 1 000 rows. With fix_server_id and no match:
    fixServerIdsSeen lists the takerIds this PAT does see. The sessions of a backup
    FIX server are not listed. An empty list, or a FIX server missing from it: the
    PAT's role reaches only the FIX servers chosen for it - get_faq("empty_list").
    """
    take = min(max(take, 1), 1000)
    path = _FIX_SESSION + "/taker"
    if fix_server_id is None:
        result = _true_has_more(await _post(path, {"skip": skip, "take": take}), skip)
        return json.dumps(_hint_if_empty(result, "empty_list", skip), indent=2)

    # The query has no field for the internal id (only `servers`: sender ids), and an
    # unknown field is ignored without an error — a `fixServerId` sent here returned
    # every session of the client.
    every, result = await _every_row(path)
    rows = [r for r in every if str(r.get("takerId")) == str(fix_server_id)]
    senders = {str(r.get("takerSenderId")) for r in rows}
    refs = result.get("refs")
    if isinstance(refs, dict) and isinstance(refs.get("takers"), list):
        refs["takers"] = [t for t in refs["takers"]
                          if isinstance(t, dict) and str(t.get("componentId")) in senders]
    out: dict[str, Any] = {
        **result,
        "items": rows[skip:skip + take],
        "metaData": {"total": len(rows), "hasMore": skip + take < len(rows)},
    }
    if not rows:
        out["fixServerIdsSeen"] = sorted({r.get("takerId") for r in every}, key=str)
    return json.dumps(_hint_if_empty(out, "empty_list", skip), indent=2)


@mcp.tool(title="FIX sessions: list the sessions of one FIX server", annotations=_READ_ONLY)
async def get_fix_session_details(
    fix_server_id: int,
    include_status: bool = False,
    skip: int = 0,
    take: int = 100,
) -> str:
    """List the FIX sessions of ONE FIX server with their set id, account and state.

    Endpoint: POST fix-session/details.

    Each row has:
      - fixSessionId -> the id of the session SET the session belongs to (a quote and
                        a trade session of one taker share it). Pass it as
                        `fix_session_set_id` to the session-set tools.
      - senderCompId, fixSessionType, accountId, isEnabled, fixSpecs.
      - status -> see include_status. lastUpdatedTime stays null.

    Args:
        fix_server_id: the FIX server's INTERNAL id — `takerId` of
            get_fix_sessions_by_taker. The sender id -> 404.
        include_status: False (default) -> status is "Unknown" on every row. True ->
            "Connected" when the session sent a heartbeat within the last minute,
            else "Disconnected". Slower on a server with many sessions.
        skip, take: page; take 1..1000.

    Returns {items[], metaData{total, hasMore}}; hasMore is computed here (the Cloud
    always answers false). takerId / takerSenderId read 0 in these rows — the Cloud
    does not fill them. The API has no filter by session, and its connectionStatuses
    filter is ignored: filter the rows yourself.
    404 "FIX server with id=N not found" = unknown id, or another client's. The error's
    hint then says which, from the PAT's own list: the FIX server whose sender id N is,
    or the internal ids it sees.

    (Until 2026-10-09 this tool took `fix_session_id` and sent a field the API does
    not have: every call answered 400.)
    """
    body = {"fixServerId": fix_server_id, "includeStatus": include_status,
            "skip": skip, "take": min(max(take, 1), 1000)}
    try:
        result = await _post(_FIX_SESSION + "/details", body,
                             timeout=90.0 if include_status else 30.0)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        raise httpx.HTTPStatusError(
            f"{exc} | hint: {await _fix_server_id_hint(fix_server_id)}",
            request=exc.request, response=exc.response) from None
    return json.dumps(_true_has_more(result, skip), indent=2)


def _mask_session_passwords(result: Any) -> int:
    """Replace the value of every password parameter with "***", in place.

    A password parameter is one typed `Password` or named like one. Returns how many
    values were masked.
    """
    masked = 0
    items = result.get("items") if isinstance(result, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get("value") in (None, ""):
            continue
        if str(item.get("type")) == "Password" or "password" in str(item.get("name", "")).lower():
            item["value"] = "***"
            masked += 1
    return masked


@mcp.tool(title="FIX sessions: read a session's parameters", annotations=_READ_ONLY)
async def get_fix_session_parameters(
    fix_server_id: int,
    sender_comp_id: str,
) -> str:
    """Read all parameters of a FIX-SERVER (taker-side) session from the server.

    Endpoint: POST fix-session/parameter/all.

    FIX-SERVER (taker) sessions are the client sessions hosted on a FixServer
    component (type "FixServer" in get_report_components). Discover the two
    identifiers with get_fix_sessions_by_taker:
      - fix_server_id: the FixServer INTERNAL id (the item's `takerId`, a short number). NOT the
        componentId (a ten-digit number -> 404 "FIX server not found").
      - sender_comp_id: the session's SenderCompId, e.g. "Alice_7001_t" (trade)
        or "Alice_7001_q" (quote).

    (LP-CONNECTOR / maker session parameters are NOT available: no granular PAT API
    exists. Say so; don't substitute this tool, which 404s on an LP component id.
    export_lp_session_parameters reads them, update_lp_session_parameters changes them.)

    Returns {"items": [{name, type, value, isKnownParameter}, ...][, maskedSecrets]}.
    isKnownParameter = the parameter belongs to the session set's profile (BidMarkup,
    PriceBands, ...): change it with the session-set tools, not directly. A set's custom
    parameters (`defaults.customParameters` of get_fix_session_set_configuration) read
    false here. The value of a password parameter is returned as "***" and counted in
    maskedSecrets. Values are as the FIX server stores them: a volume is scaled by
    100 000 000 (1 lot = "100000000"), and a list "QA*:50|25" = 50 for the groups QA*,
    25 for the rest.
    404 = unknown server or session; 403 "No access" = a server outside the PAT's
    role, or another client's.
    """
    body = {"FixServerId": fix_server_id, "SenderCompId": sender_comp_id}
    result = await _post(_FIX_SESSION + "/parameter/all", body)
    masked = _mask_session_passwords(result)
    if masked:
        result["maskedSecrets"] = masked
    return json.dumps(result, indent=2)


# The types of the Cloud's ParameterType this tool sends. Left out: UnknownType (what an
# omitted type becomes), CustomType (a UI-only marker) and the three of
# _FIX_PARAM_TYPES_NOT_READ_BACK.
_FIX_PARAM_TYPES = ("String", "Boolean", "Double", "Integer", "Password")
# Types the Cloud does not read back with a session's parameters. Never sent from here.
_FIX_PARAM_TYPES_NOT_READ_BACK = ("NullableDouble", "NullableInteger", "Decimal")


async def _read_session_parameters(
        fix_server_id: int, sender_comp_id: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """The session's parameters before a direct write: (parameters, None), or
    ([], the failed read to return instead of writing)."""
    read = await _post_status(_FIX_SESSION + "/parameter/all",
                              {"FixServerId": fix_server_id, "SenderCompId": sender_comp_id})
    if not read["ok"]:
        return [], dict(read, error="could not read the session's parameters — nothing "
                                    "was sent")
    body = read.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    return [p for p in items if isinstance(p, dict)] if isinstance(items, list) else [], None


@mcp.tool(title="FIX sessions: create or update a session parameter", annotations=_CLOUD_WRITE)
async def update_fix_session_parameter(
    fix_server_id: int,
    sender_comp_id: str,
    name: str,
    value: str,
    param_type: str | None = None,
) -> str:
    """Write one parameter of a FIX session; see get_recipe("fix_session_parameter").

    WRITES TO THE RUNNING FIX SERVER AT ONCE — no profile, no save, no apply, no
    undo (POST fix-session/parameter, upsert by Name; 202 with no body). ASK FIRST:
    show the user the value before and after, and call only after their explicit yes.

    Gotchas:
      - The Cloud checks neither that the name is a real parameter nor that the
        value fits the type: a typo creates a new parameter.
      - A parameter the session set's profile manages (isKnownParameter in
        get_fix_session_parameters: BidMarkup, PriceBands, ...) belongs to the
        session-set tools; a direct write bypasses the profile, and the next apply
        may overwrite it.
      - The request needs a type. Without param_type the tool reads the parameter
        and keeps the type it has; a NEW parameter without param_type is refused,
        nothing sent (the request would carry no type at all).

    Args:
        fix_server_id: FixServer INTERNAL id (the `takerId` from
            get_fix_sessions_by_taker). NOT the componentId.
        sender_comp_id: session SenderCompId, e.g. "Alice_7001_t".
        name: parameter name, e.g. "ClientAccountGroupTag", "ApiData_0_CustomData";
            at most 50 characters.
        value: value as a string, e.g. "583", "ClientAccount".
        param_type: "String" | "Integer" | "Boolean" | "Double" | "Password" (any
            casing). "Decimal", "NullableInteger" and "NullableDouble" are refused,
            nothing sent: the Cloud cannot read a parameter of such a type back.

    Returns {httpStatus, ok, body?, sentType} or {error}. Verify with
    get_fix_session_parameters. 404 = unknown server or session; 403 = another
    client's server.
    (LP-CONNECTOR / maker sessions are NOT supported here: no granular PAT API exists.
    Use update_lp_session_parameters, not this tool with an LP component id.)
    """
    if param_type is not None:
        known = {t.lower(): t for t in _FIX_PARAM_TYPES}
        not_read_back = {t.lower(): t for t in _FIX_PARAM_TYPES_NOT_READ_BACK}
        if str(param_type).strip().lower() in not_read_back:
            return json.dumps({
                "error": f"param_type {not_read_back[str(param_type).strip().lower()]!r} is "
                         "never sent: the Cloud cannot read a session parameter of that type "
                         "back, and its reads of the FIX server's sessions would fail. Use "
                         f"one of {list(_FIX_PARAM_TYPES)} - \"Double\" for a number with a "
                         "fraction, \"Integer\" for a whole one. Nothing was sent."}, indent=2)
        if str(param_type).strip().lower() not in known:
            return json.dumps({"error": f"param_type {param_type!r} is not valid — use one of "
                                        f"{list(_FIX_PARAM_TYPES)}. Nothing was sent."}, indent=2)
        param_type = known[str(param_type).strip().lower()]
    else:
        existing, failed = await _read_session_parameters(fix_server_id, sender_comp_id)
        if failed:
            return json.dumps(failed, indent=2)
        current = next((p for p in existing if p.get("name") == name), None)
        if current is None or current.get("type") not in _FIX_PARAM_TYPES:
            return json.dumps({
                "error": f"parameter {name!r} is not on session {sender_comp_id!r} yet (or has "
                         "no usable type): a new parameter needs param_type — one of "
                         f"{list(_FIX_PARAM_TYPES)}. Nothing was sent.",
            }, indent=2)
        param_type = current["type"]
    body: dict[str, Any] = {
        "FixServerId": fix_server_id,
        "SenderCompId": sender_comp_id,
        "Name": name,
        "Value": value,
        "Type": param_type,
    }
    result = await _post_status(_FIX_SESSION + "/parameter", body)
    return json.dumps(dict(result, sentType=param_type), indent=2)


@mcp.tool(title="FIX sessions: delete a session parameter", annotations=_CLOUD_WRITE)
async def delete_fix_session_parameter(
    fix_server_id: int,
    sender_comp_id: str,
    name: str,
) -> str:
    """Delete one parameter of a FIX-SERVER (taker-side) session; its default applies.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    The default is the FIX server's own for that parameter.

    WRITES TO THE RUNNING FIX SERVER AT ONCE — no save, no apply, no undo
    (DELETE fix-session/parameter, body {FixServerId, SenderCompId, Name}).

    The Cloud answers 202 for a name the session does not have and deletes nothing,
    so the tool reads the parameters first and sends the DELETE only when the name
    is there; otherwise it returns {ok: false, error, parameters: [names]}.

    Args:
        fix_server_id: FixServer INTERNAL id (`takerId`). NOT componentId.
        sender_comp_id: session SenderCompId, e.g. "Alice_7001_t".
        name: parameter name to remove, e.g. "ClientAccountGroupTag" — exact case.

    Returns {httpStatus, ok, body?}. Verify with get_fix_session_parameters.
    A parameter of the session set's profile (isKnownParameter) belongs to the
    session-set tools.
    (LP-CONNECTOR / maker sessions are NOT supported here: no granular PAT API exists.
    Use update_lp_session_parameters, not this tool with an LP component id.)
    """
    existing, failed = await _read_session_parameters(fix_server_id, sender_comp_id)
    if failed:
        return json.dumps(failed, indent=2)
    names = [p.get("name") for p in existing]
    if name not in names:
        return json.dumps({
            "ok": False,
            "error": f"session {sender_comp_id!r} has no parameter named {name!r} — nothing "
                     "was sent (the Cloud would answer 202 and delete nothing)",
            "parameters": names,
        }, indent=2)
    result = await _delete_status(
        _FIX_SESSION + "/parameter",
        {"FixServerId": fix_server_id, "SenderCompId": sender_comp_id, "Name": name})
    return json.dumps(result, indent=2)


_HEDGING_V1 = "/api/v1/config/fix-session/hedging"
_HEDGING_V2 = "/api/v2/config/fix-session/hedging"


def _hedging_id(fix_server_id: int, sender_comp_id: str) -> dict[str, Any]:
    return {"fixServerId": fix_server_id, "senderCompId": sender_comp_id}


def _hedging_lists(login: list[dict[str, Any]] | None,
                   group: list[dict[str, Any]] | None) -> None:
    """Refuse a set without both lists: the Cloud treats an omitted list as [] and deletes
    every rule of that kind. Clearing must be an explicit []."""
    missing = [n for n, v in (("login", login), ("group", group)) if v is None]
    if missing:
        raise ValueError(
            f"Pass both lists — {missing} missing. An omitted list is stored as [] and DELETES "
            "every rule of that kind on the session. Read the current lists first (the get "
            "tool) and pass back the one you are not changing; pass [] only to clear it."
        )


async def _hedging_write(path: str, body: dict[str, Any], read_path: str,
                         ident: dict[str, Any]) -> dict[str, Any]:
    """PUT with before / after reads, so the caller sees what actually changed."""
    before = await _post_status(read_path, ident)
    result = await _put_status(path, body)
    after = await _post_status(read_path, ident)
    return {"sent": body, "result": result, "before": before.get("body"),
            "after": after.get("body"), "changed": before.get("body") != after.get("body")}


@mcp.tool(title="FIX sessions: read the hedging multipliers (v1)", annotations=_READ_ONLY)
async def get_fix_session_hedging(fix_server_id: int, sender_comp_id: str) -> str:
    """Get a FIX-server session's hedging multipliers via v1 (numeric logins only).

    Read from the running FIX server (POST fix-session/hedging).

    On a Cloud that has the v2 route (release v26.10.4 and newer) v1 does NOT return
    string-account entries (hidden, not lost): use get_fix_session_hedging_v2 there.

    Args:
        fix_server_id: the FixServer INTERNAL id = `takerId` from get_fix_sessions_by_taker
            — not the componentId (that 404s).
        sender_comp_id: the session's senderCompId, e.g. "<Name>_t".

    Returns {login: [{login: int, hedgingMultiplier: int 0-100, __hash}], group: [{includedGroups,
    excludedGroups, coreSymbols, minVolume, maxVolume, hedgingMultiplier, __hash}]}.
    hedgingMultiplier: 0 = full B-book, 100 = full A-book. A quote session answers 200 with
    empty lists. 404 = unknown server or session; 403 "No access" = a server outside the PAT's
    role, or another client's.
    """
    result = await _post(_HEDGING_V1, _hedging_id(fix_server_id, sender_comp_id))
    return json.dumps(result, indent=2)


@mcp.tool(title="FIX sessions: set the hedging multipliers (v1)", annotations=_CLOUD_WRITE)
async def set_fix_session_hedging(
    fix_server_id: int,
    sender_comp_id: str,
    login: list[dict[str, Any]] | None = None,
    group: list[dict[str, Any]] | None = None,
) -> str:
    """Set a FIX-server session's hedging multipliers via v1 (numeric logins only).

    WRITES TO THE RUNNING FIX SERVER AT ONCE — no save or apply (PUT fix-session/hedging).
    ASK FIRST: show the user the rules before and after, and call only after their explicit yes.

    The Cloud replaces the WHOLE lists: every old entry is deleted and every given one added.
    Both lists are required — an omitted list would delete every rule of that kind. Read the
    current state with get_fix_session_hedging and pass it back with your change. v1 cannot
    see string accounts and leaves them untouched (verify with the v2 get).
    Not atomic: entries are deleted and added one request at a time, so an error midway leaves
    the session with part of its rules — `after` shows what it holds. A list equal to the
    current one is not rewritten.

    Args:
        fix_server_id / sender_comp_id: see get_fix_session_hedging.
        login: [{login: int, hedgingMultiplier: int 0-100}] — the full per-login list.
        group: [{includedGroups: [str], excludedGroups: [str] ([] for none: null is a bare
            500), coreSymbols: [str]|null, minVolume: float, maxVolume: float,
            hedgingMultiplier: int}] — the full group list.

    Returns {sent, result{httpStatus, ok, body?}, before, after, changed}. 202 + empty body =
    accepted; 400 bodies are returned, not raised. `before` / `after` are v1 reads.
    """
    _hedging_lists(login, group)
    ident = _hedging_id(fix_server_id, sender_comp_id)
    out = await _hedging_write(_HEDGING_V1, {**ident, "login": login, "group": group},
                               _HEDGING_V1, ident)
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX sessions: read the hedging multipliers (v2)", annotations=_READ_ONLY)
async def get_fix_session_hedging_v2(
    fix_server_id: int,
    sender_comp_id: str,
    with_v1: bool = False,
) -> str:
    """Get a FIX-server session's hedging multipliers via v2 (string accounts too).

    ONLY ON A CLOUD THAT HAS THE v2 ROUTE — it is there from release v26.10.4; an older
    build answers an empty 404 (or 405): use get_fix_session_hedging there.

    v2 returns every per-account entry in one `login[]` with `login` as a STRING and no type
    field: a numeric login reads "1001", a string account "ECN_1". The handler reads
    FixServer's own stored state, so this is what FixServer holds.

    Args:
        fix_server_id: FixServer INTERNAL id (`takerId` from get_fix_sessions_by_taker).
        sender_comp_id: the session's senderCompId, e.g. "<Name>_t".
        with_v1: also read v1 and mark each entry `inV1` — v1 lists only entries stored as a
            numeric login, so inV1=false means FixServer holds it as text.

    Returns {login: [{login: str, hedgingMultiplier, __hash, inV1?}], group: [...]}.
    Orders go to the other book although a rule is listed:
    get_faq("fix_hedging_rule_ignored").
    """
    ident = _hedging_id(fix_server_id, sender_comp_id)
    result = await _post(_HEDGING_V2, ident)
    if with_v1:
        v1 = await _post(_HEDGING_V1, ident)
        # v1 types login as int64, so a uint64 login above 2^63-1 comes back negative
        # (18446744073709551615 reads -1): map it back to its unsigned value before comparing.
        numeric = {str(int(e["login"]) & 0xFFFFFFFFFFFFFFFF)
                   for e in (v1.get("login") or []) if e.get("login") is not None}
        for entry in result.get("login") or []:
            entry["inV1"] = str(entry.get("login")) in numeric
        result["v1LoginCount"] = len(v1.get("login") or [])
    return json.dumps(result, indent=2)


@mcp.tool(title="FIX sessions: set the hedging multipliers (v2)", annotations=_CLOUD_WRITE)
async def set_fix_session_hedging_v2(
    fix_server_id: int,
    sender_comp_id: str,
    login: list[dict[str, Any]] | None = None,
    group: list[dict[str, Any]] | None = None,
    raw_body: dict[str, Any] | None = None,
) -> str:
    """Set a FIX-server session's hedging multipliers via v2 (string accounts too).

    ONLY ON A CLOUD THAT HAS THE v2 ROUTE (from release v26.10.4): elsewhere the result is
    httpStatus 404 / 405 and nothing changes. WRITES TO THE RUNNING FIX SERVER AT ONCE.
    ASK FIRST: show the user the rules before and after, and call only after their explicit
    yes. The steps in order: get_recipe("fix_session_ab_book").

    The Cloud replaces the WHOLE lists (delete every old entry, add every new one). Both lists
    are required: an omitted list deletes every rule of that kind. Read with
    get_fix_session_hedging_v2 first and pass back what you keep. Values are NOT checked here,
    so invalid ones reach the Cloud — the negative tests depend on that.
    The Cloud stores a canonical decimal 1..18446744073709551615 as a numeric login and
    anything else ("007", "0", "ECN_1") verbatim as text.

    Args:
        fix_server_id / sender_comp_id: see get_fix_session_hedging_v2.
        login: [{login: str (1-31 chars, no whitespace), hedgingMultiplier: int 0-100}].
        group: the full group list, as get_fix_session_hedging_v2 returns it;
            excludedGroups [] for none - null is a bare 500.
        raw_body: NEGATIVE TESTS ONLY — sent verbatim as the whole PUT body, with nothing added
            and login / group not allowed. For payloads the checked path refuses: a null or
            missing list (a missing list WIPES that rule kind). It must
            carry its own fixServerId and senderCompId.

    Returns {sent, result{httpStatus, ok, body?}, before, after, changed}; v2 reads before and
    after. 202 + empty body = accepted; 400/500 bodies are returned, not raised.
    """
    ident = _hedging_id(fix_server_id, sender_comp_id)
    if raw_body is not None:
        if login is not None or group is not None:
            raise ValueError("raw_body is sent verbatim — do not pass login / group with it.")
        if (raw_body.get("fixServerId"), raw_body.get("senderCompId")) != (fix_server_id, sender_comp_id):
            raise ValueError("raw_body must carry the same fixServerId / senderCompId as the "
                             "arguments, so the before / after reads watch the session it writes.")
        body = raw_body
    else:
        _hedging_lists(login, group)
        body = {**ident, "login": login, "group": group}
    out = await _hedging_write(_HEDGING_V2, body, _HEDGING_V2, ident)
    out["raw"] = raw_body is not None
    return json.dumps(out, indent=2)


# ===========================================================================
# FIX Session Set Profile Tools (batch config like bridge profiles)
# ===========================================================================

_SET_PROFILE = "/api/v1/config/fix-session-set/profile"
# The same controller under v2. It differs from v1 only in the five parameters that take
# per-client-group rules or FIX-tag rules (kind "groups" and "rules" below); the v1 writes of
# those are deprecated by the Cloud and drop the rules of a v2 value.
_SET_PROFILE_V2 = "/api/v2/config/fix-session-set/profile"

# Every value of the API's FixSessionParameters, as the result and filter fields take them.
_SET_API_TYPES = (
    "BidMarkup", "AskMarkup", "ABookVolumeIncrement", "HedgingMultiplier", "SettlDate",
    "QuantityIncrement", "MinQuantity", "BaseCurrency", "VirtualLiquidityPool",
    "PriceBandsMarkupMode", "PriceBands", "RemoteIpAddress", "RemotePort", "Ssl", "Ipv4",
    "ExternalFixSpecVersion", "TargetCompId", "Password", "VirtualLiquidityPoolsRoutingMapping",
    "MinSpread", "MaxSpread", "ExecutionDelay", "PricingVirtualLiquidityPool",
    "EnableNegativeSpreadProtection", "EnableNegativeSpreadMarkup")
# In the enum, but not parameters of a session-set profile: the connection settings of a
# OneZero maker session, and the pricing pool the Cloud sets by itself.
_SET_NOT_PROFILE = ("RemoteIpAddress", "RemotePort", "Ssl", "Ipv4", "ExternalFixSpecVersion",
                    "TargetCompId", "Password", "PricingVirtualLiquidityPool")
# The structured parameters: POST <path> writes, POST <path>/reset and DELETE <path> undo and
# remove. kind: "groups" = {quote, trade} of per-client-group rules (v2), "rules" = execution
# delay with FIX-tag rules (v2), "bands" / "mappings" = the same in v1 and v2. key: the field
# of a configuration row. scope "symbol": the Cloud refuses it as a default of the set.
_SET_STRUCTURED: dict[str, dict[str, str]] = {
    "BidMarkup": {"path": "bid-markup", "kind": "groups", "key": "bidMarkupGroupOverrides",
                  "scope": "any"},
    "AskMarkup": {"path": "ask-markup", "kind": "groups", "key": "askMarkupGroupOverrides",
                  "scope": "any"},
    "MinSpread": {"path": "min-spread", "kind": "groups", "key": "minSpreadGroupOverrides",
                  "scope": "symbol"},
    "MaxSpread": {"path": "max-spread", "kind": "groups", "key": "maxSpreadGroupOverrides",
                  "scope": "symbol"},
    "ExecutionDelay": {"path": "execution-delay", "kind": "rules", "key": "executionDelayRules",
                       "scope": "any"},
    "PriceBands": {"path": "price-band", "kind": "bands", "key": "priceBand", "scope": "any"},
    "VirtualLiquidityPoolsRoutingMapping": {"path": "virtual-liquidity-pools-routing-mapping",
                                            "kind": "mappings",
                                            "key": "virtualLiquidityPoolsRoutingMapping",
                                            "scope": "any"},
}
# VirtualLiquidityPool is the source of a FIX symbol ("Source" on the portal): which pool or
# component feeds each session. Its own endpoints and tool, per symbol only.
_SET_SOURCE = "VirtualLiquidityPool"
_SET_SOURCE_ROUTE = {"path": "source", "kind": "source", "key": "fixSymbolSource",
                     "scope": "symbol"}
# The price band endpoints write, reset and delete the markup mode along with the bands.
_SET_COMPANION_OF = {"PriceBandsMarkupMode": "PriceBands"}


def _set_type_name(parameter_type: str) -> str:
    """The API spelling of a session-set parameter type, letter case aside; "" if unknown."""
    wanted = str(parameter_type).strip().lower()
    return next((name for name in _SET_API_TYPES if name.lower() == wanted), "")


def _set_route(name: str) -> tuple[str, dict[str, str]] | None:
    """(the parameter whose endpoints handle `name`, their entry), or None for a simple one."""
    main = _SET_COMPANION_OF.get(name, name)
    if main == _SET_SOURCE:
        return main, _SET_SOURCE_ROUTE
    entry = _SET_STRUCTURED.get(main)
    return (main, entry) if entry else None


def _set_written_together(main: str) -> list[str]:
    return [main, *(name for name, of in _SET_COMPANION_OF.items() if of == main)]


def _set_type_refusal(parameter_type: str, name: str) -> str:
    """The refusal for a type that is not a parameter of a session-set profile, or ""."""
    if not name:
        return _refusal(f"{parameter_type!r} is not a session-set parameter type.",
                        types=[t for t in _SET_API_TYPES if t not in _SET_NOT_PROFILE])
    if name in _SET_NOT_PROFILE:
        return _refusal(f"{name} is not a parameter of a session-set profile (a maker session's "
                        "connection setting, or a value the Cloud sets by itself).")
    return ""


def _set_scope_error(name: str, scope: str, core_symbol: str | None) -> str:
    if scope == "symbol" and not core_symbol:
        return (f"{name} is set per symbol only: pass core_symbol. The Cloud refuses it as a "
                "default of the set.")
    return ""


async def _own_set_profile(set_id: int, profile_id: int) -> tuple[dict[str, Any], str]:
    """(the profile's row of fix-session-set/profile/all, error) for a profile of set_id."""
    profiles = await _post(_SET_PROFILE + "/all", {"fixSessionSetId": set_id})
    rows = [p for p in profiles.get("items") or [] if isinstance(p, dict)] \
        if isinstance(profiles, dict) else []
    match = next((p for p in rows if str(p.get("profileId")) == str(profile_id)), None)
    if match is None:
        names = ", ".join(f"{p.get('profileId')} ({p.get('profileName')})" for p in rows)
        return {}, (f"profile {profile_id} is not a profile of session set {set_id}; its "
                    f"profiles: {names or 'none'}.")
    return match, ""


async def _set_configuration_at(set_id: int, profile_id: int, revision: Any,
                                core_symbol: str | None) -> dict[str, Any]:
    """The configuration of a set's profile at `revision`: the rows whose FIX symbol contains
    core_symbol (only the defaults when it is None), and the refs."""
    body: dict[str, Any] = {"fixSessionSetId": set_id, "view": "All",
                            "pagination": {"skip": 0, "take": 1000 if core_symbol else 1},
                            "profile": {"profileId": profile_id, "revision": revision}}
    if core_symbol:
        body["fixSymbolSearchTerm"] = core_symbol
    result = await _post_500_hint(_SET_PROFILE + "/configuration", body, "",
                                  _SET_UNREADABLE_HINT)
    return result if isinstance(result, dict) else {}


def _set_row_of(configuration: dict[str, Any], core_symbol: str | None) -> dict[str, Any] | None:
    """The row of exactly that FIX symbol (letter case aside) - the defaults for None."""
    if not core_symbol:
        defaults = configuration.get("defaults")
        return defaults if isinstance(defaults, dict) else None
    wanted = core_symbol.lower()
    return next((row for row in configuration.get("items") or [] if isinstance(row, dict)
                 and str(row.get("fixSymbol") or "").lower() == wanted), None)


def _set_is_served(row: dict[str, Any] | None) -> bool:
    """Whether the row's FIX symbol has a source in the profile (staged or applied)."""
    source = (row or {}).get("fixSymbolSource")
    return isinstance(source, dict) and not _is_empty_value(source.get("value"))


async def _set_staged_write(send, set_id: int, profile: dict[str, Any], core_symbol: str | None,
                            key: str, before: dict[str, Any] | None, **extra: Any) -> str:
    """Send one session-set profile write and report it with the parameter read back from
    the new revision. A refusal comes back as {error, httpStatus, body}."""
    what = _write_label(extra.get("parameterType") or key, core_symbol, extra.get("reset"))
    result = await send()
    if not result["ok"]:
        now: dict[str, Any] | None = None
        if int(result.get("httpStatus") or 0) >= 500:
            try:
                now = (await _own_set_profile(set_id, profile["profileId"]))[0] or None
            except httpx.HTTPError:
                now = None
        _note_write("set", profile["profileId"], profile.get("lastRevision"),
                    (now or {}).get("lastRevision"), what)
        return _refused_write(result, profile.get("lastRevision"), now,
                              "discard_fix_session_set_profile_changes(fix_session_set_id, "
                              "profile_id).")
    written = result.get("body") if isinstance(result.get("body"), dict) else {}
    _note_write("set", profile["profileId"], profile.get("lastRevision"),
                written.get("lastRevision"), what)
    after = None
    unreadable = ""
    if isinstance(written.get("lastRevision"), int):
        try:
            configuration = await _set_configuration_at(set_id, profile["profileId"],
                                                        written["lastRevision"], core_symbol)
            after = _field_state(_set_row_of(configuration, core_symbol), key)
        except httpx.HTTPStatusError as exc:
            unreadable = str(exc)[:600]
    out: dict[str, Any] = {
        "staged": True, **extra,
        "fixSymbol": core_symbol or "(default)",
        "profile": {k: written.get(k) for k in ("profileId", "lastRevision", "lastSavedRevision")},
        "before": before, "after": after,
        "next": (_next_on_current(f"apply_fix_session_set_profile({set_id}, "
                                  f"{profile['profileId']}, "
                                  f"revision={written.get('lastRevision')})",
                                  f"discard_fix_session_set_profile_changes({set_id}, "
                                  f"{profile['profileId']})")
                 if _set_is_default(profile) else
                 "save_fix_session_set_profile(fix_session_set_id, profile_id, "
                 "profile.lastRevision), then apply_fix_session_set_profile"),
    }
    if not _own_staged("set", {**written, "profileId": profile["profileId"]})[0]:
        out["othersStaged"] = _OTHERS_STAGED
    if unreadable:
        out["next"] = "discard_fix_session_set_profile_changes(fix_session_set_id, profile_id)"
        out["warning"] = ("the value is staged, and the profile could not be read back with "
                          "it: " + unreadable)
    if after and after.get("errors"):
        out["warning"] = ("the profile reports errors for the value read back: fix it before "
                          "saving, or the apply will skip it")
    return json.dumps(out, indent=2)


def _set_param_value(param: dict[str, Any]) -> Any:
    """A session-set parameter's value; the display string when there is no value."""
    value = param.get("value")
    return value if value is not None else (param.get("stringValue") or None)


def _shape_set_row(row: dict[str, Any], defaults_row: bool) -> dict[str, Any]:
    """Collapse one session-set configuration row (`defaults` or an `items[]` entry).

    Each parameter arrives as a ~10-field object and a symbol row carries some twenty
    of them, nearly all at the default. A symbol row keeps its source, the values that
    differ from the default or are staged or invalid, and the names of the unsaved and
    the invalid parameters; the defaults row keeps every value.
    """
    out: dict[str, Any] = {}
    if row.get("fixSymbol") is not None:
        out["fixSymbol"] = row["fixSymbol"]  # first, whatever the payload's key order
    unsaved: list[str] = []
    errors: dict[str, Any] = {}
    for key, val in row.items():
        if _is_bridge_param(val):
            if val.get("isUnsaved"):
                unsaved.append(key)
            if val.get("hasErrors"):
                errors[key] = val.get("errors")
            value = _set_param_value(val)
            if key == "fixSymbolSource":
                if not _is_empty_value(value):
                    out["source"] = value
            elif (defaults_row or not val.get("isDefault", True)
                  or val.get("isUnsaved") or val.get("hasErrors")):
                out[key] = value
        elif key == "customParameters":
            if val:
                out[key] = {c.get("name"): c.get("value") for c in val if isinstance(c, dict)}
        elif key != "isDefault" and val is not None:
            out[key] = val
    if unsaved:
        out["unsaved"] = unsaved
    if errors:
        out["errors"] = errors
    return out


@mcp.tool(title="FIX session sets: list the sets and their sessions", annotations=_READ_ONLY)
async def get_fix_session_sets(
    fix_server_id: int | None = None,
    skip: int = 0,
    take: int = 100,
) -> str:
    """List the FIX session sets this PAT sees, with their sessions.

    Endpoint: POST fix-session-set/all. A Cloud build older than this list answers an empty
    405: the error says so, and the set ids are `fixSessionId` of get_fix_session_details.

    A session set is one taker's quote, trade and STP sessions on a FIX server; its profile
    holds the per-symbol settings (get_fix_session_set_profiles). The source of the
    `fix_session_set_id` every session-set tool takes.

    Args:
        fix_server_id: keep only the sets of this FIX server - its INTERNAL id (`takerId` of
            get_fix_sessions_by_taker, `fixServerId` here). The API's own filter takes sender
            ids, so the tool reads every page and filters here.
        skip, take: page; take 1..1000.

    Returns {items: [{id, fixServerId, fixServerSenderId, sessions: [{senderCompId, type}]}],
    metaData{total, hasMore}, refs{fixServers: [{internalId, componentId, name}]}[, hint]}. `id` is
    the set id; sessions come in quote, trade, STP order. hasMore is computed here (the Cloud
    says false below 1 000 sets). Only the sets of FIX servers this user may see are listed:
    an empty list, or a set missing from it - get_faq("empty_list").
    """
    take = min(max(take, 1), 1000)
    path = "/api/v1/config/fix-session-set/all"
    if fix_server_id is None:
        result = await _post(path, {"skip": max(0, skip), "take": take})
        result = _true_has_more(result, max(0, skip))
        return json.dumps(_hint_if_empty(result, "empty_list", skip), indent=2)
    every, result = await _every_row(path)
    rows = [r for r in every if str(r.get("fixServerId")) == str(fix_server_id)]
    refs = result.get("refs")
    if isinstance(refs, dict) and isinstance(refs.get("fixServers"), list):
        refs["fixServers"] = [s for s in refs["fixServers"] if isinstance(s, dict)
                              and str(s.get("internalId")) == str(fix_server_id)]
    out: dict[str, Any] = {**result, "items": rows[max(0, skip):max(0, skip) + take],
                           "metaData": {"total": len(rows),
                                        "hasMore": max(0, skip) + take < len(rows)}}
    if not rows:
        out["fixServerIdsSeen"] = sorted({r.get("fixServerId") for r in every}, key=str)
    return json.dumps(_hint_if_empty(out, "empty_list", skip), indent=2)


_SET_ACCOUNT = "/api/v1/config/fix-session-set/account-id"
# The API's own range.
_SET_ACCOUNT_MAX = 9223372036854775807


async def _set_accounts(set_id: int) -> tuple[list[dict[str, Any]], str]:
    """(the sessions of a set as {senderCompId, type, accountId}, error).

    The set is looked up in the list this PAT sees. Account ids are read from
    fix-session/details of the set's FIX server, where they are strings.
    """
    sets, _ = await _every_row("/api/v1/config/fix-session-set/all")
    found = next((s for s in sets if str(s.get("id")) == str(set_id)), None)
    if found is None:
        return [], (f"session set {set_id} is not among the sets this PAT sees "
                    "(get_fix_session_sets).")
    sessions: list[dict[str, Any]] = []
    offset = 0
    while offset <= _MAX_SKIP:
        page = await _post(_FIX_SESSION + "/details",
                           {"fixServerId": found.get("fixServerId"), "includeStatus": False,
                            "skip": offset, "take": 1000})
        rows = [r for r in (page.get("items") or []) if isinstance(r, dict)]
        sessions += [{"senderCompId": r.get("senderCompId"), "type": r.get("fixSessionType"),
                      "accountId": r.get("accountId")}
                     for r in rows if str(r.get("fixSessionId")) == str(set_id)]
        offset += len(rows)
        if len(rows) < 1000:
            break
    return sessions, ""


@mcp.tool(title="FIX session sets: set the account id of a set's sessions",
          annotations=_CLOUD_WRITE)
async def set_fix_session_set_account_id(
    fix_session_set_id: int,
    account_id: int,
) -> str:
    """Set the account id of every session of a FIX session set, live at once.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: PUT fix-session-set/account-id.

    Written straight to the running FIX server, for the set's quote, trade and STP
    sessions: no profile, no staging, no apply - the set trades as the new account from
    then on. The only undo is a second call with the old id, which this tool returns in
    `before`.

    The tool reads the sessions first, sends nothing when every one already has the id,
    and reads them again after the write.

    Args:
        fix_session_set_id: the set id - `id` of get_fix_session_sets.
        account_id: the new account id, a whole number of 0 or more (the Cloud's range).

    Returns {changed: true, fixSessionSetId, accountId, before[], after[]}; a row is
    {senderCompId, type, accountId}. Or {changed: false, before, note} when nothing had
    to change; or {error, httpStatus, body, before, after} when the Cloud refused - read
    `after`: the sessions are written one by one, so an error can leave some changed.
    A set the PAT does not see: {error}, nothing sent. A FIX server that is not running
    is refused by the Cloud: the id lives in the running server.
    """
    if not _is_int(account_id) or not 0 <= account_id <= _SET_ACCOUNT_MAX:
        return _refusal(f"account_id must be a whole number from 0 to {_SET_ACCOUNT_MAX}.")
    before, error = await _set_accounts(fix_session_set_id)
    if error:
        return _refusal(error)
    if not before:
        return _refusal(f"session set {fix_session_set_id} has no session in "
                        "get_fix_session_details: there is nothing to read the result from.")
    if all(str(s.get("accountId")) == str(account_id) for s in before):
        return json.dumps({"changed": False, "before": before,
                           "note": f"every session already has account id {account_id}. "
                                   "Nothing was sent."}, indent=2)
    result = await _put_status(_SET_ACCOUNT, {"fixSessionSetId": fix_session_set_id,
                                              "accountId": account_id})
    after, _ = await _set_accounts(fix_session_set_id)
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the write - compare `after` with "
                                    "`before`: the sessions are written one by one",
                           **result, "before": before, "after": after}, indent=2)
    out: dict[str, Any] = {"changed": True, "fixSessionSetId": fix_session_set_id,
                           "accountId": account_id, "before": before, "after": after}
    late = [s.get("senderCompId") for s in after if str(s.get("accountId")) != str(account_id)]
    if late:
        out["warning"] = (f"the Cloud accepted the write, but {late} do not read {account_id} "
                          "yet: read get_fix_session_details again before relying on it")
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: list a set's profiles", annotations=_READ_ONLY)
async def get_fix_session_set_profiles(
    fix_session_set_id: int,
) -> str:
    """List the profiles of a FIX session set.

    Endpoint: POST fix-session-set/profile/all.

    A session set is one taker's quote + trade (or STP) sessions. Its profile holds
    the per-symbol settings: source, markups, spreads, price bands. "Current state" is
    the default profile: the running FIX server's configuration plus staged edits.

    Args:
        fix_session_set_id: the set id — `id` of get_fix_session_sets.

    Returns {items: [{profileId, profileName, lastRevision, lastSavedRevision, created,
    isDeleted}]}. lastRevision > lastSavedRevision = edits staged and not saved. An
    empty list = the set has no profile yet; the first
    get_fix_session_set_configuration creates "Current state".
    404 = no such set; 403 "No access" = outside the PAT's role, or another client's.
    """
    body = {"fixSessionSetId": fix_session_set_id}
    result = await _post(_SET_PROFILE + "/all", body)
    return json.dumps(result, indent=2)


@mcp.tool(title="FIX session sets: read a profile's defaults and per-symbol rows",
          annotations=_READ_ONLY)
async def get_fix_session_set_configuration(
    fix_session_set_id: int,
    profile_id: int | None = None,
    revision: int | None = None,
    core_symbol_search: str | None = None,
    view: str = "All",
    skip: int = 0,
    take: int = 100,
    with_source: bool | None = None,
    shape: str = "compact",
    verbose: bool = False,
) -> str:
    """Read a FIX session set's profile: defaults plus one row per FIX symbol.

    SIZE: view "All" lists EVERY symbol of the client (thousands), not only the ones
    the set serves — pass with_source=True for those. shape="full" is ~7k chars per
    row (a 100-row page was 900 KB).

    Args:
        fix_session_set_id: the set id — `id` of get_fix_session_sets.
        profile_id, revision: omit both to read "Current state" at its newest
            revision, staged edits included (created on first read). A profile_id
            needs its revision too (get_fix_session_set_profiles); alone it is a 404.
        core_symbol_search: substring of the row's FIX symbol — the name the taker
            sees, usually the core symbol's.
        view: "All", or "Overrides" — only the symbols the profile overrides (on
            "Current state": edits not applied yet; empty after an apply).
        skip, take: page over the symbol rows, take 1..1000. metaData.total = all
            rows; metaData.hasMore is computed here (the Cloud always says false).
        with_source: True — only symbols that have a source (the ones the set quotes
            or trades); False — only those without; None — both.
        shape: "compact" — per row: fixSymbol, source, the parameters that differ
            from the default (value only), `unsaved` / `errors` name lists (no list =
            none); `defaults` holds every default value. "full" — the raw payload.
        verbose: with shape="full", keep the symbol list of each refs.sources entry
            (thousands of names); otherwise it is replaced by symbolCount.

    Returns {profile, metaData, defaults, items[]}; profile.profileId and
    lastRevision feed update_fix_session_set_parameter / save_fix_session_set_profile.
    404 = no such set; 403 "No access" = outside the PAT's role, or another client's.
    A client gets no price for a symbol: get_faq("fix_symbol_no_quotes").
    """
    if shape not in ("compact", "full"):
        return json.dumps({"error": "shape must be 'compact' or 'full'"})
    if view not in ("All", "Overrides"):
        return json.dumps({"error": "view must be 'All' or 'Overrides'"})
    if profile_id is not None and revision is None:
        return json.dumps({"error": "profile_id needs revision as well (lastRevision of "
                                    "get_fix_session_set_profiles): the Cloud answers 404 "
                                    "'Profile not found' for a profile without one. Omit both "
                                    "to read 'Current state'. Nothing was sent."})
    body: dict[str, Any] = {
        "fixSessionSetId": fix_session_set_id,
        "pagination": {"skip": skip, "take": take},
        "view": view,
    }
    if profile_id is not None:
        body["profile"] = {"profileId": profile_id, "revision": revision}
    if core_symbol_search:
        # The query's field is fixSymbolSearchTerm; a `coreSymbolSearchTerm` (the bridge
        # query's name, sent here until 2026-10-09) is ignored without an error.
        body["fixSymbolSearchTerm"] = core_symbol_search
    if with_source is not None:
        body["withSource"] = with_source
    result = await _post(_SET_PROFILE + "/configuration", body)
    _true_has_more(result, skip)
    if shape == "full":
        refs = result.get("refs") if isinstance(result, dict) else None
        if not verbose and isinstance(refs, dict) and isinstance(refs.get("sources"), list):
            for source in refs["sources"]:
                if isinstance(source, dict) and isinstance(source.get("symbols"), list):
                    source["symbolCount"] = len(source.pop("symbols"))
        return json.dumps(result, indent=2)

    out: dict[str, Any] = {
        "shape": shape,
        "profile": result.get("profile"),
        "metaData": result.get("metaData"),
    }
    if isinstance(result.get("defaults"), dict):
        out["defaults"] = _shape_set_row(result["defaults"], True)
    out["items"] = [_shape_set_row(r, False)
                    for r in result.get("items", []) if isinstance(r, dict)]
    return json.dumps(out, separators=(",", ":"))


def _set_parameter_body(profile_id: int, parameter_type: str,
                        core_symbol: str | None) -> tuple[dict[str, Any], str]:
    """(request body, scope) of a session-set parameter write.

    The symbol field is `fixSymbol`. Without it the write goes to the set's DEFAULT
    parameter, and an unknown field is ignored without an error.
    """
    body: dict[str, Any] = {"profileId": profile_id, "type": parameter_type}
    if core_symbol:
        body["fixSymbol"] = core_symbol
        return body, f"symbol {core_symbol}"
    return body, "default (every symbol of the set without its own value)"


async def _set_parameter_write(send, path: str, body: dict[str, Any],
                               scope: str) -> dict[str, Any]:
    """Send a session-set parameter write with _post or _delete; add `scope` to the answer.

    The Cloud answers a bare 500 {status, traceId} for a profile id that does not exist:
    the hint says so. (A default of MinSpread, MaxSpread or the source answers it too, but
    the tools refuse those before sending.)
    """
    try:
        result = await send(path, body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 500:
            raise
        raise httpx.HTTPStatusError(
            f"{exc} | hint: a bare 500 on this write means profile_id does not exist "
            "(get_fix_session_set_profiles)",
            request=exc.request, response=exc.response) from None
    if not isinstance(result, dict):
        result = {"answer": result}
    result["scope"] = scope
    return result


@mcp.tool(title="FIX session sets: stage a parameter value in a profile", annotations=_CLOUD_WRITE)
async def update_fix_session_set_parameter(
    profile_id: int,
    parameter_type: str,
    string_value: str,
    core_symbol: str | None = None,
) -> str:
    """Stage a FIX session set parameter; see get_recipe("fix_session_set_change").

    Endpoint: POST fix-session-set/profile/parameter.

    Nothing reaches the FIX server yet: the write adds a profile revision.
    apply_fix_session_set_profile, on the user's yes, deploys it (on "Current state"
    it saves it first); a staged edit is undone with reset_fix_session_set_parameter.

    Gotchas:
      - WITHOUT core_symbol THE WRITE CHANGES THE DEFAULT — every symbol of the set
        that has no value of its own. The result's `scope` says where it went.
      - The symbol is not checked: a name the set does not serve gets an override row,
        and the apply skips it ("Symbol source is not set.").
      - Simple values only, checked against their base type (400 "not a valid
        integer"). A structured type is refused, nothing sent: here a markup or spread
        would lose its per-group rules and per-session values, and a rule would be
        stored as unchecked text. BidMarkup, AskMarkup, MinSpread, MaxSpread,
        ExecutionDelay, PriceBands, PriceBandsMarkupMode,
        VirtualLiquidityPoolsRoutingMapping: set_fix_session_set_structured_parameter.
        VirtualLiquidityPool (the symbol's source): set_fix_session_set_symbol_source.

    Args:
        profile_id: profile id (get_fix_session_set_profiles).
        parameter_type: "HedgingMultiplier" (% A-booked), "ABookVolumeIncrement" (lots),
            "EnableNegativeSpreadProtection", "EnableNegativeSpreadMarkup" ("True" /
            "False"); PrimeXM sessions also "SettlDate", "QuantityIncrement",
            "MinQuantity", "BaseCurrency". Letter case aside.
        string_value: the new value as a string.
        core_symbol: the row's FIX symbol (`fixSymbol` of
            get_fix_session_set_configuration); omit for the default.

    Returns {profileId, lastRevision, lastSavedRevision, profileName, scope}; pass
    lastRevision to save_fix_session_set_profile. A bare 500 = no such profile; 403 "No
    access" = another client's profile, or the PAT may not edit defaults.
    """
    name = _set_type_name(parameter_type)
    refusal = _set_type_refusal(parameter_type, name)
    if refusal:
        return refusal
    route = _set_route(name)
    if route:
        tool = ("set_fix_session_set_symbol_source" if route[0] == _SET_SOURCE
                else "set_fix_session_set_structured_parameter")
        return _refusal(f"{name} has an endpoint of its own: use {tool}. Through this one a "
                        "markup or spread loses its per-group rules and per-session values, and "
                        "a rule is stored as unchecked text that the apply skips.")
    body, scope = _set_parameter_body(profile_id, name, core_symbol)
    body["stringValue"] = string_value

    async def send():
        return await _set_parameter_write(_post, _SET_PROFILE + "/parameter", body, scope)

    result = await _noted("set", profile_id, _write_label(name, core_symbol), send)
    return json.dumps(result, indent=2)


@mcp.tool(title="FIX session sets: stage the removal of a parameter in a profile",
          annotations=_CLOUD_WRITE)
async def delete_fix_session_set_parameter(
    profile_id: int,
    parameter_type: str,
    core_symbol: str | None = None,
) -> str:
    """Stage the REMOVAL of one parameter in a FIX session set profile.

    Staged: nothing reaches the FIX server until apply_fix_session_set_profile on
    the user's yes (on "Current state" it saves and deploys). Endpoint: DELETE
    fix-session-set/profile/parameter, or the parameter's own endpoint.

    Gotchas:
      - WITHOUT core_symbol IT REMOVES THE DEFAULT parameter of the whole set. The
        result's `scope` says where it went.
      - With a symbol it marks the parameter as deleted for that symbol: on apply the
        FIX server drops the symbol's own value. It does not undo a staged edit -
        reset_fix_session_set_parameter (one parameter) and
        discard_fix_session_set_profile_changes (every one) do.
      - VirtualLiquidityPool deletes the symbol's SOURCE: the apply takes the FIX symbol
        out of the set's sessions.
      - A structured type goes to its own endpoint, PriceBands with its markup mode;
        `deletedTogether` names what went.
      - The symbol is not checked: a name the set does not have gets a row marked
        deleted.

    Args:
        profile_id: profile id (get_fix_session_set_profiles).
        parameter_type: a session-set parameter type, letter case aside.
        core_symbol: the row's FIX symbol (`fixSymbol` of
            get_fix_session_set_configuration); omit for the default. Required for
            MinSpread, MaxSpread and VirtualLiquidityPool.

    Returns {profileId, lastRevision, lastSavedRevision, profileName, scope
    [, deletedTogether]}. A bare 500 = no such profile; 403 "No access" = another
    client's profile, or the PAT may not edit defaults.
    """
    name = _set_type_name(parameter_type)
    refusal = _set_type_refusal(parameter_type, name)
    if refusal:
        return refusal
    route = _set_route(name)
    what = _write_label(f"removal of {name}", core_symbol)
    if not route:
        body, scope = _set_parameter_body(profile_id, name, core_symbol)

        async def send():
            return await _set_parameter_write(_delete, _SET_PROFILE + "/parameter", body, scope)

        return json.dumps(await _noted("set", profile_id, what, send), indent=2)
    main, entry = route
    scope_error = _set_scope_error(main, entry["scope"], core_symbol)
    if scope_error:
        return _refusal(scope_error)
    body, scope = _set_parameter_body(profile_id, main, core_symbol)
    del body["type"]  # the endpoint names the parameter itself

    async def send_typed():
        return await _set_parameter_write(_delete, f"{_SET_PROFILE}/parameter/{entry['path']}",
                                          body, scope)

    result = await _noted("set", profile_id, what, send_typed)
    result["deletedTogether"] = _set_written_together(main)
    return json.dumps(result, indent=2)


@mcp.tool(title="FIX session sets: drop a profile's change to one parameter",
          annotations=_CLOUD_WRITE)
async def reset_fix_session_set_parameter(
    fix_session_set_id: int,
    profile_id: int,
    parameter_type: str,
    core_symbol: str | None,
) -> str:
    """Drop what a FIX session set profile changes in one parameter.

    Endpoint: POST fix-session-set/profile/parameter/reset, or the parameter's own reset.

    On "Current state" this undoes one staged edit; on a named profile the profile stops
    changing that parameter. The FIX server keeps its value. Nothing else moves -
    discard_fix_session_set_profile_changes drops every staged edit at once. Staged like
    any write: a new revision; save and apply as usual.

    core_symbol is REQUIRED: the row's FIX symbol (`fixSymbol` of
    get_fix_session_set_configuration), or null for the set's default. An omitted or
    misspelt argument is an error, not a reset of the default.

    A structured type is reset at its own endpoint - PriceBands with its markup mode,
    VirtualLiquidityPool (the symbol's source) at the source endpoint; `reset` in the
    answer names what went.

    Args:
        fix_session_set_id, profile_id: the set (get_fix_session_sets) and a profile of it.
        parameter_type: the API type name, e.g. "HedgingMultiplier", "BidMarkup",
            "PriceBands", "VirtualLiquidityPool".
        core_symbol: see above; not null for MinSpread, MaxSpread, VirtualLiquidityPool.

    Refused before anything is sent: a type a session-set profile does not have, a
    profile of another set, a per-symbol type as a default.

    Returns {staged, reset[], fixSymbol, profile{profileId, lastRevision,
    lastSavedRevision}, before, after}: the parameter read from the profile before and
    after; isUnsaved false in `after` = no staged edit of it is left.
    """
    name = _set_type_name(parameter_type)
    refusal = _set_type_refusal(parameter_type, name)
    if refusal:
        return refusal
    route = _set_route(name)
    if route:
        main, entry = route
        path = f"{_SET_PROFILE}/parameter/{entry['path']}/reset"
        key, scope, together = entry["key"], entry["scope"], _set_written_together(main)
        body: dict[str, Any] = {"profileId": profile_id}
    else:
        main, path, key, scope, together = (name, _SET_PROFILE + "/parameter/reset",
                                            name[0].lower() + name[1:], "any", [name])
        body = {"profileId": profile_id, "type": name}
    scope_error = _set_scope_error(main, scope, core_symbol)
    if scope_error:
        return _refusal(scope_error)
    profile, error = await _own_set_profile(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    configuration = await _set_configuration_at(fix_session_set_id, profile_id,
                                                profile.get("lastRevision"), core_symbol)
    row = _set_row_of(configuration, core_symbol)
    symbol = (row or {}).get("fixSymbol") or core_symbol if core_symbol else None
    if symbol:
        body["fixSymbol"] = symbol

    async def send():
        return await _post_status(path, body)

    return await _set_staged_write(send, fix_session_set_id, profile, symbol, key,
                                   _field_state(row, key), reset=together)


def _unknown_fields(obj: dict[str, Any], allowed: tuple[str, ...], where: str) -> str:
    extra = sorted(set(obj) - set(allowed))
    if not extra:
        return ""
    return (f"{where}: unknown field(s) {extra}; the fields are {', '.join(allowed)}. The "
            "Cloud would drop them without a word.")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _group_rules(side: Any, where: str) -> tuple[dict[str, Any], str]:
    """{"overrides": rules} of one session: from a number, a list of rules, or as read."""
    if _is_int(side):
        return {"overrides": [{"patterns": [], "value": side}]}, ""
    if isinstance(side, dict):
        error = _unknown_fields(side, ("overrides",), where)
        if error:
            return {}, error
        side = side.get("overrides")
    if not isinstance(side, list) or not side:
        return {}, f"{where}: give a number, or a list of at least one rule."
    rules = []
    for number, rule in enumerate(side, 1):
        if _is_int(rule):
            rule = {"value": rule}
        if not isinstance(rule, dict):
            return {}, f'{where} rule {number}: give {{"patterns": [...], "value": n}}.'
        error = _unknown_fields(rule, ("patterns", "value"), f"{where} rule {number}")
        if error:
            return {}, error
        patterns = rule.get("patterns") or []
        if not _is_int(rule.get("value")) or not isinstance(patterns, list) \
                or not all(isinstance(p, str) for p in patterns):
            return {}, (f"{where} rule {number}: value must be a whole number of points and "
                        "patterns a list of client-group masks.")
        rules.append({"patterns": list(patterns), "value": rule["value"]})
    return {"overrides": rules}, ""


def _group_value(value: Any) -> tuple[dict[str, Any], str]:
    """{quote, trade} of a markup or spread with per-client-group rules (v2)."""
    if _is_int(value):
        return {session: _group_rules(value, session)[0] for session in ("quote", "trade")}, ""
    if not isinstance(value, dict):
        return {}, 'value: one number for both sessions, or {"quote": ..., "trade": ...}.'
    error = _unknown_fields(value, ("quote", "trade"), "value")
    if error:
        return {}, error
    missing = [s for s in ("quote", "trade") if s not in value]
    if missing:
        return {}, (f"value: {missing[0]} is missing - give both sessions, or one number for "
                    "both. The Cloud would store the one side given as the value of BOTH.")
    out: dict[str, Any] = {}
    for session in ("quote", "trade"):
        out[session], error = _group_rules(value[session], session)
        if error:
            return {}, error
    return out, ""


def _delay_rules(value: Any) -> tuple[dict[str, Any], str]:
    """{rules} of an execution delay with FIX-tag rules (v2)."""
    if isinstance(value, dict):
        error = _unknown_fields(value, ("rules",), "value")
        if error:
            return {}, error
        value = value.get("rules")
    if not isinstance(value, list) or not value:
        return {}, ('value: {"rules": [...]} with at least one rule; to remove the delay use '
                    "delete_fix_session_set_parameter.")
    rules = []
    for number, rule in enumerate(value, 1):
        if not isinstance(rule, dict):
            return {}, f'rule {number}: give {{"minMs", "maxMs"[, "tag", "glob"]}}.'
        error = _unknown_fields(rule, ("minMs", "maxMs", "tag", "glob"), f"rule {number}")
        if error:
            return {}, error
        if not _is_int(rule.get("minMs")) or not _is_int(rule.get("maxMs")):
            return {}, f"rule {number}: minMs and maxMs are required whole milliseconds."
        rules.append({k: rule[k] for k in ("minMs", "maxMs", "tag", "glob")
                      if rule.get(k) is not None})
    return {"rules": rules}, ""


_BAND_MODES = {"alltiers": 0, "lastband": 1}


def _price_bands(value: Any) -> tuple[dict[str, Any], str]:
    """{markupMode, priceBands} of a price band parameter."""
    if not isinstance(value, dict):
        return {}, 'value: {"markupMode": 0 or 1, "priceBands": [{"volume", "markup"}]}.'
    error = _unknown_fields(value, ("markupMode", "priceBands"), "value")
    if error:
        return {}, error
    mode = value.get("markupMode", 0)
    if isinstance(mode, str):
        mode = _BAND_MODES.get(mode.lower(), mode)
    if not _is_int(mode) or mode not in (0, 1):
        return {}, "markupMode: 0 (volume-weighted over all tiers) or 1 (from the last band)."
    bands = value.get("priceBands")
    if not isinstance(bands, list) or not bands:
        return {}, ("priceBands: at least one band; to remove the bands use "
                    "delete_fix_session_set_parameter.")
    out = []
    for number, band in enumerate(bands, 1):
        if not isinstance(band, dict):
            return {}, f'band {number}: give {{"volume", "markup"[, "spread"]}}.'
        error = _unknown_fields(band, ("volume", "markup", "spread"), f"band {number}")
        if error:
            return {}, error
        volume = band.get("volume")
        if isinstance(volume, bool) or not isinstance(volume, (int, float)) \
                or not _is_int(band.get("markup", 0)):
            return {}, f"band {number}: volume is a number and markup a whole number of points."
        out.append({"volume": volume, "markup": band.get("markup", 0),
                    **({"spread": band["spread"]} if band.get("spread") is not None else {})})
    return {"markupMode": mode, "priceBands": out}, ""


def _pool_mappings(value: Any) -> tuple[dict[str, Any], str]:
    """{mappings} of liquidity-pool routing by group or login."""
    if isinstance(value, dict):
        error = _unknown_fields(value, ("mappings",), "value")
        if error:
            return {}, error
        value = value.get("mappings")
    if not isinstance(value, list) or not value:
        return {}, ('value: {"mappings": [...]} with at least one mapping; to remove the '
                    "routing use delete_fix_session_set_parameter.")
    fields = ("virtualLiquidityPoolId", "matchingEngineSenderId", "hedgingPercent", "groups",
              "login")
    out = []
    for number, mapping in enumerate(value, 1):
        if not isinstance(mapping, dict):
            return {}, f"mapping {number}: give an object."
        error = _unknown_fields(mapping, fields, f"mapping {number}")
        if error:
            return {}, error
        if not _is_int(mapping.get("virtualLiquidityPoolId")):
            return {}, (f"mapping {number}: virtualLiquidityPoolId (the pool's stream id, e.g. "
                        "1000) is required.")
        item = {k: mapping[k] for k in fields if mapping.get(k) is not None}
        sender = item.get("matchingEngineSenderId")
        if isinstance(sender, str) and sender.isdigit():
            item["matchingEngineSenderId"] = int(sender)
        out.append(item)
    return {"mappings": out}, ""


_SET_VALUE_BUILDERS = {"groups": _group_value, "rules": _delay_rules, "bands": _price_bands,
                       "mappings": _pool_mappings}


@mcp.tool(title="FIX session sets: stage markups, price bands or routing", annotations=_CLOUD_WRITE)
async def set_fix_session_set_structured_parameter(
    fix_session_set_id: int,
    profile_id: int,
    parameter_type: str,
    value: int | dict[str, Any] | list[Any],
    core_symbol: str | None,
) -> str:
    """Stage a FIX session set's structured parameter: markups, price bands, routing.

    Per-client-group markups and spreads and FIX-tag execution delays (the Cloud's v2 API),
    price bands, pool routing. A 400 names the reason, nothing staged. Staged, not live:
    apply_fix_session_set_profile on the user's yes (on "Current state" it saves and deploys).

    core_symbol is REQUIRED: the row's FIX symbol (`fixSymbol` of
    get_fix_session_set_configuration), or null for the set's default. An omitted or
    misspelt argument is an error, not a write to the default.

    parameter_type and value:
      BidMarkup, AskMarkup, MinSpread, MaxSpread (points; spreads >= 0, per symbol only):
        one number for both sessions and every client, or {"quote": X, "trade": Y}, X / Y
        a number or rules [{"patterns": ["VIP*"], "value": 2}, {"patterns": [], "value":
        5}] - a rule without patterns is that session's default (one at most). Both
        sessions are required: the Cloud would store one side as both.
      ExecutionDelay: {"rules": [{"minMs", "maxMs"[, "tag", "glob"]}]} - with tag and glob
        a rule applies when that FIX tag of the order matches; one rule at most without.
      PriceBands: {"markupMode": 0 or 1, "priceBands": [{"volume", "markup"[, "spread"]}]},
        written with its mode (two revisions).
      VirtualLiquidityPoolsRoutingMapping: {"mappings": [{"virtualLiquidityPoolId",
        "groups": [...] or "login"[, "hedgingPercent", "matchingEngineSenderId"]}]}.
      Or the `value` of the row's field as read with shape="full".

    Refused before sending: another type (the source: set_fix_session_set_symbol_source;
    simple values: update_fix_session_set_parameter), a field a value does not have, a
    profile of another set, a symbol without a source in the profile (the apply would
    skip it), a per-symbol type as a default, a parameter read-only for this PAT.

    Returns {staged, parameterType, fixSymbol, profile, before, after[, warning]}; after
    is read back from the new revision.
    """
    name = _set_type_name(parameter_type)
    refusal = _set_type_refusal(parameter_type, name)
    if refusal:
        return refusal
    route = _set_route(name)
    if route is None:
        return _refusal(f"{name} is a simple parameter: use update_fix_session_set_parameter.")
    main, entry = route
    if main == _SET_SOURCE:
        return _refusal("VirtualLiquidityPool is the source of a FIX symbol: use "
                        "set_fix_session_set_symbol_source.")
    scope_error = _set_scope_error(main, entry["scope"], core_symbol)
    if scope_error:
        return _refusal(scope_error)
    if _is_bridge_param(value):
        value = value["value"]
    built, error = _SET_VALUE_BUILDERS[entry["kind"]](value)
    if error:
        return _refusal(error)
    profile, error = await _own_set_profile(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    configuration = await _set_configuration_at(fix_session_set_id, profile_id,
                                                profile.get("lastRevision"), core_symbol)
    row = _set_row_of(configuration, core_symbol)
    if core_symbol and not _set_is_served(row):
        return _refusal(f"{core_symbol!r} has no source in profile {profile_id}: the set does "
                        "not serve it, and the apply would skip the parameter (\"Symbol source "
                        "is not set.\"). Copy the name from get_fix_session_set_configuration("
                        "with_source=True), or set a source first "
                        "(set_fix_session_set_symbol_source).")
    before = _field_state(row, entry["key"])
    if before and before.get("isReadOnly"):
        return _refusal(f"the profile marks {main} read-only here for this PAT (a role without "
                        "the permission, or a default the PAT may not edit).")
    symbol = (row or {}).get("fixSymbol") if core_symbol else None
    if entry["kind"] == "groups":
        path = f"{_SET_PROFILE_V2}/parameter/{entry['path']}"
        body: dict[str, Any] = {"profileId": profile_id, "value": built}
    else:
        base = _SET_PROFILE_V2 if entry["kind"] == "rules" else _SET_PROFILE
        path = f"{base}/parameter/{entry['path']}"
        body = {"profileId": profile_id, "parameter": {
            "valueType": "CustomType", "isDefault": False, "isReadOnly": False, "value": built}}
    if symbol:
        body["fixSymbol"] = symbol

    async def send():
        return await _post_status(path, body)

    return await _set_staged_write(send, fix_session_set_id, profile, symbol, entry["key"],
                                   before, parameterType=main)


_SESSION_TYPES = ("QuoteSession", "TradeSession", "StpSession")
_SOURCE_FIELDS = ("sessionType", "matchingEngineSenderId", "baseStreamId", "streamId",
                  "ecnSymbolName")


def _as_id(value: Any) -> Any:
    """An id given as a number or a string of digits, as a number; anything else as given."""
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return value


def _source_entries(session_sources: Any) -> tuple[list[dict[str, Any]], str]:
    """The sessionSources the endpoint takes, or the reason the list is refused."""
    if not isinstance(session_sources, list) or not session_sources:
        return [], "session_sources: one entry per session of the set."
    entries: list[dict[str, Any]] = []
    for number, entry in enumerate(session_sources, 1):
        if not isinstance(entry, dict):
            return [], f"source {number}: give an object."
        error = _unknown_fields(entry, _SOURCE_FIELDS, f"source {number}")
        if error:
            return [], error
        session = next((t for t in _SESSION_TYPES
                        if t.lower() == str(entry.get("sessionType", "")).lower()), "")
        if not session:
            return [], f"source {number}: sessionType is QuoteSession, TradeSession or StpSession."
        if any(e["sessionType"] == session for e in entries):
            return [], f"{session} is listed twice."
        sender, base, stream = (_as_id(entry.get(k)) for k in
                                ("matchingEngineSenderId", "baseStreamId", "streamId"))
        name = entry.get("ecnSymbolName")
        if not _is_int(sender) or sender < 1 or any(v is not None and not _is_int(v)
                                                     for v in (base, stream)):
            return [], (f"{session}: matchingEngineSenderId is required, and it, baseStreamId "
                        "and streamId are ids (numbers).")
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            return [], (f"{session}: ecnSymbolName is the symbol's name at the source, without "
                        "spaces around it.")
        entries.append({"sessionType": session, "matchingEngineSenderId": sender,
                        "baseStreamId": base, "streamId": stream, "ecnSymbolName": name})
    return entries, ""


def _source_mismatch(entries: list[dict[str, Any]], refs: dict[str, Any]) -> str:
    """Why the entries do not fit what the set can use (refs of its configuration), or ""."""
    kinds = [t for t in refs.get("fixSessionTypes") or [] if isinstance(t, str)]
    if kinds and sorted(e["sessionType"] for e in entries) != sorted(kinds):
        return f"the set's sessions are {kinds}: give one source for each of them, no other."
    sources = [s for s in refs.get("sources") or [] if isinstance(s, dict)]
    for entry in entries:
        match = next((s for s in sources
                      if str(s.get("matchingEngineSenderId")) == str(entry["matchingEngineSenderId"])
                      and str(s.get("streamId")) == str(entry["streamId"])), None)
        if match is None:
            known = [{k: s.get(k) for k in ("name", "matchingEngineSenderId", "baseStreamId",
                                            "streamId")} for s in sources]
            return (f"{entry['sessionType']}: no source of this set has matchingEngineSenderId "
                    f"{entry['matchingEngineSenderId']} and streamId {entry['streamId']}. Its "
                    f"sources: {json.dumps(known)}")
        if entry["sessionType"] not in (match.get("sessionTypes") or []):
            return (f"{entry['sessionType']}: source {match.get('name')!r} serves only "
                    f"{match.get('sessionTypes')}.")
        symbols = match.get("symbols")
        if match.get("type") == "VirtualLiquidityPool" and isinstance(symbols, list) and \
                entry["ecnSymbolName"].lower() not in {str(s).lower() for s in symbols}:
            return (f"{entry['sessionType']}: pool {match.get('name')!r} does not carry "
                    f"{entry['ecnSymbolName']!r}.")
    return ""


@mcp.tool(title="FIX session sets: set the source of a FIX symbol", annotations=_CLOUD_WRITE)
async def set_fix_session_set_symbol_source(
    fix_session_set_id: int,
    profile_id: int,
    fix_symbol: str,
    fix_decimal_places: int,
    session_sources: list[dict[str, Any]],
) -> str:
    """Set the source of a FIX symbol in a FIX session set profile.

    The source is the pool (or component) that quotes and fills it in each session. A name
    the set does not serve yet adds the symbol to the set (POST
    fix-session-set/profile/parameter/source).

    Staged, not live: apply_fix_session_set_profile on the user's yes (on "Current
    state" it saves and deploys) - the apply adds or moves the symbol on the FIX
    server and makes the FIX server a taker of the pool's symbol. To take a symbol out
    of the set: delete_fix_session_set_parameter(profile_id, "VirtualLiquidityPool", fix_symbol).

    Args:
        fix_session_set_id, profile_id: the set (get_fix_session_sets) and a profile of it.
        fix_symbol: the name the taker sees, e.g. "EURUSD".
        fix_decimal_places: 0..12, the same in every session.
        session_sources: one entry per session of the set (refs.fixSessionTypes of
            get_fix_session_set_configuration): {"sessionType": "QuoteSession" |
            "TradeSession" | "StpSession", "matchingEngineSenderId", "baseStreamId",
            "streamId", "ecnSymbolName"} - the ids of one of refs.sources (shape="full",
            verbose=True) and the symbol's name in that pool. A symbol's
            `source.sessionSources` copied with other names works.

    Refused before sending: a session missing or twice, a source the set cannot use for
    that session, a pool that does not carry ecnSymbolName, a field an entry does not
    have, a profile of another set, a source read-only for this PAT.

    Returns {staged, newSymbol, fixSymbol, profile, before, after}: the source read from
    the profile before and after; newSymbol true = the set did not serve it.
    """
    if not isinstance(fix_symbol, str) or not fix_symbol.strip() or fix_symbol != fix_symbol.strip():
        return _refusal("fix_symbol is the name the taker sees, without spaces around it.")
    if not _is_int(fix_decimal_places) or not 0 <= fix_decimal_places <= 12:
        return _refusal("fix_decimal_places is a whole number from 0 to 12.")
    entries, error = _source_entries(session_sources)
    if error:
        return _refusal(error)
    profile, error = await _own_set_profile(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    configuration = await _set_configuration_at(fix_session_set_id, profile_id,
                                                profile.get("lastRevision"), fix_symbol)
    refs = configuration.get("refs") if isinstance(configuration.get("refs"), dict) else {}
    error = _source_mismatch(entries, refs)
    if error:
        return _refusal(error)
    row = _set_row_of(configuration, fix_symbol)
    before = _field_state(row, "fixSymbolSource")
    if before and before.get("isReadOnly"):
        return _refusal("the profile marks the source of this symbol read-only for this PAT.")
    symbol = (row or {}).get("fixSymbol") or fix_symbol
    body = {"profileId": profile_id, "fixSymbol": symbol, "sourceParameter": {
        "value": {"fixDecimalPlaces": fix_decimal_places, "sessionSources": entries},
        "markedAsDeleted": False}}

    async def send():
        return await _post_status(f"{_SET_PROFILE}/parameter/source", body)

    return await _set_staged_write(send, fix_session_set_id, profile, symbol,
                                   "fixSymbolSource", before, newSymbol=not _set_is_served(row))


@mcp.tool(title="FIX session sets: save a custom profile's revision (deploys nothing)",
          annotations=_CLOUD_WRITE)
async def save_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    revision: int,
    verbose: bool = False,
) -> str:
    """Save a custom FIX session set profile's revision; it deploys nothing.

    Endpoint: POST fix-session-set/profile/revision.

    Marks `revision` as the profile's saved revision — the one
    apply_fix_session_set_profile deploys or a schedule runs. For a custom profile,
    where saved but not applied is normal.

    Refused with {error}, nothing sent: "Current state". There, as in the portal, a
    change is saved and applied in one step after the user's yes -
    apply_fix_session_set_profile saves the staged edits and deploys them; on a no,
    discard_fix_session_set_profile_changes. A "Current state" saved and not applied
    breaks the portal's Apply: get_faq("current_state_saved"). Also refused: a profile
    of another set.

    Gotcha: the Cloud does not check that `revision` is the newest one. An older
    revision of the same profile is accepted and becomes the saved one, so the next
    apply would deploy that older configuration and leave the newer edits out. Pass
    the lastRevision returned by the last profile write (or by
    get_fix_session_set_profiles), never a remembered number. The result carries
    `warning` when the saved revision is not the newest.

    Args:
        fix_session_set_id: the set id — `id` of get_fix_session_sets.
        profile_id: a custom profile of that set (get_fix_session_set_profiles).
        revision: the profile's current lastRevision.
        verbose: False (default) returns only {saved, profile}. True returns the
            Cloud's whole answer, the stored configuration included.

    Returns {saved: true, profile: {profileId, lastRevision, lastSavedRevision, ...},
    next[, warning]}. A revision that is not this profile's -> 404 "Profile with id=N
    not found" (the message names the profile; the cause is the revision).
    """
    profile, error = await _own_set_profile(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    if _set_is_default(profile):
        return _refusal(_CURRENT_STATE_NO_SAVE.format(
            apply=f"apply_fix_session_set_profile({fix_session_set_id}, {profile_id}, "
                  f"revision={profile.get('lastRevision')})",
            discard=f"discard_fix_session_set_profile_changes({fix_session_set_id}, "
                    f"{profile_id})"))
    body = {"profileId": profile_id, "revision": revision}
    result = await _post(_SET_PROFILE + "/revision", body)
    if verbose:
        return json.dumps(result, indent=2)
    profile = result.get("profile") if isinstance(result, dict) else None
    out: dict[str, Any] = {"saved": True, "profile": profile}
    if isinstance(profile, dict):
        last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
        if isinstance(last, int) and isinstance(saved, int) and saved < last:
            out["warning"] = (f"saved revision {saved} is older than lastRevision {last}: the "
                              "newer staged edits are NOT saved and "
                              "apply_fix_session_set_profile would not deploy them. Save "
                              "lastRevision to include them.")
    out["next"] = _ASK_BEFORE_APPLY.format(tool="apply_fix_session_set_profile")
    return json.dumps(out, separators=(",", ":"))


@mcp.tool(title="FIX session sets: discard a profile's staged changes", annotations=_CLOUD_WRITE)
async def discard_fix_session_set_profile_changes(
    fix_session_set_id: int,
    profile_id: int,
    others_too: bool = False,
) -> str:
    """Drop every staged (unsaved) edit of a FIX session set profile.

    Endpoint: DELETE fix-session-set/profile/revision with the profile's lastSavedRevision.

    For a wrong staged edit: the profile goes back to its saved revision, nothing reaches
    the FIX server. Saved but not yet applied edits stay - they are saved. It drops EVERY
    unsaved edit, whoever staged it - a colleague's from the portal too.

    Refused with {error}, nothing sent: the profile holds staged edits that are not known
    to be yours - ones this server did not stage since it started. `yours` lists what it
    did stage. To take back only your own use reset_fix_session_set_parameter per
    parameter - and where the parameter already held a staged value before yours, stage
    that value again.

    The tool reads the profile and sends its lastSavedRevision itself: given a newer
    revision, the Cloud would keep it and silently make it the saved one. With nothing
    staged it sends nothing.

    Args:
        fix_session_set_id, profile_id: the set (get_fix_session_sets) and a profile of it.
        others_too: True drops the edits that are not yours as well. Only after the user
            has seen every staged value
            (get_fix_session_set_configuration(view="Overrides")) and said to drop them.

    Returns {discarded: true, before{lastRevision, lastSavedRevision}, profile}; or
    {discarded: false, before, note} when nothing was staged; or {error, httpStatus, body}
    when the Cloud refused. A profile of another set: {error}, nothing sent.
    """
    profile, error = await _own_set_profile(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
    before = {"lastRevision": last, "lastSavedRevision": saved}
    if not _is_int(saved):
        return _refusal(f"profile {profile_id} has no saved revision to go back to.")
    if last == saved:
        return json.dumps({"discarded": False, "before": before,
                           "note": "nothing staged: the newest revision is the saved one. "
                                   "Nothing was sent."}, indent=2)
    all_mine, mine = _own_staged("set", profile)
    if not all_mine and not others_too:
        return _others_staged_refusal(
            profile, mine, "reset_fix_session_set_parameter(fix_session_set_id, profile_id, "
            "parameter_type, core_symbol)",
            "get_fix_session_set_configuration(fix_session_set_id, view=\"Overrides\")")
    result = await _delete_status(_SET_PROFILE + "/revision",
                                  {"profileId": profile_id, "revision": saved})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the discard", **result}, indent=2)
    _forget_dropped("set", profile_id, saved)
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    return json.dumps({"discarded": True, "before": before, "profile": body.get("profile")},
                      indent=2)


@mcp.tool(title="FIX session sets: deploy a profile's saved revision", annotations=_CLOUD_WRITE)
async def apply_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    revision: int,
    run_name: str = "MCP apply",
) -> str:
    """Deploy a FIX session set profile to the running FIX server.

    CHANGES THE LIVE SESSIONS AT ONCE (POST fix-session-set/profile/schedule). ASK FIRST:
    show the user every value that goes live, old and new, and call only after their
    explicit yes; the request for the change is not that yes. On a no, on "Current
    state": discard_fix_session_set_profile_changes. The steps in order:
    get_recipe("fix_session_set_change").

    Gotchas:
      - "Current state": saves `revision`, then deploys it - one step, as the
        portal's Save & Apply. `saved` in the answer. Every staged edit of that
        revision goes live, a colleague's too.
      - A custom profile: deploys lastSavedRevision; edits staged but not saved
        (save_fix_session_set_profile) are left out.
      - Refused, nothing sent: the profile is no longer at `revision` - it changed
        after the user saw it. Read it, show it and ask again.
      - Refused, nothing sent: a profile of another set.
      - Not idempotent: every call starts another run. After a timeout check
        get_operation_status before repeating it.
      - status "Completed" means the run ended, not that every parameter landed:
        read get_fix_session_set_apply_result(operationId) once it ended.
      - After a run on "Current state" the Cloud rebuilds that profile from the
        running FIX server: unsaved edits are gone and its revision ids are new.

    Args:
        fix_session_set_id: the set id — `id` of get_fix_session_sets.
        profile_id: a profile of that set (get_fix_session_set_profiles).
        revision: the revision whose values the user approved: on "Current state"
            the lastRevision of your last staged write, on a custom profile its
            lastSavedRevision.
        run_name: label of the run in the deployment history.

    Returns {operationId, status, created[, saved]}; follow with get_operation_status.
    A refusal: {error[, profile, profilesOfSet]}; a refused save adds httpStatus and
    body, and nothing is deployed.
    """
    profiles = await _post(_SET_PROFILE + "/all", {"fixSessionSetId": fix_session_set_id})
    rows = [p for p in (profiles.get("items") or []) if isinstance(p, dict)] \
        if isinstance(profiles, dict) else []
    row = next((p for p in rows if str(p.get("profileId")) == str(profile_id)), None)
    if row is None:
        return json.dumps({
            "error": f"profile {profile_id} is not a profile of session set "
                     f"{fix_session_set_id} - nothing was sent. The Cloud deploys a profile "
                     "to the set it belongs to, whatever set is named, so a mismatch would "
                     "deploy to another set.",
            "profilesOfSet": [{"profileId": p.get("profileId"),
                               "profileName": p.get("profileName")} for p in rows],
        }, indent=2)
    # The command takes no set id: the target is the profile's own session set.
    current = _set_is_default(row)
    refusal = _apply_revision_refusal(
        row, revision, current,
        f"get_fix_session_set_configuration({fix_session_set_id}, view=\"Overrides\")"
        if current else f"get_fix_session_set_profile_details({profile_id}, revision="
                        f"{row.get('lastSavedRevision')})",
        f"save_fix_session_set_profile({fix_session_set_id}, {profile_id}, "
        f"{row.get('lastRevision')})")
    if refusal:
        return _refusal(refusal, profile={k: row.get(k) for k in _SET_PROFILE_KEYS})
    saved = None
    if current:
        saved = await _save_current_state(_SET_PROFILE + "/revision", row, revision)
        if saved and not saved.get("ok"):
            return json.dumps({"error": "the Cloud refused to save the staged edits of "
                                        "'Current state' - nothing was deployed", **saved},
                              indent=2)
    body = {"profileId": profile_id, "runName": run_name}
    result = await _post(_SET_PROFILE + "/schedule", body)
    if saved and isinstance(result, dict):
        result = {**result, "saved": {"revision": saved["revision"]}}
    return json.dumps(result, indent=2)


# A Skip with one of these messages changed nothing because nothing had to change; "marked as
# deleted" is a parameter of a symbol the same run takes out of the set. Any other Skip is a
# value the FIX server did not get: a malformed one, or a symbol the set does not serve.
_SET_NOTHING_TO_DO = ("is already set to", "is already absent in the configuration",
                      "Symbol sources are already set to",
                      "Symbol source parameter is marked as deleted")


def _set_result_kind(row: dict[str, Any]) -> str:
    if row.get("status") == "Success":
        return "applied"
    if row.get("status") == "Skip" and any(text in str(row.get("message") or "")
                                            for text in _SET_NOTHING_TO_DO):
        return "unchanged"
    return "notApplied"


@mcp.tool(title="FIX session sets: what a profile deployment changed", annotations=_READ_ONLY)
async def get_fix_session_set_apply_result(
    operation_id: str,
    statuses: list[str] | None = None,
    fix_symbols: list[str] | None = None,
    parameter_types: list[str] | None = None,
    skip: int = 0,
    take: int = 200,
) -> str:
    """Read what an apply of a FIX session set profile did to each parameter.

    Endpoint: POST fix-session-set/profile/schedule/result.

    `Completed` from get_operation_status says only that the run ended: single parameters
    can fail or be skipped inside it. Read this after every apply_fix_session_set_profile,
    once the operation is Completed or Failed - rows are written while the run goes.

    Args:
        operation_id: the operationId apply_fix_session_set_profile returned, or one of
            get_fix_session_set_past_runs.
        statuses: narrow to "Success", "Failed", "Skip"; default all.
        fix_symbols: narrow to FIX symbols containing one of these, letter case aside;
            "default" matches the set-wide parameters.
        parameter_types: narrow to API type names, e.g. ["BidMarkup"];
            "VirtualLiquidityPool" is the symbol's source.
        skip, take: page over the rows, take 1-1000.

    Returns {operationId, run{runName, componentId (the set id), profileId, operationType,
    triggered, executed}, counts{applied, unchanged, notApplied}, notApplied[], items[],
    metaData}; a row is {fixSymbol, parameterType, status, previousValue, newValue,
    message}.
      - applied: Success - the FIX server took it (a source row: the symbol was added,
        moved or removed).
      - unchanged: a Skip because nothing had to change ("is already set to", "already
        absent", a parameter of a symbol the same run removed).
      - notApplied: every Failed row and every other Skip. A malformed value is a Skip,
        and so is a parameter of a symbol the set does not serve ("Symbol source is not
        set."). Fix it, stage, save and apply again.
      - No newValue = the value was removed; no previousValue = there was none.
      - operationType other than ProfileExecution: an edit or an import, not an apply -
        Success there means written to the profile.
      - counts cover this page; the Cloud reads at most 1000 rows of an operation.
      - A value still not live: get_faq("fix_change_not_live").
      - No rows: no parameter reached yet, nothing to change, or not this client's id.
    """
    operation_id = operation_id.strip()
    if not _GUID.match(operation_id):
        return _refusal(f"{operation_id!r} is not an operation id (a GUID, as "
                        "apply_fix_session_set_profile returns it).")
    unknown = [s for s in statuses or [] if s not in _RESULT_STATUSES]
    if unknown:
        return _refusal(f"unknown status(es) {unknown}: the statuses are "
                        f"{', '.join(_RESULT_STATUSES)}.")
    types = [_set_type_name(t) or t for t in parameter_types or []]
    unknown = [t for t in types if t not in _SET_API_TYPES]
    if unknown:
        return _refusal(f"unknown parameter type(s) {unknown}.", types=list(_SET_API_TYPES))
    skip = max(0, skip)
    body: dict[str, Any] = {"operations": [operation_id], "skip": skip,
                            "take": max(1, min(take, 1000)), "sorting": "Asc"}
    if statuses:
        body["statuses"] = statuses
    if fix_symbols:
        body["fixSymbols"] = fix_symbols
    if types:
        body["parameterTypes"] = types
    result = await _post(_SET_PROFILE + "/schedule/result", body)
    _true_has_more(result, skip)
    rows = [r for r in (result.get("items") or []) if isinstance(r, dict)]
    items = [{"fixSymbol": r.get("fixSymbol") or "(default)",
              **{k: r[k] for k in ("parameterType", "status", "previousValue", "newValue",
                                   "message") if r.get(k) is not None}} for r in rows]
    kinds = [_set_result_kind(r) for r in rows]
    out: dict[str, Any] = {"operationId": operation_id}
    if rows:
        out["run"] = {k: rows[0].get(k) for k in ("runName", "componentId", "profileId",
                                                   "operationType", "triggered", "executed")}
        if any(r.get("operationType") != "ProfileExecution" for r in rows):
            out["note"] = ("this operation is not an apply (operationType): it edited, saved, "
                           "discarded or imported the profile. Success there means written to "
                           "the profile; nothing of it reached the FIX server.")
    out["counts"] = {kind: kinds.count(kind) for kind in ("applied", "unchanged", "notApplied")}
    out["notApplied"] = [item for item, kind in zip(items, kinds, strict=True)
                         if kind == "notApplied"]
    out["items"] = items
    out["metaData"] = result.get("metaData")
    if not rows and not skip:
        out["note"] = ("No rows: the run has not reached a parameter yet "
                       "(get_operation_status), it had nothing to change, or the id is not "
                       "an apply of this client.")
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: deployment history of profiles", annotations=_READ_ONLY)
async def get_fix_session_set_past_runs(
    fix_session_set_id: int | None = None,
    profile_id: int | None = None,
    statuses: list[str] | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    skip: int = 0,
    take: int = 20,
) -> str:
    """Read the past apply runs of FIX session set profiles.

    Endpoint: POST fix-session-set/profile/past-runs.

    Args:
        fix_session_set_id: one set (get_fix_session_sets `id`); omit for every set.
        profile_id: one profile (get_fix_session_set_profiles); omit for all.
        statuses: default all of Unknown, Pending, InProgress, Completed, Failed,
            Scheduled, Canceled, Disabled - the API requires the list.
        date_from, date_to: optional ISO UTC bounds on the run's start, e.g.
            "2026-10-15T00:00:00.000Z".
        skip, take: page (take 1-1000).

    Returns {items[], metaData, refs}; a run: operationId (for
    get_fix_session_set_apply_result), status, runName, createdBy, profileId,
    componentId (the set id), fixServerId (the FIX server's sender id), started,
    completed, progress.
      - Newest first, but a run that never started (`started` null: a schedule that
        waits or was deleted) can stand above newer ones: compare `started`.
      - Applies only: staged edits, saves and imports are not runs.
      - metaData.total stops at 1000; hasMore is computed here.
      - A set or profile id that does not exist, or is another client's: an empty list.
      - A PAT without an admin role sees only the runs its own user started.
      - status tells that the run ended, not that every parameter was applied.
      - A bare 500 with no date_from: see the error's hint.
    """
    unknown = [s for s in statuses or [] if s not in _RUN_STATUSES]
    if unknown:
        return _refusal(f"unknown status(es) {unknown}: the statuses are "
                        f"{', '.join(_RUN_STATUSES)}.")
    skip = max(0, skip)
    body: dict[str, Any] = {
        "skip": skip,
        "take": max(1, min(take, 1000)),
        "statuses": statuses or _RUN_STATUSES,
        "sorting": "Desc",
    }
    if fix_session_set_id is not None:
        body["components"] = [fix_session_set_id]
    if profile_id is not None:
        body["profiles"] = [profile_id]
    if date_from:
        body["from"] = {"type": "Absolute", "value": date_from}
    if date_to:
        body["to"] = {"type": "Absolute", "value": date_to}
    try:
        result = await _post(_SET_PROFILE + "/past-runs", body)
    except httpx.HTTPStatusError as exc:
        waiting = {"Pending", "Disabled", "Canceled"} & set(body["statuses"])
        if exc.response.status_code != 500 or date_from or not waiting:
            raise
        # One schedule with a time zone the Cloud cannot read can fail the whole answer. It never
        # started, so it drops out of any period.
        raise httpx.HTTPStatusError(
            f"{exc} | hint: a bare 500 here can come from one schedule whose stored time zone "
            "the Cloud cannot read; it fails the page whatever its status. Ask again with "
            f"date_from, or with statuses that leave out {', '.join(sorted(waiting))}",
            request=exc.request, response=exc.response) from None
    return json.dumps(_true_has_more(result, skip), indent=2)


# The default profile is stored under _SET_DEFAULT_STORED and shown as _SET_DEFAULT_TITLE. A
# rename of it, or another profile under either name, would leave the set without one clear
# default, so the tools refuse both.
_SET_DEFAULT_TITLE = "Current state"
_SET_DEFAULT_STORED = "__DEFAULT_PROFILE"
_SET_PROFILE_NAME_MAX = 255
_SET_PROFILE_KEYS = ("profileId", "profileName", "lastRevision", "lastSavedRevision", "created")


def _set_is_default(profile: dict[str, Any]) -> bool:
    return str(profile.get("profileName") or "").strip().lower() in (
        _SET_DEFAULT_TITLE.lower(), _SET_DEFAULT_STORED.lower())


async def _set_profile_among(set_id: int, profile_id: int
                             ) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """(the profile's row, every profile row of the set, error) for a profile of set_id."""
    profiles = await _post(_SET_PROFILE + "/all", {"fixSessionSetId": set_id})
    rows = [p for p in profiles.get("items") or [] if isinstance(p, dict)] \
        if isinstance(profiles, dict) else []
    match = next((p for p in rows if str(p.get("profileId")) == str(profile_id)), None)
    if match is None:
        names = ", ".join(f"{p.get('profileId')} ({p.get('profileName')})" for p in rows)
        return {}, rows, (f"profile {profile_id} is not a profile of session set {set_id}; "
                          f"its profiles: {names or 'none'}.")
    return match, rows, ""


def _set_profile_name_error(name: Any, rows: list[dict[str, Any]], own_id: Any = None) -> str:
    """Why `name` cannot name a profile of the set whose profiles are `rows`, or ""."""
    if not isinstance(name, str) or not name.strip():
        return "the profile name is empty."
    name = name.strip()
    if len(name) > _SET_PROFILE_NAME_MAX:
        return f"the profile name is longer than {_SET_PROFILE_NAME_MAX} characters."
    if name.lower() in (_SET_DEFAULT_TITLE.lower(), _SET_DEFAULT_STORED.lower()):
        return (f"{name!r} is the name of the default profile: the Cloud would read a profile "
                "of that name as the set's current state.")
    twin = next((p for p in rows if str(p.get("profileName") or "").lower() == name.lower()
                 and str(p.get("profileId")) != str(own_id)), None)
    if twin:
        return (f"profile {twin.get('profileId')} of this set is already named "
                f"{twin.get('profileName')!r}; the Cloud would accept a second one.")
    return ""


def _set_stored_row(row: dict[str, Any]) -> dict[str, Any]:
    """One stored symbol row of profile/details as {fixSymbol, source?, parameters, removed?}."""
    out: dict[str, Any] = {"fixSymbol": row.get("fixSymbol")}
    source = row.get("sourceParameter")
    if isinstance(source, dict):
        out["source"] = "removed" if source.get("markedAsDeleted") else source.get("value")
    out.update(_set_stored_parameters(row.get("parameters")))
    return out


def _set_stored_parameters(parameters: Any) -> dict[str, Any]:
    """Stored parameters as {parameters: {type: value}, removed: [types marked as deleted]}."""
    rows = [p for p in parameters or [] if isinstance(p, dict)]
    out: dict[str, Any] = {"parameters": {str(p.get("parameterType")): p.get("value")
                                          for p in rows if not p.get("markedAsDeleted")}}
    removed = [str(p.get("parameterType")) for p in rows if p.get("markedAsDeleted")]
    if removed:
        out["removed"] = removed
    return out


@mcp.tool(title="FIX session sets: a profile's own changes at one revision", annotations=_READ_ONLY)
async def get_fix_session_set_profile_details(
    profile_id: int,
    revision: int | None = None,
    fix_symbol_search: str | None = None,
    take: int = 100,
    verbose: bool = False,
) -> str:
    """Read what a FIX session set profile stores at one revision: its own changes.

    Endpoint: POST fix-session-set/profile/details. Needs no set id.

    A profile stores a copy of the set's configuration (the base) and its own changes
    over it. An apply deploys the changes only, so `changes` is what
    apply_fix_session_set_profile would send; on "Current state" it is the edits not
    applied yet. For the values as the portal shows them, base and changes merged, read
    get_fix_session_set_configuration.

    Args:
        profile_id: the profile (get_fix_session_set_profiles).
        revision: a revision of that profile; omitted = the newest one, staged edits
            included (the Cloud's contract says "the latest saved": it is not). An
            earlier revision stays readable after a save, a discard or a reset.
        fix_symbol_search: keep the symbol rows whose FIX symbol contains this, letter
            case aside; with it the matching base rows are returned too (`base`).
        take: most symbol rows returned per list, 1-1000.
        verbose: True = the Cloud's whole answer, the base of every symbol included.

    Returns {profile{profileId, profileName, lastRevision, lastSavedRevision, created},
    revision, isDefault, changes{defaults{parameters, removed?}, symbols[{fixSymbol,
    source?, parameters, removed?}], matchingEngines[]}, baseCounts{symbols, defaults,
    matchingEngines}[, base[], truncated]}. source "removed" = the symbol leaves the set.
    404 "Profile with id=N not found" = a revision that is not this profile's, a deleted
    profile or a bridge's; an id no profile has is a bare 500 when no revision is given
    (the error's hint says so); 403 "No access" = another client's.
    """
    if revision is not None and (not _is_int(revision) or revision < 1):
        return _refusal("revision must be a whole number of 1 or more.")
    body: dict[str, Any] = {"profileId": profile_id}
    if revision is not None:
        body["revision"] = revision
    try:
        result = await _post(_SET_PROFILE + "/details", body)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 500 or revision is not None:
            raise
        # Without a revision the Cloud answers an unknown profile with a bare 500.
        raise httpx.HTTPStatusError(
            f"{exc} | hint: a bare 500 on this read means no profile has the id {profile_id} "
            "(get_fix_session_set_profiles lists a set's profiles)",
            request=exc.request, response=exc.response) from None
    if verbose or not isinstance(result, dict):
        return json.dumps(result, indent=2)
    profile = result.get("profile") if isinstance(result.get("profile"), dict) else {}
    stored = result.get("configuration") if isinstance(result.get("configuration"), dict) else {}
    take = max(1, min(take, 1000))
    wanted = (fix_symbol_search or "").strip().lower()

    def rows_of(key: str) -> list[dict[str, Any]]:
        return [r for r in stored.get(key) or [] if isinstance(r, dict)
                and wanted in str(r.get("fixSymbol") or "").lower()]

    changed = rows_of("symbolParameterOverrides")
    out: dict[str, Any] = {
        "profile": {k: profile.get(k) for k in _SET_PROFILE_KEYS},
        "revision": revision if revision is not None else profile.get("lastRevision"),
        "isDefault": _set_is_default(profile),
        "changes": {
            "defaults": _set_stored_parameters(stored.get("defaultParameterOverrides")),
            "symbols": [_set_stored_row(r) for r in changed[:take]],
            "matchingEngines": stored.get("matchingEngineOverrides") or [],
        },
        "baseCounts": {"symbols": len(stored.get("symbolParameters") or []),
                       "defaults": len(stored.get("defaultParameters") or []),
                       "matchingEngines": len(stored.get("matchingEngines") or [])},
    }
    truncated = len(changed) > take
    if wanted:
        base = rows_of("symbolParameters")
        out["base"] = [_set_stored_row(r) for r in base[:take]]
        truncated = truncated or len(base) > take
    if truncated:
        out["truncated"] = (f"more than {take} symbol rows match: narrow fix_symbol_search or "
                            "raise take")
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: copy a profile", annotations=_CLOUD_WRITE)
async def clone_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    name: str,
    revision: int | None = None,
) -> str:
    """Create a FIX session set profile as a copy of one the set already has.

    Endpoint: POST fix-session-set/profile/clone - the only way to create a profile.

    The copy belongs to the same session set, holds what the source held at `revision`
    and is saved at once. A profile is a set of changes over the running configuration:
    a copy of "Current state" with nothing staged holds no change, and applying it
    changes nothing. Edit the copy with the parameter tools, save, then apply or
    schedule it. Nothing reaches the FIX server here.

    Args:
        fix_session_set_id: the set (get_fix_session_sets `id`).
        profile_id: the profile to copy, one of that set (get_fix_session_set_profiles).
        name: the copy's name, 1-255 characters. Refused here: "Current state", and a
            name another profile of the set has (the Cloud would take both).
        revision: the revision to copy; omitted = the source's lastSavedRevision, so
            edits staged and not saved are left out (`stagedLeftOut`). Pass its
            lastRevision to take them along - in the copy they are saved content.

    Returns {cloned: true, source{profileId, profileName, revision[, stagedLeftOut]},
    profile{profileId, profileName, lastRevision, lastSavedRevision, created}}; or
    {error, httpStatus, body} when the Cloud refused (404 = `revision` is not a revision
    of that profile). A profile of another set, or a refused name: {error}, nothing sent.
    """
    source, rows, error = await _set_profile_among(fix_session_set_id, profile_id)
    error = error or _set_profile_name_error(name, rows)
    if error:
        return _refusal(error)
    if revision is None:
        revision = source.get("lastSavedRevision")
    if not _is_int(revision) or revision < 1:
        return _refusal(f"profile {profile_id} has no saved revision to copy: pass revision "
                        "(a whole number of 1 or more).")
    # Both are always sent: without a name the copy would take the source's stored one.
    result = await _post_status(_SET_PROFILE + "/clone",
                                {"profileId": profile_id, "revision": revision,
                                 "profileName": name.strip()})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the copy - no profile was created",
                           **result}, indent=2)
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    made = body.get("profile") if isinstance(body.get("profile"), dict) else {}
    origin: dict[str, Any] = {"profileId": profile_id, "profileName": source.get("profileName"),
                              "revision": revision}
    last = source.get("lastRevision")
    if _is_int(last) and revision < last:
        origin["stagedLeftOut"] = (f"the source's newest revision is {last}: what changed "
                                   f"in it after {revision} is not in the copy")
    return json.dumps({"cloned": True, "source": origin,
                       "profile": {k: made.get(k) for k in _SET_PROFILE_KEYS}}, indent=2)


@mcp.tool(title="FIX session sets: rename a profile", annotations=_CLOUD_WRITE)
async def rename_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    name: str,
) -> str:
    """Rename a FIX session set profile; "Current state" keeps its name.

    Endpoint: POST fix-session-set/profile. The name is all it changes: the profile's
    content, revisions and schedules stay.

    Args:
        fix_session_set_id: the set (get_fix_session_sets `id`).
        profile_id: a profile of that set (get_fix_session_set_profiles).
        name: the new name, 1-255 characters. Refused here: "Current state", and a name
            another profile of the set has.

    Returns {renamed: true, before, profile{profileId, profileName, ...}[, warning]};
    {renamed: false, note} when the name is the same. Refused here with {error}, nothing
    sent:
      - the default profile: the Cloud would rename it, stop reading it as the set's
        current state and create another on the next configuration read;
      - a change of letter case only: the Cloud answers 200 and keeps the old name;
      - a profile of another set.
    """
    profile, rows, error = await _set_profile_among(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    old = str(profile.get("profileName") or "")
    if _set_is_default(profile):
        return _refusal(f"profile {profile_id} is {old!r}, the set's default profile: renamed, "
                        "it would stop being the default and the Cloud would create another. "
                        "Copy it under a name instead (clone_fix_session_set_profile).")
    error = _set_profile_name_error(name, rows, own_id=profile_id)
    if error:
        return _refusal(error)
    name = name.strip()
    if name == old:
        return json.dumps({"renamed": False,
                           "note": f"profile {profile_id} is already named {old!r}. Nothing "
                                   "was sent."}, indent=2)
    if name.lower() == old.lower():
        return _refusal(f"{name!r} differs from {old!r} in letter case only: the Cloud "
                        "compares the names without case and would keep the old one. Rename "
                        "it to another name first.")
    result = await _post_status(_SET_PROFILE, {"profileId": profile_id, "name": name})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the rename", **result}, indent=2)
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    out: dict[str, Any] = {"renamed": True, "before": old,
                           "profile": {k: body.get(k) for k in _SET_PROFILE_KEYS}}
    if body.get("profileName") != name:
        out["warning"] = (f"the Cloud stored {body.get('profileName')!r}, not {name!r}: read "
                          "get_fix_session_set_profiles before using the name")
    return json.dumps(out, indent=2)


async def _set_profile_schedules(profile_id: int) -> tuple[list[dict[str, Any]], str]:
    """(the schedules that hold the profile, as {operationId, runName, status, cron}; why
    they could not be read, or "")."""
    try:
        listed = await _post(_SET_PROFILE + "/schedule/list",
                             {"profiles": [profile_id], "skip": 0, "take": 1000})
    except httpx.HTTPStatusError as exc:
        return [], f"the schedules could not be read (HTTP {exc.response.status_code})"
    found: list[dict[str, Any]] = []
    for group in listed.get("items") or [] if isinstance(listed, dict) else []:
        for entry in (group.get("profiles") or []) if isinstance(group, dict) else []:
            if isinstance(entry, dict) and str(entry.get("profileId")) == str(profile_id):
                trigger = entry.get("trigger") if isinstance(entry.get("trigger"), dict) else {}
                found.append({"operationId": group.get("operationId"),
                              "runName": entry.get("runName"), "status": entry.get("status"),
                              "cron": trigger.get("cron")})
    return found, ""


@mcp.tool(title="FIX session sets: delete a profile and its schedules", annotations=_CLOUD_WRITE)
async def delete_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    confirm: bool = False,
) -> str:
    """Delete a named FIX session set profile and its schedules; dry run first.

    Endpoint: DELETE fix-session-set/profile. CANNOT BE UNDONE: the API has no way to
    bring a profile back. Without confirm=True the tool only reads and returns what
    would go: nothing is sent. Show that to the user, and pass confirm=True only after
    their explicit yes.

    The running FIX server is not touched: what the profile applied earlier stays
    applied. The Cloud removes with it the profile's schedules that the PAT's user may
    see - all of them for an administrator, otherwise the user's own. The runs it made
    stay in get_fix_session_set_past_runs.

    Args:
        fix_session_set_id: the set (get_fix_session_sets `id`).
        profile_id: a profile of that set (get_fix_session_set_profiles).
        confirm: False (the default) = dry run; True = delete.

    Returns, dry run: {dryRun, profile, staged, schedules[{operationId, runName, status,
    cron}], toDelete[, schedulesNotRead]} - staged true = edits not saved would go too.
    Returns, confirm=True: {deleted: true, profile, schedulesBefore[], profilesLeft[]}; or
    {error, httpStatus, body} when the Cloud refused.
    Refused here with {error}, nothing sent: the default profile ("Current state" - the
    Cloud would delete it, with every staged edit, and build a new one on the next read),
    and a profile of another set.
    """
    profile, _, error = await _set_profile_among(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    if _set_is_default(profile):
        return _refusal(f"profile {profile_id} is {profile.get('profileName')!r}, the set's "
                        "default profile: it is the set's configuration, not a profile to "
                        "delete. To drop its staged edits: "
                        "discard_fix_session_set_profile_changes.")
    kept = {k: profile.get(k) for k in _SET_PROFILE_KEYS}
    schedules, not_read = await _set_profile_schedules(profile_id)
    if not confirm:
        plan: dict[str, Any] = {
            "dryRun": True, "profile": kept,
            "staged": profile.get("lastRevision") != profile.get("lastSavedRevision"),
            "schedules": schedules,
            "toDelete": f"delete_fix_session_set_profile({fix_session_set_id}, {profile_id}, "
                        "confirm=True)" + _ASK_BEFORE_DELETE}
        if not_read:
            plan["schedulesNotRead"] = not_read
        return json.dumps(plan, indent=2)
    result = await _delete_status(_SET_PROFILE, {"profileId": profile_id})
    _, left, _ = await _set_profile_among(fix_session_set_id, profile_id)
    if not result["ok"]:
        # An error can come after the profile is deleted, while its schedules are removed.
        listed = any(str(p.get("profileId")) == str(profile_id) for p in left)
        return json.dumps({"error": "the Cloud answered an error to the delete"
                                    + ("" if listed else " - but the profile is no longer "
                                       "listed: it was deleted, and its schedules may not be"),
                           **result, "stillListed": listed}, indent=2)
    out: dict[str, Any] = {
        "deleted": True, "profile": kept, "schedulesBefore": schedules,
        "profilesLeft": [{"profileId": p.get("profileId"), "profileName": p.get("profileName")}
                         for p in left]}
    if any(str(p.get("profileId")) == str(profile_id) for p in left):
        out["warning"] = "the Cloud answered success, but the profile is still listed"
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: empty a profile to the running configuration",
          annotations=_CLOUD_WRITE)
async def reset_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    confirm: bool = False,
) -> str:
    """Empty a FIX session set profile to the running configuration; dry run first.

    Endpoint: POST fix-session-set/profile/reset. Without confirm=True the tool only
    reads and returns what would go: nothing is sent.

    The running FIX server is not touched. The profile gets a new revision that is the
    FIX server's current configuration with no change of the profile's own, and the
    Cloud saves it at once: every change the profile held, saved or staged, leaves its
    newest revision, and applying it then changes nothing. The earlier revisions stay
    readable, so the content can be brought back as a new profile:
    clone_fix_session_set_profile with the old revision (`recover` names it).

    On a named profile this drops its whole content. On "Current state" it drops the
    staged edits, as discard_fix_session_set_profile_changes does, and renews its base.

    Args:
        fix_session_set_id: the set (get_fix_session_sets `id`).
        profile_id: a profile of that set (get_fix_session_set_profiles).
        confirm: False (the default) = dry run; True = reset.

    Returns, dry run: {dryRun, profile, staged, holds{defaults, symbols,
    matchingEngines}, toReset} - holds = how many changes the newest revision carries.
    Returns, confirm=True: {reset: true, before{lastRevision, lastSavedRevision}, profile,
    recover}; or {error, httpStatus, body} when the Cloud refused. A profile of another
    set: {error}, nothing sent.
    """
    profile, _, error = await _set_profile_among(fix_session_set_id, profile_id)
    if error:
        return _refusal(error)
    last, saved = profile.get("lastRevision"), profile.get("lastSavedRevision")
    if not _is_int(last):
        return _refusal(f"profile {profile_id} has no revision to reset.")
    kept = {k: profile.get(k) for k in _SET_PROFILE_KEYS}
    if not confirm:
        details = await _post(_SET_PROFILE + "/details",
                              {"profileId": profile_id, "revision": last})
        stored = details.get("configuration") if isinstance(details, dict) else None
        stored = stored if isinstance(stored, dict) else {}
        return json.dumps({
            "dryRun": True, "profile": kept, "staged": last != saved,
            "holds": {"defaults": len(stored.get("defaultParameterOverrides") or []),
                      "symbols": len(stored.get("symbolParameterOverrides") or []),
                      "matchingEngines": len(stored.get("matchingEngineOverrides") or [])},
            "toReset": f"reset_fix_session_set_profile({fix_session_set_id}, {profile_id}, "
                       "confirm=True)"}, indent=2)
    # The new revision is built from the FIX server's configuration, whatever revision is
    # named.
    result = await _post_status(_SET_PROFILE + "/reset",
                                {"profileId": profile_id, "revision": last})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the reset - the profile is as it was",
                           **result}, indent=2)
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    after = body.get("profile") if isinstance(body.get("profile"), dict) else {}
    return json.dumps({
        "reset": True, "before": {"lastRevision": last, "lastSavedRevision": saved},
        "profile": {k: after.get(k) for k in _SET_PROFILE_KEYS},
        "recover": f"clone_fix_session_set_profile({fix_session_set_id}, {profile_id}, "
                   f"name=<new name>, revision={last}) copies what the profile held before"},
        indent=2)


# --- Schedules of a session-set profile ---------------------------------------------------
# A schedule is an operation that waits: its trigger's cron is five fields for a recurring
# run, or "minute hour day month ? year" for one run at that wall-clock time, as the portal
# sends it.
_SET_SCHEDULE = _SET_PROFILE + "/schedule"
_CRON_FIELD = re.compile(r"^[0-9A-Za-z*/,?#\-]+$")
_RUN_AT = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::00)?$")
# The time zones the Cloud supports, and UTC. A zone outside this list is never sent: a
# schedule in a zone the Cloud does not know cannot run. A zone the Cloud adds later is
# refused here until the list is taken again.
_SCHEDULE_ZONE_NAMES = (
    "UTC",
    "Africa/Bissau", "Africa/Casablanca", "Atlantic/Reykjavik", "Etc/UTC", "Europe/Dublin",
    "Europe/Lisbon", "Europe/London", "Africa/Cairo", "Europe/Amsterdam", "Europe/Frankfurt",
    "Europe/Madrid", "Europe/Paris", "Europe/Stockholm", "Africa/Nairobi", "Asia/Baghdad",
    "Asia/Beirut", "Asia/Damascus", "Asia/Istanbul", "Asia/Jerusalem", "Asia/Kuwait",
    "Europe/Athens", "Europe/Helsinki", "Europe/Istanbul", "Europe/Moscow", "Europe/Tallinn",
    "Asia/Baku", "Asia/Dubai", "Asia/Muscat", "Asia/Tbilisi", "Europe/Samara", "Asia/Kabul",
    "Asia/Tehran", "Asia/Ashgabat", "Asia/Karachi", "Asia/Tashkent", "Asia/Yekaterinburg",
    "Asia/Kolkata", "Asia/Kathmandu", "Asia/Dhaka", "Asia/Urumqi", "Asia/Rangoon", "Asia/Yangon",
    "Asia/Bangkok", "Asia/Barnaul", "Asia/Jakarta", "Asia/Novosibirsk", "Asia/Hong_Kong",
    "Asia/Kuala_Lumpur", "Asia/Shanghai", "Asia/Singapore", "Australia/Perth", "Australia/Eucla",
    "Asia/Pyongyang", "Asia/Seoul", "Asia/Tokyo", "Asia/Yakutsk", "Australia/Adelaide",
    "Australia/Darwin", "Asia/Vladivostok", "Australia/Canberra", "Australia/Melbourne",
    "Australia/Sydney", "Australia/Lord_Howe", "Asia/Magadan", "Pacific/Norfolk", "Asia/Anadyr",
    "Pacific/Auckland", "Pacific/Fiji", "Pacific/Chatham", "Pacific/Tongatapu",
    "Pacific/Kiritimati", "Atlantic/Cape_Verde", "America/Miquelon", "Canada/Newfoundland",
    "America/Araguaina", "America/Argentina/Buenos_Aires", "America/Argentina/San_Juan",
    "America/Fortaleza", "America/Montevideo", "America/Caracas", "America/Havana",
    "America/Manaus", "America/New_York", "America/Bogota", "America/Lima", "America/Mexico_City",
    "America/Monterrey", "America/Chihuahua", "America/Mazatlan", "America/Los_Angeles",
    "America/Tijuana", "America/Vancouver", "America/Anchorage", "America/Yakutat", "America/Atka",
    "Pacific/Gambier", "Pacific/Marquesas", "Pacific/Honolulu", "Pacific/Rarotonga", "Pacific/Samoa",
)
_SCHEDULE_ZONES = {name.lower(): name for name in _SCHEDULE_ZONE_NAMES}
# The widest offsets a time zone has from UTC, for a zone this computer cannot resolve.
_ZONE_AHEAD, _ZONE_BEHIND = timedelta(hours=14), timedelta(hours=12)


# A name of the Cloud's list that is not an IANA zone: the Cloud reads it as this one.
_ZONE_ALIASES = {"Europe/Frankfurt": "Europe/Berlin"}


def _zone_info(zone: str) -> Any:
    """The time zone data of `zone` (a tzinfo), or None when this computer has none."""
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(_ZONE_ALIASES.get(zone, zone))
    except Exception:  # noqa: BLE001 - no time zone data here (Windows without tzdata)
        return None


def _zone_now(zone: str) -> tuple[datetime, datetime]:
    """(the earliest, the latest) wall-clock time it can be in `zone` now. The two are equal
    when the zone is UTC or this computer's time zone data has it; without that data they
    are the widest any zone can be from UTC."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if zone == "UTC":
        return now, now
    info = _zone_info(zone)
    if info is None:
        return now - _ZONE_BEHIND, now + _ZONE_AHEAD
    local = datetime.now(info).replace(tzinfo=None)
    return local, local


def _clock_change(when: datetime, zone: str) -> str | None:
    """How the clocks of `zone` treat the wall-clock time `when`: "" - it happens once;
    "skipped" - the clocks are set forward over it, so it never happens; "repeated" - they
    are set back over it, so it happens twice; None - this computer has no time zone data
    to tell."""
    if zone in ("UTC", "Etc/UTC"):
        return ""
    info = _zone_info(zone)
    if info is None:
        return None
    first, second = when.replace(tzinfo=info, fold=0), when.replace(tzinfo=info, fold=1)
    if first.utcoffset() == second.utcoffset():
        return ""
    there_and_back = first.astimezone(timezone.utc).astimezone(info).replace(tzinfo=None)
    return "repeated" if there_and_back == when else "skipped"


def _exact_date(cron: Any) -> datetime | None:
    """The wall-clock time of a cron the Cloud reads as one exact date, or None for a
    recurring one: six fields ending with a year, or seven with seconds first."""
    fields = str(cron or "").split()
    if len(fields) not in (6, 7):
        return None
    try:
        minute, hour, day, month = (int(f) for f in fields[-6:-2])
        year = int(fields[-1])
        return datetime(year, month, day, hour, minute) if year >= 2000 else None
    except ValueError:
        return None


def _schedule_trigger(cron: Any, run_at: Any, zone: Any) -> tuple[dict[str, str], str]:
    """({cron, timezone} of a schedule, error). Exactly one of cron and run_at is given."""
    if bool(cron) == bool(run_at):
        return {}, ("give cron (a recurring run) or run_at (one run), one of the two. To run "
                    "a profile now: apply_fix_session_set_profile.")
    zone = _SCHEDULE_ZONES.get(str(zone or "").strip().lower(), "")
    if not zone:
        return {}, ("timezone must be one of the zones the Cloud supports - UTC, or an IANA "
                    "name such as Europe/London or Asia/Dubai (`zones` lists them). The Cloud "
                    "reads the cron and run_at as wall-clock time there.")
    if cron:
        fields = str(cron).split()
        if len(fields) != 5 or not all(_CRON_FIELD.match(f) for f in fields):
            return {}, ("cron must have five fields - minute hour day-of-month month "
                        "day-of-week, e.g. '30 23 * * *'. One run at a date goes into run_at.")
        return {"cron": " ".join(fields), "timezone": zone}, ""
    match = _RUN_AT.match(str(run_at).strip())
    try:
        when = datetime(*(int(part) for part in match.groups())) if match else None
    except ValueError:
        when = None
    if when is None or when.year < 2000:
        return {}, ("run_at must be a date and time to the minute, YYYY-MM-DDTHH:MM - the "
                    "wall-clock time in `timezone`.")
    # A wall-clock time the zone's clocks skip or repeat has no single UTC time: the Cloud
    # does not take it.
    change = _clock_change(when, zone)
    if change is None:
        return {}, (f"this computer has no time zone data to place {run_at} in {zone}: give "
                    "run_at in UTC.")
    if change:
        return {}, (f"run_at {run_at} is a time the clocks of {zone} "
                    + ("are set forward over, so it never comes" if change == "skipped" else
                       "are set back over, so it comes twice")
                    + ": give a time outside that hour, or run_at in UTC.")
    if when <= _zone_now(zone)[1] + timedelta(minutes=1):
        return {}, (f"run_at {run_at} is not in the future in {zone}: a past date is no "
                    "schedule.")
    return {"cron": f"{when.minute} {when.hour} {when.day} {when.month} ? {when.year}",
            "timezone": zone}, ""


async def _schedule_groups(body: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """(the schedules of one page as the tools return them, the Cloud's answer).

    A schedule is one group of schedule/list: {operationId, profiles[]}. Each profile entry
    gets its profile's name and its set's sessions from the answer's refs; the refs
    themselves are not returned.
    """
    listed = await _post(_SET_SCHEDULE + "/list", body)
    refs = listed.get("refs") if isinstance(listed.get("refs"), dict) else {}
    names = {str(p.get("profileId")): p.get("profileName")
             for p in refs.get("profiles") or [] if isinstance(p, dict)}
    sessions = {str(c.get("takerId")): c.get("name")
                for c in refs.get("components") or [] if isinstance(c, dict)}
    groups: list[dict[str, Any]] = []
    for group in listed.get("items") or []:
        if not isinstance(group, dict):
            continue
        entries = []
        for entry in group.get("profiles") or []:
            if not isinstance(entry, dict):
                continue
            trigger = entry.get("trigger") if isinstance(entry.get("trigger"), dict) else {}
            row = {
                "operationId": entry.get("operationId"),
                "profileId": entry.get("profileId"),
                "profileName": names.get(str(entry.get("profileId"))),
                "fixSessionSetId": entry.get("componentId"),
                "sessions": sessions.get(str(entry.get("componentId"))),
                "runName": entry.get("runName"), "status": entry.get("status"),
                "cron": trigger.get("cron"), "timezone": trigger.get("timezone"),
                **{k: entry.get(k) for k in ("scheduleInterval", "nextExecution",
                                             "previousExecution", "lastExecutedOperationId",
                                             "created", "createdBy")}}
            when = _exact_date(trigger.get("cron"))
            if when is not None:
                row["runAt"] = when.isoformat(timespec="minutes")
            entries.append({k: v for k, v in row.items() if v is not None})
        groups.append({"operationId": group.get("operationId"), "profiles": entries})
    return groups, listed


async def _schedule_by_id(operation_id: str) -> tuple[dict[str, Any] | None, bool]:
    """(the schedule that holds operation_id, whether the id is the whole schedule's).

    The id of a schedule made for several profiles is their parent operation; each profile
    entry has an id of its own, which acts on that entry alone. Read page by page.
    """
    wanted = operation_id.lower()
    offset = 0
    while offset <= _MAX_SKIP:
        groups, listed = await _schedule_groups({"skip": offset, "take": 1000})
        for group in groups:
            if str(group.get("operationId")).lower() == wanted:
                return group, True
            if any(str(e.get("operationId")).lower() == wanted for e in group["profiles"]):
                return group, False
        page = len(listed.get("items") or [])
        offset += page
        if page < 1000:
            break
    return None, False


def _schedule_id_refusal(operation_id: Any) -> tuple[str, str]:
    """(the id trimmed, the refusal for one that is no GUID or "")."""
    text = str(operation_id or "").strip()
    if not _GUID.match(text):
        return text, _refusal(f"{operation_id!r} is not a schedule id (a GUID - operationId "
                              "of get_fix_session_set_schedules).")
    return text, ""


# The tools send only an id the schedule list has.
_NOT_A_SCHEDULE = ("it is not among the schedules this PAT sees (get_fix_session_set_schedules): "
                   "deleted already, another user's, or the id of an apply, which is not a "
                   "schedule.")


@mcp.tool(title="FIX session sets: list the profile schedules", annotations=_READ_ONLY)
async def get_fix_session_set_schedules(
    fix_session_set_id: int | None = None,
    profile_id: int | None = None,
    skip: int = 0,
    take: int = 100,
) -> str:
    """List the schedules of FIX session set profiles: what fires when, on or off.

    Endpoint: POST fix-session-set/profile/schedule/list.

    A schedule applies a profile's saved revision to its session set when it fires -
    once at a date, or on a cron. Made by schedule_fix_session_set_profile or on the
    portal.

    Args:
        fix_session_set_id: only the schedules of this set (get_fix_session_sets `id`).
        profile_id: only the schedules that hold this profile.
        skip, take: page over the schedules, take 1-1000.

    Returns {items: [{operationId, profiles: [{operationId, profileId, profileName,
    fixSessionSetId, sessions, runName, status, cron, timezone[, runAt], scheduleInterval,
    nextExecution, previousExecution, lastExecutedOperationId, created, createdBy}]}],
    metaData{total, hasMore}}.
      - operationId of an item is the schedule: pass it to the enable / delete tools. A
        schedule made for several profiles lists each with an id of its own.
      - status Pending = on, it will fire; Disabled = kept, it will not fire.
      - cron: five fields = recurring, in `timezone`; with a year = one run (`runAt`).
        No cron = an apply waiting to start, not a schedule.
      - nextExecution is UTC; the Cloud leaves it empty for a five-field cron.
      - lastExecutedOperationId feeds get_fix_session_set_apply_result.
      - A PAT without an admin role sees the schedules its own user made. hasMore is
        computed here.
      - A schedule that switched nothing: get_faq("fix_schedule_did_not_run").
    """
    skip = max(0, skip)
    body: dict[str, Any] = {"skip": skip, "take": max(1, min(take, 1000))}
    if fix_session_set_id is not None:
        body["components"] = [fix_session_set_id]
    if profile_id is not None:
        body["profiles"] = [profile_id]
    groups, listed = await _schedule_groups(body)
    out = _true_has_more({"items": groups, "metaData": listed.get("metaData")}, skip)
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: schedule a profile to be applied later",
          annotations=_CLOUD_WRITE)
async def schedule_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    cron: str | None = None,
    run_at: str | None = None,
    timezone: str = "UTC",
    run_name: str = "MCP schedule",
    more_profiles: list[dict[str, int]] | None = None,
    operation_id: str | None = None,
    not_listed: bool = False,
) -> str:
    """Schedule a FIX profile once or by cron; see get_recipe("fix_profile_schedule").

    POST fix-session-set/profile/schedule[-multiple]. The schedule is ON at once.

    WHEN IT FIRES the Cloud applies the profile's saved revision of that moment to the
    running FIX server, with nobody approving it then; a cron does it at every firing.
    ASK FIRST: show the user what it changes (get_fix_session_set_profile_details) and
    when, and call only after their explicit yes. To stop it:
    set_fix_session_set_schedule_enabled(operationId, False), or
    delete_fix_session_set_schedule.

    Args:
        fix_session_set_id, profile_id: the set and a NAMED profile of it; "Current
            state" cannot be scheduled (make a copy: clone_fix_session_set_profile).
        cron: a recurring run - five fields, minute hour day-of-month month
            day-of-week, e.g. "30 23 * * 5". Or:
        run_at: one run - "YYYY-MM-DDTHH:MM", in the future. Give one of the two.
        timezone: the zone cron and run_at are wall-clock time in - UTC (default) or
            an IANA name the Cloud supports, e.g. "Europe/London"; a refusal lists them.
        run_name: label of the schedule and of its runs.
        more_profiles: profiles of other sets to fire together, as
            [{"fix_session_set_id": .., "profile_id": ..}]: one schedule, enabled,
            disabled and deleted as a whole.
        operation_id: CHANGE this one-profile schedule: it keeps its id and gets the
            profile, trigger and run_name given here.
        not_listed: True = send operation_id although the schedule list lacks it or
            cannot be read. Only for an id known to be a schedule.

    Returns {scheduled: true, operationId, trigger{cron, timezone}, schedule[,
    changed]}; `schedule` is read back. Or {error, httpStatus, body[, leftBehind]} when
    the Cloud refused - leftBehind = schedules of that name it listed afterwards: delete
    them. Refused here, nothing sent: a profile of another set, the default profile, a
    cron of another shape, a past run_at, a run_at in a clock change of the zone, a
    zone outside the Cloud's list.
    """
    trigger, error = _schedule_trigger(cron, run_at, timezone)
    if error:
        return _refusal(error, **({"zones": list(_SCHEDULE_ZONE_NAMES)}
                                  if error.startswith("timezone") else {}))
    run_name = str(run_name or "").strip()
    if not run_name:
        return _refusal("run_name is empty: the Cloud requires it.")
    edit_notes: list[str] = []
    if operation_id is not None:
        # The id must be a listed schedule of one profile; not_listed is for a schedule the
        # list cannot show.
        operation_id, error = _schedule_id_refusal(operation_id)
        if error:
            return error
        if more_profiles:
            return _refusal("operation_id changes a schedule of one profile: a schedule of "
                            "several is deleted and made anew.")
        try:
            listed, _ = await _schedule_by_id(operation_id)
            unread = ""
        except httpx.HTTPError as exc:
            listed, unread = None, str(exc)[:300]
        if listed is not None and len(listed["profiles"]) > 1:
            return _refusal(f"schedule {operation_id} holds several profiles: delete it "
                            "(delete_fix_session_set_schedule) and make it anew.")
        if listed is None and not not_listed:
            return _refusal(
                (f"the schedule list could not be read ({unread})" if unread else
                 f"{operation_id} is not in the schedule list (get_fix_session_set_schedules)")
                + ": nothing was sent. not_listed=True sends it - only for an id known to be "
                  "a schedule.")
        if listed is None:
            edit_notes.append("the schedule was not in the list before the change"
                              + (f" (the list answered: {unread})" if unread else ""))
    pairs = [(fix_session_set_id, profile_id)]
    for extra in more_profiles or []:
        if not isinstance(extra, dict) or set(extra) != {"fix_session_set_id", "profile_id"}:
            return _refusal("more_profiles takes entries of exactly "
                            '{"fix_session_set_id": .., "profile_id": ..}.')
        pairs.append((extra["fix_session_set_id"], extra["profile_id"]))
    if len({str(p) for _, p in pairs}) != len(pairs):
        return _refusal("a profile is named twice.")
    notes: list[str] = []
    for set_id, pid in pairs:
        profile, _, error = await _set_profile_among(set_id, pid)
        if error:
            return _refusal(error)
        if _set_is_default(profile):
            return _refusal(f"profile {pid} is {profile.get('profileName')!r}, the default "
                            "profile of its set: it cannot be scheduled. Copy it "
                            "(clone_fix_session_set_profile) and schedule the copy.")
        if profile.get("lastRevision") != profile.get("lastSavedRevision"):
            notes.append(f"profile {pid} has edits staged and not saved: a firing applies the "
                         "saved revision of that moment, so save them before it fires or "
                         "they are left out")
    entries = [{"profileId": pid, "runName": run_name, "trigger": trigger} for _, pid in pairs]
    if operation_id is not None:
        result = await _post_status(_SET_SCHEDULE, dict(entries[0], operationId=operation_id))
    elif len(entries) == 1:
        result = await _post_status(_SET_SCHEDULE, entries[0])
    else:
        result = await _post_status(_SET_SCHEDULE + "-multiple", {"profiles": entries})
    body = result.get("body") if isinstance(result.get("body"), dict) else {}
    changed, operation_id = operation_id is not None, body.get("operationId")
    if not result["ok"] or not operation_id:
        # An error can still leave a schedule in the list, one that never fires.
        out: dict[str, Any] = {"error": "the Cloud refused the schedule", **result}
        try:
            groups, _ = await _schedule_groups({"profiles": [p for _, p in pairs],
                                                "skip": 0, "take": 1000})
            left = [g for g in groups if any(e.get("runName") == run_name
                                             for e in g["profiles"])]
        except httpx.HTTPError as exc:
            left = []
            out["listNotRead"] = (f"the schedule list could not be read afterwards ({exc}): "
                                  "if it keeps answering an error, the Cloud recorded a "
                                  "schedule it cannot list - it needs the Cloud's support")[:600]
        if left:
            out["leftBehind"] = left
        return json.dumps(out, indent=2)
    schedule, _ = await _schedule_by_id(str(operation_id))
    out = {"scheduled": True, "operationId": operation_id, "trigger": trigger,
           "schedule": schedule}
    if changed:
        out["changed"] = True
        notes.extend(edit_notes)
    if schedule is None:
        notes.append("the new schedule is not in get_fix_session_set_schedules yet: read it "
                     "again before relying on it")
    if notes:
        out["notes"] = notes
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: switch a profile schedule on or off", annotations=_CLOUD_WRITE)
async def set_fix_session_set_schedule_enabled(
    operation_id: str,
    enabled: bool,
) -> str:
    """Switch a FIX session set profile schedule on or off; off keeps it listed.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoints: POST fix-session-set/profile/schedule/enable and /disable.

    Off: the Cloud removes the timer and keeps the schedule (status Disabled); nothing
    fires. On: it sets the timer again from the stored cron and zone, and the schedule
    FIRES at its next time - the profile's saved revision goes to the running FIX
    server then, with nobody approving it.

    Args:
        operation_id: the schedule - operationId of get_fix_session_set_schedules. The
            id of one profile entry of a schedule made for several switches that entry
            alone.
        enabled: True = on, False = off.

    Returns {changed: true, enabled, before, schedule}; `before` and `schedule` are the
    entry of get_fix_session_set_schedules before and after. {changed: false, schedule,
    note} when it already is so. Refused here with {error}, nothing sent:
      - an id the schedule list does not have;
      - switching on a one-run schedule whose date has passed: delete it.
    """
    operation_id, refusal = _schedule_id_refusal(operation_id)
    if refusal:
        return refusal
    if not isinstance(enabled, bool):
        return _refusal("enabled must be true or false.")
    before, whole = await _schedule_by_id(operation_id)
    if before is None:
        return _refusal(f"{operation_id} was not switched: {_NOT_A_SCHEDULE}")
    mine = [e for e in before["profiles"]
            if whole or str(e.get("operationId")).lower() == operation_id.lower()]
    wanted = "Pending" if enabled else "Disabled"
    if all(e.get("status") == wanted for e in mine):
        return json.dumps({"changed": False, "schedule": before,
                           "note": f"the schedule is already {'on' if enabled else 'off'}. "
                                   "Nothing was sent."}, indent=2)
    if enabled:
        for entry in mine:
            when = _exact_date(entry.get("cron"))
            zone = str(entry.get("timezone") or "UTC")
            if when is not None and when <= _zone_now(zone)[1] + timedelta(minutes=1):
                return _refusal(f"this schedule is one run at {entry.get('runAt')} "
                                f"({zone}), which has passed or cannot be placed in time "
                                "here: switched on, it could run at once. Delete it and "
                                "schedule a new date.")
    result = await _post_status(f"{_SET_SCHEDULE}/{'enable' if enabled else 'disable'}",
                                {"operationId": operation_id})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the switch", **result,
                           "before": before}, indent=2)
    after, _ = await _schedule_by_id(operation_id)
    out: dict[str, Any] = {"changed": True, "enabled": enabled, "before": before,
                           "schedule": after}
    now = [e for e in (after or {}).get("profiles") or []
           if whole or str(e.get("operationId")).lower() == operation_id.lower()]
    if not now or any(e.get("status") != wanted for e in now):
        out["warning"] = (f"the Cloud accepted the switch, but the schedule does not read "
                          f"{wanted}: read get_fix_session_set_schedules again")
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: delete a profile schedule", annotations=_CLOUD_WRITE)
async def delete_fix_session_set_schedule(
    operation_id: str,
) -> str:
    """Delete a FIX session set profile schedule: it will not fire again.

    Endpoint: DELETE fix-session-set/profile/schedule.

    The Cloud removes the timer and cancels the schedule; the profile and the runs the
    schedule already made stay (get_fix_session_set_past_runs). To pause it and keep
    it: set_fix_session_set_schedule_enabled(operationId, False). A deleted schedule
    cannot be switched on again - `deleted` in the answer holds what is needed to make
    it anew.

    Args:
        operation_id: the schedule - operationId of get_fix_session_set_schedules. The
            id of one profile entry of a schedule made for several deletes that entry
            alone.

    Returns {deleted: true, schedule} with the schedule as it was listed; or {error,
    httpStatus, body} when the Cloud refused. Refused here with {error}, nothing sent:
    an id the schedule list does not have.
    """
    operation_id, refusal = _schedule_id_refusal(operation_id)
    if refusal:
        return refusal
    before, whole = await _schedule_by_id(operation_id)
    if before is None:
        return _refusal(f"{operation_id} was not deleted: {_NOT_A_SCHEDULE}")
    result = await _delete_status(_SET_SCHEDULE, {"operationId": operation_id})
    if not result["ok"]:
        return json.dumps({"error": "the Cloud refused the delete", **result,
                           "schedule": before}, indent=2)
    out: dict[str, Any] = {"deleted": True, "schedule": before}
    after, _ = await _schedule_by_id(operation_id)
    if after is not None:
        out["warning"] = ("the Cloud answered success, but the schedule is still listed: read "
                          "get_fix_session_set_schedules again")
    elif not whole:
        out["note"] = "one profile entry was deleted; the rest of its schedule stays"
    return json.dumps(out, indent=2)


# --- A session-set profile as an Excel file -----------------------------------------------
# fix-session-set/profile/export answers a link to an .xlsx; /import takes it back as a
# multipart form {file, profileId, revision} and stages ONE revision:
#   - Parameters: a row per FIX symbol and one for "Default values". Column 1 is the symbol;
#     then "FIX decimal places" and, per session of the set, its source and ECN symbol -
#     read by POSITION, together the symbol's source; every later column is found by its
#     caption. A "Quote session X" / "Trade session X" pair is read only when both are there.
#     A row is compared with what is in force and only what differs is written; a row left
#     out changes nothing. A source half filled in is an error that skips the whole row.
#   - Price bands, Liquidity pools routing mapping, Execution delay: a sheet that is in the
#     file first drops EVERY change of its type the profile has, for every symbol, then
#     writes what it lists.
#   - "delete" in a cell deletes the value in force at apply; in a source cell it takes the
#     symbol out of the set. An emptied cell deletes a value on "Current state" and drops
#     the change on a named profile.
#   - "Managed by Support (read-only)" and the hidden list sheet are not read.
# The answer is {operationId}; the log under it (schedule/result) has a row per change.
# Hence import_fix_session_set_profile works as import_bridge_profile does: it compares the
# file with an export of the same revision, uploads the Parameters rows and columns that
# change and every other changed sheet whole, and reports by the log and a second export.
_SET_EXPORT = _SET_PROFILE + "/export"
_SET_IMPORT = _SET_PROFILE + "/import"
_SET_SHEETS: dict[str, tuple[str, str]] = {
    "Price bands": ("PriceBands", "yes"),
    "Liquidity pools routing mapping": ("VirtualLiquidityPoolsRoutingMapping", "yes"),
    "Execution delay": ("ExecutionDelay", "yes"),
}
# The name the plan gives the source of a symbol: the leading columns, changed as one.
_SET_SOURCE_COLUMN = "Source"
_SET_SESSION_CAPTION = re.compile(r"^(?:quote|trade|stp) session ", re.IGNORECASE)
# The parameter type behind a column of the Parameters sheet, by caption without its
# "Quote session " / "Trade session " prefix, letter case aside (the log names the type).
_SET_COLUMNS: dict[str, str] = {
    "bid markup": "BidMarkup", "ask markup": "AskMarkup", "minimum spread": "MinSpread",
    "maximum spread": "MaxSpread", "a-book volume increment": "ABookVolumeIncrement",
    "hedging multiplier": "HedgingMultiplier",
    "negative spread rejection": "EnableNegativeSpreadProtection",
    "negative spread markup": "EnableNegativeSpreadMarkup", "settlement date": "SettlDate",
    "quantity increment": "QuantityIncrement", "minimum quantity": "MinQuantity",
    "base currency": "BaseCurrency",
}
_SET_NO_RESET = ("the import cannot take rules out of a named profile: "
                 "reset_fix_session_set_parameter does, and 'delete' deletes the rules in "
                 "force at apply")


def _set_source_width(header: list[str]) -> int:
    """How many leading columns of the Parameters sheet the Cloud reads by position: the
    symbol, FIX decimal places, and a source and an ECN symbol per session."""
    last = max((i for i, caption in enumerate(header)
                if caption.strip().lower().endswith("ecn symbol")), default=1)
    return max(last + 1, 2)


def _set_column_type(caption: str) -> str | None:
    return _SET_COLUMNS.get(_SET_SESSION_CAPTION.sub("", caption.strip()).lower())


def _set_source_cells(cells: list[Any], width: int) -> list[str]:
    """The source of a Parameters row as compared: FIX decimal places and the session
    cells - or nothing when no session cell is filled, for the Cloud then reads no source
    whatever the decimal places say. A "delete" in any of them counts as filled."""
    values = [_sheet_cell(cell) for cell in cells[1:width]]
    marked = any(value.lower() == _DELETE_MARKER for value in values)
    return values if marked or any(values[1:]) else []


def _set_plan_parameters(header: list[str], mine: list[dict[str, Any]],
                         export: list[dict[str, Any]], current: bool,
                         refusals: list[dict[str, Any]], unknown: list[dict[str, Any]],
                         ) -> list[dict[str, Any]]:
    """The rows of a session-set Parameters sheet that change something: the source as one
    change (_SET_SOURCE_COLUMN), every other column cell by cell."""
    width = _set_source_width(header)
    base = {_sheet_symbol(item["cells"][0]): item["cells"] for item in export}
    seen: dict[str, int] = {}
    entries: list[dict[str, Any]] = []
    for item in mine:
        cells, symbol = item["cells"], _sheet_symbol(item["cells"][0])
        where = {"sheet": _PARAMETERS_SHEET, "row": item["row"], "symbol": symbol}
        problem = _symbol_problem(symbol, "yes")
        if not problem and symbol in seen:
            problem = f"the symbol is in row {seen[symbol]} as well"
        if problem:
            refusals.append({**where, "problem": problem.replace("core symbol", "FIX symbol")})
            continue
        seen[symbol] = item["row"]
        before = base.get(symbol)
        if before is None:
            unknown.append(where)
            before = [symbol] + [None] * (len(header) - 1)
        changed: dict[str, list[Any]] = {}
        kinds: dict[str, str] = {}
        old_source, new_source = _set_source_cells(before, width), _set_source_cells(cells, width)
        if old_source != new_source:
            sessions = new_source[1:]
            if symbol == _DEFAULTS_ROW:
                refusals.append({**where, "problem": "the Default values row has no source"})
            elif any(c.lower() == _DELETE_MARKER for c in new_source):
                kinds[_SET_SOURCE_COLUMN] = "delete"
            elif not new_source:
                if current:
                    refusals.append({**where, "problem": "emptied source cells do not take the "
                                     "symbol out of the set on 'Current state' (the Cloud only "
                                     "drops a staged source): write 'delete' in one of them"})
                kinds[_SET_SOURCE_COLUMN] = "reset"
            elif not all(sessions) or not new_source[0].isdigit():
                refusals.append({**where, "problem": "a source needs FIX decimal places (a "
                                 "whole number) and, for every session, its source and its ECN "
                                 "symbol: with one missing the Cloud skips the whole row"})
            else:
                kinds[_SET_SOURCE_COLUMN] = "change"
            changed[_SET_SOURCE_COLUMN] = [old_source, new_source]
        for index in range(width, len(header)):
            old, new = _sheet_cell(before[index]), _sheet_cell(cells[index])
            if old == new:
                continue
            if symbol == _DEFAULTS_ROW and _set_column_type(header[index]) in ("MinSpread",
                                                                               "MaxSpread"):
                refusals.append({**where, "problem": f"{header[index]} is set per symbol only: "
                                 "the Cloud refuses it on the Default values row"})
            changed[header[index]] = [old, new]
            kinds[header[index]] = _cell_kind(new, current)
        if changed:
            entries.append({"symbol": symbol, "row": item["row"], "cells": cells,
                            "changed": changed, "kinds": kinds})
    return entries


def _set_book_plan(mine: dict[str, list[list[Any]]], export: dict[str, list[list[Any]]],
                   current: bool) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]],
                                           list[dict[str, Any]], list[str]]:
    """Compare a person's session-set book with an export of the same revision: (the plan
    by sheet, the refusals, the symbols the export does not list, notes). Sheets and rows
    the person left out change nothing."""
    plan: dict[str, list[dict[str, Any]]] = {}
    refusals: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    notes: list[str] = []
    for name, rows in mine.items():
        known = name == _PARAMETERS_SHEET or name in _SET_SHEETS
        header, data, problem = _sheet_rows(rows)
        if name not in export:
            if known and data:
                refusals.append({"sheet": name, "problem": "the export of this profile has no "
                                 "such sheet (a set without a trade session has no routing or "
                                 "execution delay): the Cloud would not import it"})
            elif not known:
                notes.append(f"sheet {name!r} is not one the import reads - left out")
            continue
        export_header, export_data, _ = _sheet_rows(export[name])
        if problem:
            refusals.append({"sheet": name, "problem": problem})
            continue
        if [h.lower() for h in header] != [h.lower() for h in export_header]:
            refusals.append({"sheet": name, "problem": "the columns are not the export's "
                             f"{export_header}: the Cloud reads the first ones by position"})
            continue
        if not known:
            if [[_sheet_cell(c) for c in i["cells"]] for i in data] != \
                    [[_sheet_cell(c) for c in i["cells"]] for i in export_data]:
                refusals.append({"sheet": name, "problem": "the Cloud does not import this "
                                 "sheet: undo the edit or take the sheet out of the file"})
            continue
        if name == _PARAMETERS_SHEET:
            entries = _set_plan_parameters(header, data, export_data, current, refusals, unknown)
        else:
            entries = _plan_sheet(name, _SET_SHEETS[name][1], data, export_data, current,
                                  refusals, unknown, no_reset=_SET_NO_RESET)
        if entries:
            plan[name] = entries
    for refusal in refusals:
        if "problem" in refusal:
            refusal["problem"] = refusal["problem"].replace("core symbol", "FIX symbol")
    return plan, refusals, unknown, notes


def _write_set_upload(plan: dict[str, list[dict[str, Any]]],
                      export: dict[str, list[list[Any]]], path: str) -> dict[str, int]:
    """Write the sheets the plan changes, in the export's order; returns {sheet: rows}.

    Parameters: the changed rows, with the leading columns the Cloud reads by position (the
    symbol and its source, as the file has them) and the changed columns - each with its
    Quote / Trade twin, which the Cloud reads as a pair or not at all. Another sheet: whole,
    the export's rows with the changed symbols' rows in their place.
    """
    import openpyxl

    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    sent: dict[str, int] = {}
    for name in export:
        if name not in plan:
            continue
        header, data, _ = _sheet_rows(export[name])
        sheet = workbook.create_sheet(name)
        rows: list[list[Any]] = []
        if name == _PARAMETERS_SHEET:
            width = _set_source_width(header)
            changed = {column for entry in plan[name] for column in entry["changed"]}
            twins = {_SET_SESSION_CAPTION.sub("", c).lower() for c in changed
                     if _SET_SESSION_CAPTION.match(c)}
            keep = list(range(width)) + [
                i for i in range(width, len(header)) if header[i] in changed
                or (_SET_SESSION_CAPTION.match(header[i])
                    and _SET_SESSION_CAPTION.sub("", header[i]).lower() in twins)]
            sheet.append([header[i] for i in keep])
            rows = [[entry["cells"][i] for i in keep] for entry in plan[name]]
        else:
            sheet.append(header)
            changed_symbols = {entry["symbol"]: entry for entry in plan[name]}

            def replaced(entry: dict[str, Any], columns: int = len(header)) -> list[list[Any]]:
                return entry["rows"] or [[entry["symbol"]] + [None] * (columns - 1)]

            for symbol, items in _symbol_groups(data).items():
                entry = changed_symbols.pop(symbol, None)
                rows += replaced(entry) if entry else [item["cells"] for item in items]
            for entry in changed_symbols.values():   # symbols the export does not list
                rows += replaced(entry)
        for row in rows:
            sheet.append([_upload_cell(cell) for cell in row])
        sent[name] = len(rows)
    _save_book(workbook, path)
    return sent


def _set_log_matches(row: dict[str, Any], item: dict[str, Any]) -> bool:
    """Whether a row of the import's log is about a planned change: its FIX symbol (none
    for the defaults) and its parameter type."""
    symbol = row.get("fixSymbol")
    if item["symbol"] == _DEFAULTS_ROW:
        same = symbol in (None, "", _DEFAULTS_ROW)
    else:
        same = str(symbol or "").lower() == item["symbol"].lower()
    if not same:
        return False
    if item["sheet"] != _PARAMETERS_SHEET:
        wanted: str | None = _SET_SHEETS[item["sheet"]][0]
    elif item.get("column") == _SET_SOURCE_COLUMN:
        wanted = _SET_SOURCE
    else:
        wanted = _set_column_type(str(item.get("column", "")))
    kind = str(row.get("parameterType") or "")
    return wanted is None or kind == wanted or _SET_COMPANION_OF.get(kind) == wanted


def _set_verdict(items: list[dict[str, Any]], before: dict[str, list[list[Any]]],
                 after: dict[str, list[list[Any]]], log: list[dict[str, Any]],
                 source_staged: set[str] | None = None) -> dict[str, Any]:
    """Sort the planned changes by what the second export and the log show: staged, failed
    (the Cloud's reason), notLanded; and list what changed outside the plan.

    source_staged: the symbols (lower case) whose source the new revision changes, from
    profile/details. The export of a named profile shows the source IN FORCE on every
    symbol row it lists, so a row new to the profile shows one the profile did not stage:
    such cells are no change unless the symbol is in source_staged.
    """
    differences = _profile_differences(before, after, _SET_SHEETS) if after else {}
    header, listed, _ = _sheet_rows(before.get(_PARAMETERS_SHEET, []))
    source = header[1:_set_source_width(header)]
    had_row = {_sheet_symbol(item["cells"][0]) for item in listed}
    if source_staged is not None:
        differences = {key: value for key, value in differences.items()
                       if not (key[0] == _PARAMETERS_SHEET and key[2] in source
                               and key[1] not in had_row
                               and key[1].lower() not in source_staged)}
    staged, failed, not_landed, used = [], [], [], set()
    planned: set[tuple[str, str, str]] = set()
    for item in items:
        is_source = item.get("column") == _SET_SOURCE_COLUMN
        keys = [(item["sheet"], item["symbol"], c) for c in source] if is_source \
            else [(item["sheet"], item["symbol"], item.get("column", ""))]
        planned.update(keys)
        actual = [differences[k] for k in keys if k in differences]
        rows = [i for i, row in enumerate(log) if _set_log_matches(row, item)]
        used.update(rows)
        reasons = sorted({str(log[i].get("message") or "") for i in rows
                          if log[i].get("status") == "Failed"} - {""})
        logged = any(log[i].get("status") == "Success" for i in rows)
        if item["kind"] == "change" and not is_source:
            now = actual[0][1] if actual else item["from"]
            landed = now == item["to"]
        else:
            # A source, a deletion or a reset can show the value the set falls back to.
            now = None
            landed = bool(actual) or (logged and not reasons)
        shown = {**item, **({} if now is None or landed and item["kind"] == "change"
                            else {"now": now})}
        if landed:
            staged.append(shown)
        elif reasons:
            failed.append({**shown, "message": " | ".join(reasons),
                           **({"previousLost": True} if actual else {})})
        else:
            not_landed.append({**shown, **({} if rows else {"why": _NOT_LOGGED[item["kind"]]})})
    other = [{"sheet": sheet, "symbol": symbol, **({"column": column} if column else {}),
              "from": was, "now": now} for (sheet, symbol, column), (was, now)
             in differences.items() if (sheet, symbol, column) not in planned]
    outside = [{k: row.get(k) for k in ("fixSymbol", "parameterType", "status", "message",
                                         "previousValue", "newValue")}
               for i, row in enumerate(log) if i not in used]
    return {"staged": staged, "failed": failed, "notLanded": not_landed, "otherChanges": other,
            "loggedOutsidePlan": outside}


async def _set_export_book(profile_id: int, revision: int) -> dict[str, list[list[Any]]]:
    """An export of one revision of a session-set profile, read. Raises when it cannot be
    had."""
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "profile.xlsx")
        saved = await _save_signed_url(
            await _post(_SET_EXPORT, {"profileId": profile_id, "revision": revision}), path)
        if not (isinstance(saved, dict) and saved.get("savedTo")):
            why = saved.get("saveError") if isinstance(saved, dict) else None
            raise RuntimeError("the export of the profile could not be downloaded"
                               + (f" ({why})" if why else ""))
        book, problem = _read_profile_book(path)
    if problem:
        raise RuntimeError(f"the export of the profile cannot be read: {problem}")
    return book


async def _run_set_import(set_id: int, profile_id: int, revision: int,
                          plan: dict[str, list[dict[str, Any]]],
                          before: dict[str, list[list[Any]]],
                          current: bool = False) -> dict[str, Any]:
    """Upload the planned sheets and report by the import's log and a second export: the
    import answers only an operation id - or an error, even when its log reads Success."""
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "profile.xlsx")
        sent = _write_set_upload(plan, before, path)
        try:
            answer = await _post_file(_SET_IMPORT, path,
                                      {"profileId": profile_id, "revision": revision},
                                      timeout=_PROFILE_IMPORT_TIMEOUT)
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the import "
                               "may still have been applied"}
    body = answer.get("body") if isinstance(answer.get("body"), dict) else {}
    operation = body.get("operationId") if answer.get("ok") else None
    out: dict[str, Any] = {"ok": False, "operationId": operation,
                           "revision": {"before": revision},
                           "import": {"httpStatus": answer.get("httpStatus"), "sheetsSent": sent}}
    if not answer.get("ok"):
        out["import"]["error"] = _import_error(answer)
        if answer.get("hint"):
            out["import"]["hint"] = answer["hint"]
    try:
        log: list[dict[str, Any]] = []
        if operation:
            logged = await _post(_SET_PROFILE + "/schedule/result",
                                 {"operations": [operation], "skip": 0, "take": 1000,
                                  "sorting": "Asc"})
            log = [row for row in logged.get("items") or [] if isinstance(row, dict)]
        own, _, _ = await _set_profile_among(set_id, profile_id)
        last, saved = own.get("lastRevision"), own.get("lastSavedRevision")
        after = last if isinstance(last, int) and last != revision else None
        out["revision"].update(after=after, lastSavedRevision=saved)
        after_book = await _set_export_book(profile_id, after) if after else {}
        source_staged: set[str] = set()
        if after:
            details = await _post(_SET_PROFILE + "/details",
                                  {"profileId": profile_id, "revision": after})
            stored = details.get("configuration") if isinstance(details, dict) else None
            source_staged = {str(row.get("fixSymbol") or "").lower()
                             for row in (stored or {}).get("symbolParameterOverrides") or []
                             if isinstance(row, dict) and row.get("sourceParameter")}
    except (httpx.HTTPError, RuntimeError) as exc:
        out["readBack"] = (f"the file was sent, but what the profile holds could not be read "
                           f"back ({exc}): read get_fix_session_set_profiles and "
                           "export_fix_session_set_profile before repeating anything")
        return out
    verdict = _set_verdict(_plan_items(plan), before, after_book, log, source_staged)
    out["ok"] = bool(answer.get("ok")) and after is not None and not any(
        verdict[key] for key in ("failed", "notLanded", "otherChanges"))
    for key in ("staged", "failed", "notLanded", "otherChanges", "loggedOutsidePlan"):
        out[key] = _listed(verdict[key]) if verdict[key] else []
    if after is None:
        out["note"] = ("no new revision: nothing was staged (every row was refused, or the "
                       "Cloud found nothing to change, or it could not save the revision)")
    else:
        _note_write("set", profile_id, revision, after, "the file import")
        if not _own_staged("set", own)[0]:
            out["othersStaged"] = _OTHERS_STAGED
        out["next"] = (_next_on_current(f"apply_fix_session_set_profile({set_id}, {profile_id}, "
                                        f"revision={after})",
                                        f"discard_fix_session_set_profile_changes({set_id}, "
                                        f"{profile_id})")
                       if current else
                       f"save_fix_session_set_profile({set_id}, {profile_id}, {after}) to save "
                       f"it, then apply_fix_session_set_profile({set_id}, {profile_id}, "
                       f"revision={after})")
        out["undo"] = (f"discard_fix_session_set_profile_changes({set_id}, {profile_id}) drops "
                       "every unsaved edit of the profile"
                       + (", the ones staged before this import too" if saved != revision
                          else ""))
    return out


@mcp.tool(title="FIX session sets: export a profile to an Excel file", annotations=_FILE_WRITE)
async def export_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    save_to: str = "",
    revision: int | None = None,
    overwrite: bool = False,
) -> str:
    """Export a FIX session set profile as an Excel file.

    Endpoint: POST fix-session-set/profile/export.

    The Cloud answers a link valid for one hour; save_to downloads the file. It is the
    sheet a person edits and import_fix_session_set_profile takes back.

    Gotchas:
      - "Current state" lists EVERY symbol of the client with the values in force, staged
        edits included - a symbol the set serves has its source filled in; a named
        profile lists only the changes it makes.
      - Sheets: Parameters (a row per FIX symbol and one for Default values: the symbol's
        source per session, then markups and spreads per session and the other
        parameters), Price bands, Liquidity pools routing mapping and Execution delay (a
        set with a trade session); "Managed by Support (read-only)" is not imported.

    Args:
        fix_session_set_id: the set (get_fix_session_sets `id`).
        profile_id: a profile of that set (get_fix_session_set_profiles).
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
        revision: default the profile's lastRevision - the only one the import takes.

    Returns {profile{profileId, profileName, lastRevision, lastSavedRevision}, revision,
    originalFileName, signedUrl[, savedTo, savedBytes, sheets{name: rows}][, warning],
    next}. A profile of another set: {error}, nothing sent.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    profile, _, problem = await _set_profile_among(fix_session_set_id, profile_id)
    if problem:
        return _refusal(problem)
    last = profile.get("lastRevision")
    revision = revision or last
    result = await _save_signed_url(
        await _post(_SET_EXPORT, {"profileId": profile_id, "revision": revision}), save_to)
    out: dict[str, Any] = {
        "profile": {k: profile.get(k) for k in ("profileId", "profileName", "lastRevision",
                                                  "lastSavedRevision")},
        "revision": revision, **(result if isinstance(result, dict) else {"answer": result})}
    if isinstance(result, dict) and result.get("savedTo"):
        book, _ = _read_profile_book(result["savedTo"])
        out["sheets"] = {name: len(_sheet_rows(rows)[1]) for name, rows in book.items()
                         if name in (_PARAMETERS_SHEET, _READ_ONLY_SHEET) or name in _SET_SHEETS}
    if revision != last:
        out["warning"] = (f"revision {revision} is not the profile's lastRevision {last}: "
                          "import_fix_session_set_profile refuses a file of another revision")
    out["next"] = (f"edit the file, then import_fix_session_set_profile({fix_session_set_id}, "
                   f"{profile_id}, revision={revision}, file_path=...)")
    return json.dumps(out, indent=2)


@mcp.tool(title="FIX session sets: import an edited profile sheet", annotations=_CLOUD_WRITE)
async def import_fix_session_set_profile(
    fix_session_set_id: int,
    profile_id: int,
    revision: int,
    file_path: str,
    allow_deletes: bool = False,
    dry_run: bool = False,
) -> str:
    """Import a FIX session set profile sheet a person edited.

    STAGES one revision: nothing reaches the FIX server before save and apply.
    Endpoint: POST fix-session-set/profile/import.

    The file is an export_fix_session_set_profile file, edited. The tool exports the same
    revision again, compares and uploads only what changes: the Parameters rows and
    columns that change, and any other changed sheet whole (the Cloud replaces every
    rule of a sheet's type with the sheet's). Rows left out of the file change nothing.

    Cells: a new value is written; "delete" deletes the value in force at apply - in a
    source cell it takes the symbol OUT of the set; an emptied cell deletes a value set
    on the FIX server ("Current state") and drops the change on a named profile. A
    symbol's source is its FIX decimal places plus, per session, a source and an ECN
    symbol: all of them or none.

    Args:
        fix_session_set_id, profile_id: the set and one of its profiles.
        revision: the revision the file was exported from; it must still be the
            profile's lastRevision.
        file_path: the .xlsx: a file name or a full path in the user's folder for files.
        allow_deletes: needed when the file deletes a value or takes a symbol out.
        dry_run: True returns the plan and sends nothing.

    Nothing is sent, and {error, ...} returned, when: the profile is not the set's, or
    revision is not its lastRevision (export again); a sheet's columns are not the
    export's; a sheet the profile lacks, or one the Cloud does not import, is edited; a
    symbol is empty, twice, not the client's, or Default values is misspelt; a source is
    half filled in, or emptied on "Current state" (write "delete"); rules are emptied on
    a named profile; a deletion lacks allow_deletes. The Cloud checks some values only
    (it took a base currency that is none): read `staged` before saving.

    Returns {ok, operationId, revision{before, after, lastSavedRevision}, staged, failed,
    notLanded, otherChanges, loggedOutsidePlan, import, next, undo}, read from the log
    of the operation and a second export.
    """
    file_path = _local_path(file_path)
    mine, problem = _read_profile_book(file_path)
    if problem:
        return _refusal(f"{problem}.")
    profile, rows, problem = await _set_profile_among(fix_session_set_id, profile_id)
    if problem:
        return _refusal(problem)
    last = profile.get("lastRevision")
    if revision != last:
        return _refusal(f"revision {revision} is not the profile's lastRevision {last}: the "
                        "profile changed since the file was exported (an edit, a save, or an "
                        "apply, which renumbers 'Current state'). Export it again and repeat "
                        "the edits.", lastRevision=last)
    current = _set_is_default(profile)
    before = await _set_export_book(profile_id, revision)
    plan, refusals, unknown, notes = _set_book_plan(mine, before, current)
    if unknown:
        # "Current state" lists every symbol of the client; a named profile only its own.
        symbols: set[str] | None = set()
        if not current:
            state = next((p for p in rows if _set_is_default(p)), None)
            symbols = None
            if state is not None:
                _, listed, _ = _sheet_rows((await _set_export_book(
                    state["profileId"], state["lastRevision"])).get(_PARAMETERS_SHEET, []))
                symbols = {_sheet_symbol(item["cells"][0]) for item in listed}
        refusals += [{**where, "problem": "not a symbol of this client: the Cloud would stage "
                      "a change for a name nothing has"}
                     for where in unknown if symbols is None or where["symbol"] not in symbols]
    if refusals:
        return json.dumps({"error": f"{len(refusals)} problem(s) in the file. Nothing was sent.",
                           "problems": refusals[:_LISTED],
                           "fix": "correct the file, or export the profile again"}, indent=2)
    items = _plan_items(plan)
    if not items:
        return json.dumps({"ok": True, "note": "the file changes nothing - nothing was sent",
                           **({"notes": notes} if notes else {})}, indent=2)
    deletes = [item for item in items if item["kind"] == "delete"]
    if dry_run or (deletes and not allow_deletes):
        out: dict[str, Any] = {"plan": _listed(items), "deletes": len(deletes)}
        if notes:
            out["notes"] = notes
        if not dry_run:
            return _refusal(f"the file deletes {len(deletes)} value(s) in force: pass "
                            "allow_deletes=True to stage that.", **out)
        return json.dumps({"dryRun": True, **out, "note": "nothing was sent"
                           + (" - the deletions need allow_deletes=True" if deletes else "")},
                          indent=2)
    result = await _run_set_import(fix_session_set_id, profile_id, revision, plan, before,
                                   current)
    if notes:
        result["notes"] = notes
    return json.dumps(result, indent=2)


# ===========================================================================
# Liquidity Provider Tools
# ===========================================================================

def _id_list(ids: list[int] | int) -> list[int]:
    """One id or a list of them as a list of ints without repeats, order kept."""
    raw = [ids] if isinstance(ids, int) else list(ids)
    return list(dict.fromkeys(int(i) for i in raw))


# The lists of LP connectors and of matching engines (Cloud v26.11.1 or newer). Both take {},
# answer {items, metaData} sorted by name, and
# leave out hot / cold backups and deleted components. A component id is written as a
# string; the tools turn it into an int, the type every other tool takes.
_LP_ALL = "/api/v1/config/liquidity-provider/all"
_LP_STATUSES = "/api/v1/config/liquidity-provider/statuses"
_ME_ALL = "/api/v1/config/matching-engine/all"
_ME_STATUSES = "/api/v1/config/matching-engine/statuses"
# The removal does everything before it answers: the stop, every matching engine's
# clean-up, the release of the connector.
_LP_DELETE_TIMEOUT = 300.0


def _int_id(value: Any) -> Any:
    """An id the Cloud writes as digits ("4101") as an int; anything else unchanged."""
    return int(value) if isinstance(value, str) and value.isdigit() else value


async def _add_states(out: dict[str, Any], path: str, field: str) -> None:
    """Give each item of `out` the status and version one statuses read (`path`, the ids
    under `field`) returns for its id - null for an id it does not return. A failed read
    keeps the list and says so in statusError."""
    items = [i for i in out.get("items") or [] if isinstance(i, dict)]
    ids = [i["id"] for i in items if isinstance(i.get("id"), int)]
    if not ids:
        return
    try:
        answer = await _post(path, {field: ids})
    except httpx.HTTPError as exc:
        out["statusError"] = f"the states could not be read: {exc}"[:600]
        return
    found = answer.get("items") if isinstance(answer, dict) else None
    rows = {str(r.get("id")): r for r in found or [] if isinstance(r, dict)}
    for item in items:
        row = rows.get(str(item.get("id"))) or {}
        item["status"], item["version"] = row.get("status"), row.get("version")


# as_role on the LP tools, for permission tests: the request of the route a tool is named
# for (its "Endpoint:" line) carries the role's PAT. Every other request of the tool -
# the reads that prepare the call or verify it - keeps the main PAT, so a role without a
# read right can still be tested on a write, and a refusal of a preparing read is not
# taken for the refusal under test. With the main PAT nothing changes: a read raises a
# refusal as ever. With a role's PAT the refusal is the result of the test and is
# returned, {httpStatus, ok, asRole[, body, hint]}; an answer that is not a refusal comes
# in the tool's own shape, with asRole added.
async def _lp_read(path: str, body: dict[str, Any], as_role: str,
                   hint: str = "") -> tuple[Any, dict[str, Any] | None]:
    """(the answer of an LP read, None), or (None, the refusal) under a role's PAT.

    hint: added to a bare 500, which these reads answer for an id the Cloud does not know.
    """
    if as_role == "full":
        return (await _post_500_hint(path, body, hint) if hint else await _post(path, body)), None
    result = await _post_status(path, body, as_role=as_role)
    answer = result.get("body")
    if result["ok"] and isinstance(answer, dict):
        return answer, None
    if result["ok"]:
        result["note"] = "the Cloud answered without the JSON object this read returns"
    elif hint and result["httpStatus"] == 500 and not result.get("hint") \
            and not (isinstance(answer, dict) and answer.get("detail")):
        result["hint"] = hint
    result["asRole"] = as_role
    return None, result


def _role_arg(as_role: str) -> dict[str, str]:
    """as_role as a keyword for a request helper - none with the main PAT, which is the
    helper's own default: the call then stays the one the tool has always made."""
    return {} if as_role == "full" else {"as_role": as_role}


def _with_role(out: dict[str, Any], as_role: str) -> dict[str, Any]:
    """`out` with asRole added when a permission-test PAT was asked for; unchanged, as
    the tool has always answered, with the main one."""
    if as_role != "full":
        out["asRole"] = as_role
    return out


@mcp.tool(title="Liquidity providers: list the LP connectors", annotations=_READ_ONLY)
async def get_liquidity_providers(with_status: bool = False, as_role: str = "full") -> str:
    """List the client's LP connectors, with or without a FIX session.

    Endpoint: POST liquidity-provider/all (Cloud 26.11.1 and newer).

    Every LP connector the PAT's role reaches, sorted by name. Hot / cold backups and
    deleted LPs are not listed. get_fix_sessions_by_maker lists only the LPs that have a
    FIX session. An empty list, or an LP missing: get_faq("empty_list").

    Args:
        with_status: also read each LP's state and build (liquidity-provider/statuses,
            one request for all of them).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME) on the list - the states keep the main PAT;
            any other value is refused, nothing sent. A refusal is then returned,
            {httpStatus, ok, asRole, body}, not raised.

    Returns {items[{id, name, location, quoteSessionConnectorType,
    tradeSessionConnectorType, lei[, status, version]}], metaData{total, hasMore}[, hint,
    statusError, asRole]}.
      - id: an int (the Cloud writes a string). It is the id every LP tool takes and the
        makerId of a liquidity pool's rows.
      - location: the data centre the connector runs in.
      - status: as get_liquidity_provider_statuses; null when the Cloud returns none.
      - An older Cloud answers that it has no such route: there the LP ids are in
        get_fix_sessions_by_maker -> refs.makers[].componentId.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    result, refusal = await _lp_read(_LP_ALL, {}, as_role)
    if refusal:
        return json.dumps(refusal, indent=2)
    for item in result.get("items") or []:
        if isinstance(item, dict):
            item["id"] = _int_id(item.get("id"))
    if with_status:
        await _add_states(result, _LP_STATUSES, "liquidityProviderIds")
    return json.dumps(_with_role(_hint_if_empty(result, "empty_list"), as_role), indent=2)


# ---------------------------------------------------------------------------
# Creating an LP, renaming it and setting its LEI, and setting its whole symbol list:
# three routes of a Cloud release after v26.12.3:
#   POST liquidity-provider   {name, quoteSessionConnectorType, tradeSessionConnectorType
#       [, location]} -> 200 {liquidityProviderId} with the id written as a string. The LP
#       is Creating at once; a background job provisions the connector, and the LP ends
#       ready (NotConfigured or Stopped) or Deleted. The connector types and the location
#       are the names of the Cloud's enums, not the labels the LP list shows; a number is
#       read too.
#   PUT liquidity-provider    {liquidityProviderId, name, lei} -> 200, no body. The
#       request is the LP's whole editable state: a missing, null or blank lei CLEARS the
#       stored one. So update_liquidity_provider reads the LP's row of the list first and
#       sends both values.
#   PUT liquidity-provider/symbols   {liquidityProviderId, symbols[{name,
#       connectorSymbolName, markup, priceFilter}]} -> 200, no body. See set_lp_symbols.
#   An LP left in Creating cannot be deleted; after a while the Cloud sets it to Deleted
#   itself. A removal stuck in Deleting can be sent again and finishes.
# What the Cloud refuses it answers with 400 and the reason (errors{<Field>: [...]}), 403
# or 404; the tools check no value themselves - a negative test sends a wrong one on
# purpose - and return the answer, as the LP start / stop tools do.
# ---------------------------------------------------------------------------

_LP_ROOT = "/api/v1/config/liquidity-provider"


async def _lp_write(method: str, path: str, body: dict[str, Any], as_role: str, lost: str,
                    timeout: float = 30.0) -> dict[str, Any]:
    """Send an LP write (POST or PUT) and return {httpStatus, ok[, body, hint, error]}.

    A refusal is a result, not an exception: a permission test reads it. So is a call the
    Cloud did not answer - it may have been carried out, and `lost` says what to read
    before repeating it.
    """
    try:
        if method == "POST":
            return await _post_status(path, body, as_role=as_role)
        return await _put_status(path, body, as_role=as_role, timeout=timeout)
    except httpx.TransportError as exc:
        return {"httpStatus": None, "ok": False,
                "error": f"no answer from the Cloud ({type(exc).__name__}): {lost}"}


@mcp.tool(title="Liquidity providers: create an LP connector", annotations=_CLOUD_WRITE)
async def create_liquidity_provider(
    name: str,
    quote_session_connector_type: str,
    trade_session_connector_type: str = "",
    location: str | int = "",
    as_role: str = "full",
) -> str:
    """Create an LP connector; needs a newer Cloud, else use the portal.

    ONLY ON A CLOUD THAT HAS THIS ROUTE (a release after v26.12.3): an older build
    answers an empty 404 / 405, returned with a hint, and creates nothing.

    ASK FIRST: show the user the LP to create, and call only after their explicit yes.

    Endpoint: POST liquidity-provider. The LP exists at once, in state Creating, and
    takes a slot of the client's price plan. Read get_liquidity_provider_statuses(id)
    until it is NotConfigured or Stopped - ready, with no FIX session and no symbol yet
    - or Deleted: the create failed, and the slot and the name are free again. Its FIX
    sessions have no API: they are created on the Cloud portal.

    Args:
        name: unique among the client's LPs, letter case aside; at most 50 characters.
        quote_session_connector_type: the type's name in the API, e.g.
            "LMAXFixConnector", or "YourBourse" for the Your Bourse one - not the label
            get_liquidity_providers shows ("LMAX FIX Connector"). A type the client may
            not use: 400 that lists the allowed ones.
        trade_session_connector_type: the same for the trade session; empty = the quote
            session's type. "CFHFixConnector" goes only with itself.
        location: the data centre's name in the API, e.g. "LD4". Empty =
            the client's only usable location; with several, or with one it may not use,
            the Cloud answers 400 and lists them.
        as_role: leave at "full". "lp" / "me" send the permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.

    Returns {httpStatus, ok, asRole[, liquidityProviderId, next, body, hint, error]}.
      - 200: liquidityProviderId, an int - the id every LP tool takes. A role that names
        its LPs one by one does not list or reach the new one until it is added to it.
      - 400: body.errors names the field and the reason; nothing was created.
      - httpStatus null: no answer. The LP may exist: read get_liquidity_providers
        before repeating it.
    Needs the LiquidityProviderEdit permission.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    body: dict[str, Any] = {
        "name": name,
        "quoteSessionConnectorType": quote_session_connector_type,
        "tradeSessionConnectorType": trade_session_connector_type
        or quote_session_connector_type,
    }
    if location != "":
        body["location"] = location
    result = await _lp_write(
        "POST", _LP_ROOT, body, as_role,
        "the LP may or may not have been created - read get_liquidity_providers before "
        "repeating it")
    result["asRole"] = as_role
    answer = result.get("body")
    new_id = _int_id(answer.get("liquidityProviderId")) if isinstance(answer, dict) else None
    if result["ok"] and isinstance(new_id, int):
        result["liquidityProviderId"] = new_id
        result["next"] = (f"the LP is Creating: read get_liquidity_provider_statuses({new_id}) "
                          "until it is NotConfigured or Stopped (ready) or Deleted (the "
                          "create failed). If get_liquidity_providers does not list it, the "
                          "PAT's role names its LPs one by one and the new one has to be added "
                          "to it: get_faq(\"empty_list\")")
    return json.dumps(result, indent=2)


async def _lp_list_row(lp_id: int) -> dict[str, Any] | None:
    """The row of LP `lp_id` in the client's LP list, or None when the list lacks it: no
    such LP of this client, a backup, a deleted one, or one outside the PAT's role."""
    listed = await _post(_LP_ALL, {})
    return next((item for item in (listed.get("items") or []) if isinstance(item, dict)
                 and str(item.get("id")) == str(lp_id)), None)


@mcp.tool(title="Liquidity providers: rename an LP, set or clear its LEI",
          annotations=_CLOUD_WRITE)
async def update_liquidity_provider(
    liquidity_provider_id: int,
    name: str | None = None,
    lei: str | None = None,
    clear_lei: bool = False,
    as_role: str = "full",
) -> str:
    """Rename an LP connector, or set or clear its LEI.

    ONLY ON A CLOUD THAT HAS THIS ROUTE (a release after v26.12.3): an older build
    answers an empty 404 / 405, returned with a hint, and changes nothing.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: PUT liquidity-provider. The request carries BOTH values, and an LEI it
    leaves out is CLEARED. So the tool first reads the LP's row of the list
    (liquidity-provider/all) and sends what you did not give as the LP holds it: a
    rename keeps the LEI, a new LEI keeps the name. The new name goes to the client's
    FIX servers at once. The values go to the Cloud as given; it answers 400 with the
    reason.

    Args:
        liquidity_provider_id: the LP (get_liquidity_providers: `id`).
        name: the new name, at most 50 characters, unique among the client's LPs letter
            case aside. Leave out to keep the name.
        lei: the new Legal Entity Identifier, at most 255 characters. Leave out to keep
            the LEI. A blank one is refused here, nothing sent: clearing is clear_lei.
        clear_lei: True removes the stored LEI. Not together with an lei.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.

    Returns {httpStatus, ok, liquidityProviderId, asRole, sent{name, lei}, before, after,
    changed{field: [from, to]}[, body, hint, error, note]}: before and after are the
    LP's {name, lei} in the list, read around the write.
      - 200, no body: saved.
      - 404: no such LP of this client, a backup, or one deleted or being deleted.
      - httpStatus null: no answer - read `after`, or get_liquidity_providers.
      - {error}: nothing was sent - also when the list lacks the LP and you gave only
        one of the two values: give name and lei (or clear_lei) to send it anyway.
    Needs the LiquidityProviderEdit permission.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    lp_id = int(liquidity_provider_id)
    blank_lei = lei is not None and not lei.strip()
    if name is None and lei is None and not clear_lei:
        return _refusal("Nothing to change: give name, lei or clear_lei=True.")
    if clear_lei and lei is not None and not blank_lei:
        return _refusal(f"clear_lei=True and lei={lei!r} contradict each other.")
    if blank_lei and not clear_lei:
        return _refusal("A blank lei would clear the LP's stored LEI. To clear it on "
                        "purpose pass clear_lei=True.")
    whole = name is not None and (lei is not None or clear_lei)

    notes: list[str] = []
    try:
        row = await _lp_list_row(lp_id)
        if row is None and whole:
            notes.append("the LP was not in the client's LP list before the write")
    except httpx.HTTPError as exc:
        if not whole:
            raise
        row = None
        notes.append(f"the LP list could not be read before the write: {exc}"[:400])
    if row is None and not whole:
        return _refusal(
            f"LP {lp_id} is not in the client's LP list (get_liquidity_providers): no such "
            "LP of this client, a backup, a deleted one, or one outside the PAT's role. Its "
            f"{'LEI' if name is not None else 'name'} could not be read, and the request "
            "must carry both the name and the LEI. To send it anyway give name and lei (or "
            "clear_lei=True).")
    if row is not None and "lei" not in row and lei is None and not clear_lei:
        return _refusal(f"The LP list gives no LEI for LP {lp_id}, so a rename could clear "
                        "the stored one. Give lei (or clear_lei=True) as well.")

    def held(item: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if item is None else {"name": item.get("name"), "lei": item.get("lei")}

    before = held(row)
    sent = {"name": name if name is not None else row.get("name"),
            "lei": lei if lei is not None else (None if clear_lei else row.get("lei"))}
    result = await _lp_write(
        "PUT", _LP_ROOT, {"liquidityProviderId": lp_id, **sent}, as_role,
        "the change may or may not have been saved - read get_liquidity_providers before "
        "repeating it")
    result.update({"liquidityProviderId": lp_id, "asRole": as_role, "sent": sent,
                   "before": before})
    try:
        result["after"] = held(await _lp_list_row(lp_id))
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        result["after"] = None
        notes.append(f"the LP list could not be read after the write: {exc}"[:400])
    after = result["after"]
    # null = not known: one of the two reads gave no row
    result["changed"] = (None if before is None or after is None else
                         {k: [before[k], after[k]] for k in ("name", "lei")
                          if before[k] != after[k]})
    if result.get("ok") and after is not None:
        differs = [k for k in ("name", "lei")
                   if (after[k] or "").strip() != (sent[k] or "").strip()]
        if differs:
            notes.append(f"the Cloud accepted the request, but the LP list does not show the "
                         f"sent {' and '.join(differs)}: read get_liquidity_providers again "
                         "before you report it as done")
    if notes:
        result["note"] = "; ".join(notes)
    return json.dumps(result, indent=2)


async def _lp_delete_plan(lp_id: int) -> dict[str, Any]:
    """What deleting LP `lp_id` would take away, read only: the LP, its FIX sessions and,
    in every pool the matching-engine list gives, the symbols it feeds - and of those, the
    ones it is the last maker of. A pool that cannot be read is named in poolsNotRead."""
    notes: list[str] = []
    lp: dict[str, Any] = {"id": lp_id}
    listed = list_read = False
    try:
        for item in (await _post(_LP_ALL, {})).get("items") or []:
            if isinstance(item, dict) and str(item.get("id")) == str(lp_id):
                lp.update({k: item.get(k) for k in ("name", "location")})
                listed = True
        list_read = True
    except httpx.HTTPStatusError as exc:
        notes.append(f"the LP list could not be read (HTTP {exc.response.status_code}): "
                     "the name is not shown")
    states = _note_missing_ids(await _post(_LP_STATUSES, {"liquidityProviderIds": [lp_id]}),
                               [lp_id])
    state = next((r for r in states.get("items") or [] if isinstance(r, dict)), None)
    if state is None and not listed:
        return {"error": f"LP {lp_id} is in neither the client's LP list nor its states: no "
                         "such LP of this client, a backup, or one already deleted. Nothing "
                         "was sent."}
    if list_read and not listed:
        notes.append("this LP is not in the PAT's LP list: it is outside the PAT's role, or a "
                     "backup. Outside the role the Cloud refuses the delete with 403 \"No "
                     "access\" - get_faq(\"empty_list\")")
    lp["status"] = state.get("status") if state else None
    sessions = await _post("/api/v1/config/fix-session/maker",
                           {"skip": 0, "take": 1000, "includeDeleted": False, "makers": [lp_id]})
    pools: list[dict[str, Any]] = []
    not_read: list[dict[str, Any]] = []
    try:
        engines = (await _post(_ME_ALL, {})).get("items") or []
    except httpx.HTTPStatusError as exc:
        engines = []
        not_read.append({"why": f"the matching-engine list could not be read (HTTP "
                                f"{exc.response.status_code}): no pool was checked"})
    for engine in engines:
        for pool in (engine.get("liquidityPools") or []) if isinstance(engine, dict) else []:
            where = {"matchingEngineId": _int_id(engine.get("id")),
                     "liquidityPoolId": pool.get("id"), "name": pool.get("name")}
            try:
                rows = await _read_pool_rows(_pool_ref(where["matchingEngineId"],
                                                       where["liquidityPoolId"], 1))
            except (httpx.HTTPStatusError, RuntimeError) as exc:
                not_read.append({**where, "why": str(exc)[:300]})
                continue
            fed, last = [], []
            for symbol, row in rows.items():
                makers = {str(m.get("makerId")) for m in _row_makers(row)}
                if str(lp_id) in makers:
                    fed.append(symbol)
                    if makers == {str(lp_id)}:
                        last.append(symbol)
            if fed:
                pools.append({**where, "symbols": sorted(fed), "lastMakerOf": sorted(last)})
    plan: dict[str, Any] = {
        "dryRun": True, "lp": lp,
        "fixSessions": [{k: s.get(k) for k in ("fixSessionName", "fixSessionType",
                                               "connectorType")}
                        for s in sessions.get("items") or [] if isinstance(s, dict)],
        "pools": pools, "poolsNotRead": not_read,
        "toDelete": f"delete_liquidity_provider({lp_id}, confirm=True)" + _ASK_BEFORE_DELETE}
    if any(p["lastMakerOf"] for p in pools):
        plan["warning"] = ("lastMakerOf: those symbols leave the pool, and every bridge, "
                           "gateway and FIX server taking them from it loses their quotes. "
                           "The removal does not clean the bridges: clean them before "
                           "confirm=True (get_symbol_usage names them)")
    if notes:
        plan["notes"] = notes
    return plan


@mcp.tool(title="Liquidity providers: delete an LP connector", annotations=_CLOUD_WRITE)
async def delete_liquidity_provider(liquidity_provider_id: int, confirm: bool = False,
                                    as_role: str = "full") -> str:
    """Delete an LP connector and its traces in every matching engine; dry run first.

    DELETE liquidity-provider/{id}. CANNOT BE UNDONE. Without confirm=True it only reads
    and returns the plan: show it to the user, and pass confirm=True only after their
    explicit yes, also when nothing is attached to the LP.

    The Cloud stops the connector, then on every matching engine it feeds removes it
    from each symbol's makers. Where it is a symbol's LAST maker (lastMakerOf) the
    symbol leaves the pool, and every bridge, gateway and FIX server taking it there
    loses its quotes. Then the connector and its FIX sessions are released. An engine it
    could not clean is not in cleanedMatchingEngineIds
    (get_component_validation_results).

    Bridges are not cleaned: a bridge or gateway keeps such a symbol on the pool in its
    running config. Clean them, best BEFORE confirm=True: get_symbol_usage on the
    lastMakerOf symbols, then on each bridge remove_bridge_symbol_liquidity_pool and,
    on the user's yes, apply_bridge_profile. Afterwards the profile hides the row,
    but the same steps by the symbol's name still clean it.

    Args:
        liquidity_provider_id: the LP (get_liquidity_providers: `id`).
        confirm: True = delete.
        as_role: leave at "full"; "lp" / "me" send a permission-test PAT on the
            DELETE alone, whose refusal is returned (httpStatus, body).

    Returns, dry run: {dryRun, lp{id, name, location, status}, fixSessions[],
    pools[{matchingEngineId, liquidityPoolId, name, symbols, lastMakerOf}],
    poolsNotRead[], toDelete[, warning, notes]}. Pools are read with base stream 1; one
    with another is in poolsNotRead.
    Returns, confirm=True: {deleted, liquidityProviderId, cleanedMatchingEngineIds,
    statusAfter} - statusAfter null = the LP is no longer listed.
      - 404 "Liquidity provider is not found": no such LP of this client, or deleted.
      - No answer: it may still run. Read get_liquidity_provider_statuses; a removal
        stuck in Deleting may be sent again.
    Needs the LP delete permission. 403 "No access": the LP is outside the PAT's role.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    lp_id = int(liquidity_provider_id)
    if lp_id < 1:
        return _refusal(f"{liquidity_provider_id!r} is not an LP id.")
    if not confirm:
        plan = await _lp_delete_plan(lp_id)
        if as_role != "full":
            plan["asRole"] = as_role
            plan["note"] = ("the plan is read with the main PAT: the role's PAT goes on the "
                            "DELETE alone, with confirm=True")
        return json.dumps(plan, indent=2)
    lost = ("the removal may still be running - do not read this as failed. Read "
            "get_liquidity_provider_statuses: Deleting while it runs, no row once deleted; "
            "a removal stuck in Deleting may be sent again")

    async def status_after() -> Any:
        try:
            after = await _post(_LP_STATUSES, {"liquidityProviderIds": [lp_id]})
            row = next((r for r in after.get("items") or [] if isinstance(r, dict)), None)
            return row.get("status") if row else None
        except httpx.HTTPError as exc:
            return f"not read: {exc}"[:300]

    try:
        answer = await _delete(f"/api/v1/config/liquidity-provider/{lp_id}",
                               timeout=_LP_DELETE_TIMEOUT, **_role_arg(as_role))
    except json.JSONDecodeError:
        answer = None   # a success with no body: the LP is deleted, the engines not named
    except httpx.TransportError as exc:
        return json.dumps(_with_role(
            {"deleted": None, "liquidityProviderId": lp_id,
             "error": f"no answer from the Cloud ({type(exc).__name__}): {lost}"}, as_role),
            indent=2)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (502, 503, 504):
            return json.dumps(_with_role(
                {"deleted": None, "liquidityProviderId": lp_id,
                 "error": f"the gateway answered {status}: {lost}"}, as_role), indent=2)
        if as_role == "full":
            raise
        # A permission test: the refusal is its result. statusAfter, read with the main
        # PAT, shows that the LP is still there.
        refused = await _status_result(exc.response)
        return json.dumps({"deleted": False if status < 500 else None,
                           "liquidityProviderId": lp_id, "asRole": as_role, **refused,
                           "statusAfter": await status_after()}, indent=2)
    out: dict[str, Any] = {"deleted": True, "liquidityProviderId": lp_id,
                           "cleanedMatchingEngineIds":
                               answer.get("cleanedMatchingEngineIds") if isinstance(answer, dict)
                               else None}
    out["statusAfter"] = await status_after()
    return json.dumps(_with_role(out, as_role), indent=2)


@mcp.tool(title="Liquidity providers: state and build", annotations=_READ_ONLY)
async def get_liquidity_provider_statuses(
    liquidity_provider_ids: list[int] | int,
    as_role: str = "full",
) -> str:
    """Read the state and build of liquidity providers.

    Endpoint: POST liquidity-provider/statuses.

    Args:
        liquidity_provider_ids: one LP id or a list of them
            (get_liquidity_providers: `id`).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.
            A refusal is then returned, {httpStatus, ok, asRole, body}, not raised.

    Returns {items[{id, status, version}], metaData[, notReturned, asRole]}.
      - id: a string.
      - status: Running; Stopped; Configured (stopped, with symbols and sessions: it can
        be started); NotConfigured (no symbol of the LP is in a liquidity pool yet — it
        cannot be started); Creating; Failed; Deleting; Deleted; or Unknown (its
        liquidity manager did not answer).
      - version: the liquidity manager build; null when the state is not read from it.
      - notReturned: ids you asked for that are missing from items. The Cloud drops an
        id that does not exist or belongs to another client without an error — a
        missing row is not "Stopped".
      - Which LPs the PAT's role reaches: get_liquidity_providers
        (get_faq("empty_list")).
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    ids = _id_list(liquidity_provider_ids)
    result, refusal = await _lp_read(_LP_STATUSES, {"liquidityProviderIds": ids}, as_role)
    if refusal:
        return json.dumps(refusal, indent=2)
    result = _note_missing_ids(result, ids)
    return json.dumps(_with_role(result, as_role) if isinstance(result, dict) else result,
                      indent=2)


_LP_SYMBOL_COMPACT_KEYS = ("name", "connectorSymbolName", "markup", "inUse")


def _lp_symbol_compact(row: Any) -> Any:
    """One catalogue row cut to what tells two rows apart and where the symbol is used."""
    if not isinstance(row, dict):
        return row
    out = {key: row.get(key) for key in _LP_SYMBOL_COMPACT_KEYS}
    engines = row.get("matchingEngines")
    out["matchingEngineIds"] = [e.get("id") for e in engines if isinstance(e, dict)] \
        if isinstance(engines, list) else []
    return out


def _rows_digest(rows: list) -> str:
    """A short hash of a list of rows that depends on neither their order nor their key order."""
    canon = sorted(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                   for row in rows)
    return hashlib.sha256("\n".join(canon).encode("utf-8")).hexdigest()[:16]


@mcp.tool(title="Liquidity providers: read an LP's symbol catalogue", annotations=_READ_ONLY)
async def get_liquidity_provider_symbols(
    liquidity_provider_id: int,
    symbol_search: str | None = None,
    skip: int = 0,
    take: int = 1000,
    as_role: str = "full",
    compact: bool = False,
) -> str:
    """Read the symbol catalogue of one liquidity provider.

    Endpoint: POST liquidity-provider/symbols.

    One row per core symbol the LP serves: `name` (the core symbol),
    `connectorSymbolName` (the LP-side name it subscribes to), digits, type, margin and
    profit currency, contractSize, tickSize, tickValue, markup. A symbol gets here when
    it is mapped to the LP in a liquidity pool
    (apply_liquidity_pool_symbol_configuration); an LP with no rows is NotConfigured.
    The Cloud reads the list from the running liquidity manager. update_lp_symbols
    changes the LP-side name, the markup and the price filter of a row; the price
    filter itself is shown by export_lp_symbols only.

    Args:
        liquidity_provider_id: the LP id (get_liquidity_providers: `id`).
        symbol_search: keep the rows whose name or connectorSymbolName contains this
            text (case-insensitive). The API has no filter; the tool applies it.
        skip, take: page through the (filtered) rows. The API returns them all in one
            answer; the tool cuts the page.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.
            A refusal is then returned, {httpStatus, ok, asRole, body}, not raised.
        compact: rows cut to name, connectorSymbolName, markup, inUse and
            matchingEngineIds (~5x smaller): a whole LP in one answer.

    Returns {items, metaData{total, hasMore, digest}[, asRole]}. digest: a hash of the
    full (filtered) rows before paging: read it with take=1 before and after a change.
    Equal digests = the same rows; a price filter the rows do not show is not in it.
      - 403 "No access": an LP outside the PAT's role, or another client's.
      - A bare 500: no LP with this id (400 on a Cloud that has create_liquidity_provider's
        route).
      - 404: the LP was deleted, or its liquidity manager does not know it.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    result, refusal = await _lp_read(
        "/api/v1/config/liquidity-provider/symbols",
        {"liquidityProviderId": liquidity_provider_id}, as_role,
        "a bare 500 here means no liquidity provider with this id "
        "(get_fix_sessions_by_maker lists them)")
    if refusal:
        return json.dumps(refusal, indent=2)
    rows = result.get("items") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        return json.dumps(_with_role(result, as_role) if isinstance(result, dict) else result,
                          indent=2)
    if symbol_search:
        needle = symbol_search.lower()
        rows = [r for r in rows if isinstance(r, dict)
                and (needle in str(r.get("name", "")).lower()
                     or needle in str(r.get("connectorSymbolName", "")).lower())]
    skip, take = max(skip, 0), max(take, 1)
    page = rows[skip:skip + take]
    answer = _with_role(
        {"items": [_lp_symbol_compact(r) for r in page] if compact else page,
         "metaData": {"total": len(rows), "hasMore": skip + len(page) < len(rows),
                      "digest": _rows_digest(rows)}}, as_role)
    if compact:
        return json.dumps(answer, separators=(",", ":"))
    return json.dumps(answer, indent=2)


# ---------------------------------------------------------------------------
# The LP's own symbol catalogue: for every core symbol the LP serves, its LP-side name
# (the connector symbol name the LP is asked for), a markup and a price filter. A symbol
# enters the catalogue when it is mapped to the LP in a liquidity pool.
#
# Two reads: liquidity-provider/symbols (the names and the markup, as JSON) and
# liquidity-provider/symbols/export (an .xlsx, the only read that shows the price
# filter). One write: liquidity-provider/symbols/import, the same sheet uploaded. What
# the Cloud and the LP's liquidity manager do with it:
#   - a row changes a symbol the LP has, found by name whatever its letter case; a name
#     the LP does not have is refused. No row adds or removes a symbol;
#   - a row overwrites all three: the LP-side name, the markup (a whole number, which
#     must be filled) and the price filter (empty cells remove it, so does a spike
#     without a tick count; of a spike in percent and one in points the LP keeps the
#     percent);
#   - the whole catalogue then goes to the liquidity manager, which applies at once the
#     rows that differ: such a symbol is unsubscribed, its quotes are dropped, and it is
#     subscribed again under its LP-side name. A stopped LP takes it when it starts;
#   - the answer is 200 whatever happened, and a row the liquidity manager did not take
#     still reads Success.
# Hence the tools read the catalogue and the export first, upload only the rows that
# change something - every cell filled from what the LP holds unless the call changes
# it - and report what a second read shows.
# ---------------------------------------------------------------------------

_LP_SYMBOLS = "/api/v1/config/liquidity-provider/symbols"
_LP_SYMBOLS_EXPORT = _LP_SYMBOLS + "/export"
_LP_SYMBOLS_IMPORT = _LP_SYMBOLS + "/import"
_LP_SYMBOL_COLUMNS = ("Core symbol", "Connector symbol name", "Markup",
                      "Price spike in percentage", "Price spike in points", "Tick count")
_LP_SYMBOL_FIELDS = ("connectorSymbolName", "markup", "priceFilter")
_LP_CONNECTOR_NAME_MAX = 127   # the liquidity manager refuses a longer LP-side name
_LP_IMPORT_TIMEOUT = 120.0
_LP_500_HINT = ("a bare 500 here means no liquidity provider with this id "
                "(get_fix_sessions_by_maker lists them)")


def _whole_number(value: Any, field: str) -> int:
    """An int from an argument or a cell: an int, a float without a fraction, or the text
    of a whole number. ValueError otherwise - the Cloud parses these as whole numbers."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        return int(value)
    raise ValueError(f"{field} {value!r} is not a whole number")


def _lp_connector_name(value: Any) -> str:
    """An LP-side name as the import and the liquidity manager take it. ValueError
    otherwise."""
    if not isinstance(value, str):
        raise ValueError(f"connectorSymbolName {value!r} is not text")
    if not value.strip():
        raise ValueError("connectorSymbolName is empty")
    if value != value.strip() or any(c in value for c in "\r\n\t"):
        raise ValueError(f"connectorSymbolName {value!r} has spaces around it or a line break")
    if len(value) > _LP_CONNECTOR_NAME_MAX:
        raise ValueError(f"connectorSymbolName is longer than {_LP_CONNECTOR_NAME_MAX} "
                         "characters: the liquidity manager refuses it")
    return value


def _lp_filter(percentage: Any, points: Any, tick_count: Any,
               strict: bool = True) -> dict[str, Any] | None:
    """A price filter as the tools show it - {percentage | points, tickCount} - or None.
    0 and empty mean "not set", as the import reads them.

    strict refuses what the import would take without keeping it: a spike without a tick
    count (the Cloud removes the filter), a tick count without a spike, a spike in both
    units (the LP keeps the percentage). Not strict reads what an export holds.
    """
    pct = _symbol_number(percentage, "percentage")
    pts = 0 if points in (None, "") else _whole_number(points, "points")
    ticks = 0 if tick_count in (None, "") else _whole_number(tick_count, "tickCount")
    if pts < 0 or ticks < 0:
        raise ValueError("points and tickCount must be 0 or more")
    if strict:
        if pct and pts:
            raise ValueError("a price spike is in percentage OR in points, not both: the LP "
                             "keeps the percentage only")
        if (pct or pts) and not ticks:
            raise ValueError("a price spike needs a tickCount above 0: without one the "
                             "Cloud removes the filter")
        if ticks and not (pct or pts):
            raise ValueError("a tickCount needs a price spike, in percentage or in points")
    if not (pct or pts):
        return None
    spike: dict[str, Any] = {"percentage": pct} if pct else {"points": pts}
    return {**spike, "tickCount": ticks}


def _lp_filter_arg(value: Any) -> dict[str, Any] | None:
    """The priceFilter of a change, checked. null removes the filter."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"percentage", "points", "tickCount"}:
        raise ValueError("priceFilter is {percentage | points, tickCount}, or null to "
                         "remove the filter")
    found = _lp_filter(value.get("percentage"), value.get("points"), value.get("tickCount"))
    if found is None:
        raise ValueError("priceFilter has no price spike - pass null to remove the filter")
    return found


def _lp_filter_same(have: dict[str, Any] | None, want: dict[str, Any] | None) -> bool:
    if not have or not want:
        return not have and not want
    if set(have) != set(want) or have["tickCount"] != want["tickCount"]:
        return False
    if "percentage" in have:
        return math.isclose(have["percentage"], want["percentage"], rel_tol=1e-9, abs_tol=1e-12)
    return have["points"] == want["points"]


def _lp_symbol_diff(have: dict[str, Any], want: dict[str, Any]) -> dict[str, list[Any]]:
    """{field: [held, wanted]} for the fields in which two LP symbol rows differ."""
    out: dict[str, list[Any]] = {}
    if (have.get("connectorSymbolName") or "") != (want.get("connectorSymbolName") or ""):
        out["connectorSymbolName"] = [have.get("connectorSymbolName"),
                                      want.get("connectorSymbolName")]
    if int(have.get("markup") or 0) != int(want.get("markup") or 0):
        out["markup"] = [have.get("markup"), want.get("markup")]
    if not _lp_filter_same(have.get("priceFilter"), want.get("priceFilter")):
        out["priceFilter"] = [have.get("priceFilter"), want.get("priceFilter")]
    return out


async def _read_lp_catalogue(lp_id: int) -> dict[str, dict[str, Any]]:
    """The LP's symbol catalogue by lower-cased core-symbol name: {name,
    connectorSymbolName, markup, priceFilter}. The read before and after an import.

    liquidity-provider/symbols gives the rows, the export their price filters. Raises when
    the two disagree - the export answers a header-only sheet when its own read of the LP
    fails - and what the reads raise.
    """
    import pathlib
    import tempfile

    listed = await _post_500_hint(_LP_SYMBOLS, {"liquidityProviderId": lp_id}, _LP_500_HINT)
    rows: dict[str, dict[str, Any]] = {}
    for item in (listed.get("items") or []) if isinstance(listed, dict) else []:
        if isinstance(item, dict) and item.get("name"):
            rows[str(item["name"]).lower()] = {
                "name": str(item["name"]), "connectorSymbolName": item.get("connectorSymbolName"),
                "markup": item.get("markup") or 0, "priceFilter": None}
    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "lp_symbols.xlsx")
        saved = await _save_signed_url(
            await _post(_LP_SYMBOLS_EXPORT, {"liquidityProviderId": lp_id}), path)
        if not (isinstance(saved, dict) and saved.get("savedTo")):
            why = saved.get("saveError") if isinstance(saved, dict) else None
            raise RuntimeError("the export of the LP's symbols could not be downloaded"
                               + (f" ({why})" if why else "") + " - nothing was sent")
        sheet, problem = _read_sheet(path, _LP_SYMBOL_COLUMNS, "symbol sheet of an LP")
    if problem:
        raise RuntimeError(f"the export of the LP's symbols cannot be read: {problem}")
    exported = {_cell_text(item["cells"][0]).lower(): item["cells"] for item in sheet}
    if set(exported) != set(rows):
        raise RuntimeError(
            f"the LP's export lists {len(exported)} symbols and its catalogue {len(rows)}: "
            "the export answers a header-only sheet when its read fails, or the catalogue "
            "changed between the two reads. Nothing was sent - read again")
    for key, row in rows.items():
        cells = exported[key]
        try:
            markup = _whole_number(cells[2] or 0, "Markup")
            row["priceFilter"] = _lp_filter(cells[3], cells[4], cells[5], strict=False)
        except ValueError as exc:
            raise RuntimeError(f"the LP's export holds a row the tool cannot read "
                               f"({row['name']}: {exc})") from None
        if _cell_text(cells[1]) != (row["connectorSymbolName"] or "") \
                or markup != int(row["markup"]):
            raise RuntimeError(f"the LP's export and its catalogue disagree on {row['name']} "
                               "- it changed between the two reads. Nothing was sent - "
                               "read again")
    return rows


def _plan_lp_symbols(current: dict[str, dict[str, Any]], changes: list[dict[str, Any]],
                     ) -> tuple[list[dict[str, Any]], list[str], dict[str, Any] | None]:
    """(the rows to upload, the names that already hold the values, a refusal or None).

    changes: [{name, connectorSymbolName?, markup?, priceFilter?}], already checked. A
    field a change leaves out keeps what the LP holds - the import overwrites all three.
    """
    missing = [c["name"] for c in changes if c["name"].lower() not in current]
    if missing:
        return [], [], {
            "error": "the LP does not have these symbols, and the import changes only "
                     "symbols it has: a symbol enters an LP's catalogue when it is mapped "
                     "to the LP in a liquidity pool. Nothing was sent.",
            "notFound": missing,
            "fix": "get_liquidity_provider_symbols lists the LP's symbols; "
                   "apply_liquidity_pool_symbol_configuration maps a new one to the LP",
        }
    plan: list[dict[str, Any]] = []
    unchanged: list[str] = []
    for change in changes:
        have = current[change["name"].lower()]
        want = {"name": have["name"],
                **{f: (change[f] if f in change else have[f]) for f in _LP_SYMBOL_FIELDS}}
        changed = _lp_symbol_diff(have, want)
        if changed:
            plan.append({"name": have["name"], "row": want, "changed": changed})
        else:
            unchanged.append(have["name"])
    return plan, unchanged, None


def _write_lp_symbol_sheet(plan: list[dict[str, Any]], path: str) -> None:
    """Write the planned rows as the sheet liquidity-provider/symbols/import reads: the
    header in row 1, a row per symbol, every cell filled - an empty price filter cell is
    "no filter", an empty markup is refused."""
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Symbols"
    sheet.append(list(_LP_SYMBOL_COLUMNS))
    for entry in plan:
        row = entry["row"]
        price_filter = row.get("priceFilter") or {}
        sheet.append([row["name"], row["connectorSymbolName"], int(row["markup"] or 0),
                      price_filter.get("percentage"), price_filter.get("points"),
                      price_filter.get("tickCount")])
    _save_book(workbook, path)


async def _run_lp_symbol_import(lp_id: int, plan: list[dict[str, Any]],
                                before: dict[str, dict[str, Any]],
                                as_role: str = "full") -> dict[str, Any]:
    """Upload the planned rows and report what the LP holds afterwards.

    The lists come from a second read of the catalogue and the export, not from the
    answer: the import marks a row Success whether or not the liquidity manager took it.
    The answer supplies the messages. as_role is the PAT of the upload alone; under a
    role's PAT the result names it, and a refused upload keeps the Cloud's answer in
    import.body.
    """
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "lp_symbols.xlsx"
        _write_lp_symbol_sheet(plan, str(path))
        try:
            answer = await _post_file(_LP_SYMBOLS_IMPORT, str(path),
                                      {"liquidityProviderId": lp_id},
                                      timeout=_LP_IMPORT_TIMEOUT, **_role_arg(as_role))
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the import "
                               "may still have been applied; read what the LP holds before "
                               "repeating it"}
    summary, items = _symbol_import_answer(answer, len(plan))
    out: dict[str, Any] = {"ok": True, "updated": [], "failed": []}
    if as_role != "full":
        out["asRole"] = as_role
        if not answer.get("ok") and "body" in answer:
            summary["body"] = answer["body"]
    try:
        after = await _read_lp_catalogue(lp_id)
    except (httpx.HTTPError, RuntimeError) as exc:
        out["ok"] = False
        out["readBack"] = (f"the rows were sent, but what the LP holds could not be read back "
                           f"({exc}): read get_liquidity_provider_symbols and "
                           "export_lp_symbols before repeating anything")
        out["import"] = summary
        return out

    for index, entry in enumerate(plan):
        item = items.get(index + 2) or {}   # row 1 of the sheet is the header
        said = item.get("message") if str(item.get("status", "")).lower() != "success" else None
        said = said or summary.get("error")
        now = after.get(entry["name"].lower())
        if now is None:
            out["failed"].append({"name": entry["name"],
                                  "message": said or "no longer in the LP's catalogue"})
            continue
        left = _lp_symbol_diff(now, entry["row"])
        if left:   # {field: [held, sent]}
            out["failed"].append({"name": entry["name"], "differs": left,
                                  "message": said or "the LP holds other values than were "
                                                     "sent: the row was not taken"})
        else:
            out["updated"].append({"name": entry["name"], "changed": entry["changed"]})
    out["ok"] = not out["failed"]

    planned = {entry["name"].lower() for entry in plan}
    others = {
        "appeared": sorted(after[k]["name"] for k in set(after) - set(before) - planned),
        "disappeared": sorted(before[k]["name"] for k in set(before) - set(after) - planned),
        "changed": sorted(after[k]["name"] for k in set(after) & set(before) - planned
                          if _lp_symbol_diff(before[k], after[k])),
    }
    out["catalogue"] = {"before": len(before), "after": len(after)}
    if any(others.values()):
        # Not rows of this call: another user of the client, or a defect to report.
        out["catalogue"]["otherChanges"] = {k: v for k, v in others.items() if v}
    out["import"] = summary
    return out


async def _finish_lp_symbols(lp_id: int, plan: list[dict[str, Any]], unchanged: list[str] | int,
                             before: dict[str, dict[str, Any]], dry_run: bool,
                             as_role: str = "full") -> str:
    """The end both LP symbol writes share: the plan, nothing to send, or the upload.
    unchanged: the names a call asked for, or the count of a file's rows."""
    if dry_run:
        return json.dumps(_with_role(
            {"dryRun": True,
             "plan": [{"name": e["name"], "changed": e["changed"]} for e in plan],
             "unchanged": unchanged, "note": "nothing was sent"}, as_role), indent=2)
    if not plan:
        return json.dumps(_with_role(
            {"ok": True, "updated": [], "unchanged": unchanged,
             "note": "the LP already holds these values - nothing was sent"}, as_role),
            indent=2)
    result = await _run_lp_symbol_import(lp_id, plan, before, as_role)
    result["unchanged"] = unchanged
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity providers: export an LP's symbols to an Excel file",
          annotations=_FILE_WRITE)
async def export_lp_symbols(
    lp_id: int,
    save_to: str = "",
    as_role: str = "full",
    overwrite: bool = False,
) -> str:
    """Export the symbol catalogue of one liquidity provider as an Excel file.

    Endpoint: POST liquidity-provider/symbols/export.

    The Cloud answers a link, not the rows: {originalFileName, contentType: "XLSX",
    signedUrl}, valid for one hour. Pass save_to to get the file: sheet "Symbols", a row
    per core symbol the LP serves, columns Core symbol, Connector symbol name (the
    LP-side name), Markup, Price spike in percentage, Price spike in points, Tick count.
    It is the only read that shows the price filters (get_liquidity_provider_symbols has
    the names and markups as JSON), and the sheet import_lp_symbols takes back.

    Gotchas:
      - "The LP has no symbol" and "the Cloud could not read the LP's symbols" look the
        same: a header-only sheet. With save_to the tool counts the rows - symbolCount 0
        comes with a `warning`; check with get_liquidity_provider_symbols.
      - A bare 500: no LP with this id (400 on a Cloud that has create_liquidity_provider's
        route). 403 "No access": another client's LP.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME); any other value is refused, nothing sent.
            A refusal is then returned, {httpStatus, ok, asRole, body}, not raised.

    Returns the export metadata[, asRole], plus savedTo / savedBytes / symbolCount (or
    saveError) with save_to. Needs LiquidityProviderView.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    answer, refusal = await _lp_read(_LP_SYMBOLS_EXPORT, {"liquidityProviderId": lp_id},
                                     as_role, _LP_500_HINT)
    if refusal:
        return json.dumps(refusal, indent=2)
    result = await _save_signed_url(answer, save_to)
    if isinstance(result, dict):
        result = _with_role(result, as_role)
    if isinstance(result, dict) and result.get("savedTo"):
        count = _xlsx_data_rows(result["savedTo"])
        if count is not None:
            result["symbolCount"] = count
        if count == 0:
            result["warning"] = (
                "the sheet holds no symbols: either the LP has none (no symbol of it is in "
                "a liquidity pool), or the Cloud failed to read them - it answers a "
                "header-only sheet for both. Check with get_liquidity_provider_symbols")
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity providers: change an LP's existing symbols", annotations=_CLOUD_WRITE)
async def update_lp_symbols(
    lp_id: int,
    changes: list[dict[str, Any]],
    dry_run: bool = False,
    as_role: str = "full",
) -> str:
    """Change the LP-side name, markup or price filter of an LP's existing symbols.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: POST liquidity-provider/symbols/import, an Excel upload the tool builds.

    ACTS ON THE RUNNING LP AT ONCE, no restart: a changed symbol is unsubscribed and
    subscribed again under its LP-side name, and its quotes stop for a moment in every
    pool the LP feeds. A wrong LP-side name = no quotes for the symbol. A stopped LP
    takes the change when it starts.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        changes: one dict per symbol: "name" (the core symbol, letter case aside) plus
            the fields to change:
              connectorSymbolName: the instrument as the LP names it, e.g. "EUR/USD".
              markup: a whole number, 0 = none; the LP lowers its bid and raises its
                  ask by it.
              priceFilter: {percentage | points, tickCount} - a price spike, in percent
                  or in points, and the number of ticks to filter; null removes it.
        dry_run: True returns the plan and sends nothing.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            on the upload alone.

    The tool reads the LP's catalogue and its export first, and sends NOTHING when a
    name is not the LP's (`notFound`): the import cannot add a symbol - one enters the
    LP's catalogue when it is mapped to the LP in a liquidity pool
    (apply_liquidity_pool_symbol_configuration). A field a change leaves out keeps what
    the LP holds (the import overwrites all three); a symbol that would not change is
    not sent.

    Returns {ok, updated[{name, changed{field: [from, to]}}], failed[{name, message[,
    differs]}], catalogue{before, after}, import{httpStatus, rowsSent, rowsAnswered[,
    error, body]}, unchanged[][, asRole]}: updated is read back from the LP. The Cloud
    answers 200 and Success even when the LP did not take a row - failed lists such a
    row. Or {error, ...}: nothing was sent.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    if not changes:
        return json.dumps({"error": "changes is empty - nothing to change."}, indent=2)
    allowed = {"name", *_LP_SYMBOL_FIELDS}
    wanted: list[dict[str, Any]] = []
    for index, change in enumerate(changes):
        try:
            if not isinstance(change, dict) or not isinstance(change.get("name"), str) \
                    or not change["name"].strip():
                raise ValueError("name is missing")
            unknown = sorted(set(change) - allowed)
            if unknown:
                raise ValueError(f"unknown key(s) {unknown} - the keys are {sorted(allowed)}")
            if not set(change) & set(_LP_SYMBOL_FIELDS):
                raise ValueError("no field to change")
            clean: dict[str, Any] = {"name": change["name"].strip()}
            if "connectorSymbolName" in change:
                clean["connectorSymbolName"] = _lp_connector_name(change["connectorSymbolName"])
            if "markup" in change:
                clean["markup"] = _whole_number(change["markup"], "markup")
            if "priceFilter" in change:
                clean["priceFilter"] = _lp_filter_arg(change["priceFilter"])
        except ValueError as exc:
            return json.dumps({"error": f"changes[{index}]: {exc}. Nothing was sent."}, indent=2)
        wanted.append(clean)
    twice = _names_twice([change["name"] for change in wanted])
    if twice:
        return json.dumps({"error": f"{twice} listed more than once (letter case aside). "
                                    "Nothing was sent."}, indent=2)

    before = await _read_lp_catalogue(lp_id)
    plan, unchanged, refusal = _plan_lp_symbols(before, wanted)
    if refusal:
        return json.dumps(refusal, indent=2)
    return await _finish_lp_symbols(lp_id, plan, unchanged, before, dry_run, as_role)


@mcp.tool(title="Liquidity providers: import an edited LP symbol sheet", annotations=_CLOUD_WRITE)
async def import_lp_symbols(
    lp_id: int,
    file_path: str,
    dry_run: bool = False,
    as_role: str = "full",
) -> str:
    """Import an LP symbol sheet a person edited; it ACTS ON THE RUNNING LP AT ONCE.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    As update_lp_symbols does. Endpoint: POST liquidity-provider/symbols/import.

    The file is what export_lp_symbols saves: the first sheet, its 6 columns in order, a
    row per symbol the LP has. Each row sets the LP-side name, the markup and the price
    filter of its symbol - EMPTY PRICE-FILTER CELLS MEAN NO FILTER. Symbols the file does
    not list are left alone. The tool does not upload the file as it is: it compares
    every row with what the LP holds and uploads only the rows that change something.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        file_path: the .xlsx: a file name or a full path in the user's folder for files.
        dry_run: True returns the plan and sends nothing.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME) on the upload alone - the tool's reads keep
            the main PAT; any other value is refused, nothing sent.

    Nothing is sent, and {error, ...} is returned, when
      - a row is invalid (`invalidRows[{row, name, problem}]`): an empty LP-side name, a
        markup that is not a whole number, a price spike without a tick count or in both
        units, a symbol listed twice, a header that is not the export's;
      - a row names a symbol the LP does not have (`notFound`).
    plan = [{name, changed{field: [from, to]}}].

    Returns as update_lp_symbols: updated, failed, catalogue and import read back from
    the LP; unchanged = how many rows change nothing.
    """
    file_path = _local_path(file_path)
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    sheet_rows, problem = _read_sheet(file_path, _LP_SYMBOL_COLUMNS, "symbol sheet of an LP")
    if problem:
        return json.dumps({"error": f"{problem}. Nothing was sent."}, indent=2)
    if not sheet_rows:
        return json.dumps({"error": "the sheet holds no symbol rows - nothing to import."},
                          indent=2)
    wanted: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in sheet_rows:
        cells = item["cells"]
        name = _cell_text(cells[0])
        try:
            if not name:
                raise ValueError("Core symbol is not filled")
            if name.lower() in seen:
                raise ValueError(f"the symbol is in row {seen[name.lower()]} as well")
            seen[name.lower()] = item["row"]
            if cells[2] in (None, ""):
                raise ValueError("Markup is not filled")
            wanted.append({"name": name,
                           "connectorSymbolName": _lp_connector_name(_cell_text(cells[1])),
                           "markup": _whole_number(cells[2], "Markup"),
                           "priceFilter": _lp_filter(cells[3], cells[4], cells[5])})
        except ValueError as exc:
            invalid.append({"row": item["row"], "name": name, "problem": str(exc)})
    if invalid:
        return json.dumps({
            "error": f"{len(invalid)} row(s) of the file are invalid. Nothing was sent.",
            "invalidRows": invalid[:50],
            "fix": "correct the rows in the file, or take them out, and repeat",
        }, indent=2)

    before = await _read_lp_catalogue(lp_id)
    plan, unchanged, refusal = _plan_lp_symbols(before, wanted)
    if refusal:
        return json.dumps(refusal, indent=2)
    # a whole export comes back: the rows it leaves as they are are counted, not listed
    return await _finish_lp_symbols(lp_id, plan, len(unchanged), before, dry_run, as_role)


# ---------------------------------------------------------------------------
# The LP's whole symbol list in one request: PUT liquidity-provider/symbols (a Cloud release
# after v26.12.3). What the Cloud does with it:
#   - the LP then holds exactly the list sent: a symbol left out is REMOVED, and its own
#     execution timeout is cleared. An emptied list stops the connector and turns its
#     auto-start off;
#   - a name is matched exactly, letter case included. A name the LP does not hold is
#     refused (the route adds no symbol), and so is leaving out a symbol a matching engine
#     that is not deleted uses - 400, naming each symbol;
#   - an entry is {name, connectorSymbolName, markup, priceFilter}: a missing markup is 0,
#     a missing or null priceFilter turns the filter off. priceFilter is
#     {priceChangePercentage | priceChangePoints, tickCount}: both spikes, or a spike of
#     0, are refused;
#   - the connector name of EVERY entry is checked (not blank, at most 50 characters, no
#     control character), also one the request does not change;
#   - the LP itself must be Running, Stopped, NotConfigured or Configured (400 else); a
#     backup, a deleted LP and an unknown id answer 404;
#   - when the liquidity manager refuses the list, 400 and nothing changes - but its
#     answer can be lost after it applied the list ("try later"), so the tool reads the
#     list again after every send and reports what the LP holds.
# The same release adds priceFilter, inUse, matchingEngines, isCoreSymbol and
# description to each row of the read (POST liquidity-provider/symbols). The tool builds
# the list from that read, so a read without inUse is an older Cloud's: its rows carry no
# price filter, and a list built from them would turn every filter off.
# ---------------------------------------------------------------------------

_LP_SETTING_FIELDS = ("connectorSymbolName", "markup", "priceFilter")
_LP_PRICE_FILTER_KEYS = ("priceChangePercentage", "priceChangePoints", "tickCount")
_LP_SET_SYMBOLS_TIMEOUT = 120.0   # the Cloud asks the liquidity manager once per removal too


def _lp_setting(row: dict[str, Any]) -> dict[str, Any]:
    """A symbol as the symbol-list write takes it - {name, connectorSymbolName, markup,
    priceFilter} - from a row of the read. The read writes the markup as a decimal; the
    write takes a whole number."""
    markup = row.get("markup")
    if isinstance(markup, float) and markup.is_integer():
        markup = int(markup)
    return {"name": row.get("name"), "connectorSymbolName": row.get("connectorSymbolName"),
            "markup": 0 if markup is None else markup, "priceFilter": row.get("priceFilter")}


def _same_value(one: Any, other: Any) -> bool:
    """Equal, with numbers compared as numbers (2 and 2.0, 0.1 as a decimal and a double)."""
    def number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if number(one) and number(other):
        return math.isclose(one, other, rel_tol=1e-9, abs_tol=1e-12)
    if isinstance(one, tuple) and isinstance(other, tuple) and len(one) == len(other):
        return all(_same_value(a, b) for a, b in zip(one, other))
    return one == other


def _lp_setting_diff(have: dict[str, Any], want: dict[str, Any]) -> dict[str, list[Any]]:
    """{field: [held, wanted]} for the fields in which two symbol settings differ, read as
    the Cloud reads them: a missing markup is 0, a missing price filter is off, and a
    missing spike or tick count of a filter is null / 0."""
    def comparable(field: str, value: Any) -> Any:
        if field == "markup":
            return 0 if value is None else value
        if field == "priceFilter" and isinstance(value, dict):
            return (value.get("priceChangePercentage"), value.get("priceChangePoints"),
                    value.get("tickCount") or 0)
        return value
    return {field: [have.get(field), want.get(field)] for field in _LP_SETTING_FIELDS
            if not _same_value(comparable(field, have.get(field)),
                               comparable(field, want.get(field)))}


async def _read_lp_symbol_list(lp_id: int) -> list[dict[str, Any]]:
    """The rows of the LP's symbol read, in its order. Raises what the read raises, and
    when a row has no name: a list built without it would remove the symbol."""
    listed = await _post_500_hint(_LP_SYMBOLS, {"liquidityProviderId": lp_id}, _LP_500_HINT)
    rows = listed.get("items") if isinstance(listed, dict) else None
    if not isinstance(rows, list) or not all(
            isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]
            for row in rows):
        raise RuntimeError("the read of the LP's symbols holds a row the tool cannot read "
                           "(no name) - nothing was sent")
    # The read takes no page and returns every symbol (hasMore false, total =
    # the count). Should a Cloud ever page it, a list built from one page would remove
    # every symbol beyond it: an answer that says it is not whole stops the tool.
    meta = listed.get("metaData")
    if isinstance(meta, dict):
        total = meta.get("total")
        more = isinstance(total, int) and not isinstance(total, bool) and total > len(rows)
        if meta.get("hasMore") is True or more:
            raise RuntimeError(
                f"the read of the LP's symbols is not whole: it holds {len(rows)} rows and "
                f"its metaData says {'hasMore' if meta.get('hasMore') is True else total} - "
                "a list built from it would remove the symbols it leaves out. Nothing was "
                "sent")
    return rows


def _lp_symbol_changes(changes: list[Any], remove: list[Any]) -> tuple[list[dict[str, Any]], str]:
    """(the changes, checked; a refusal or ""). Only the shape is checked - a key the
    Cloud would drop without a word, a name the tool cannot look up - never a value."""
    allowed = {"name", *_LP_SETTING_FIELDS}
    for index, change in enumerate(changes):
        where = f"changes[{index}]"
        if not isinstance(change, dict) or not isinstance(change.get("name"), str) \
                or not change["name"].strip():
            return [], f"{where}: name is missing."
        unknown = sorted(set(change) - allowed)
        if unknown:
            return [], (f"{where}: unknown key(s) {unknown} - the keys are {sorted(allowed)}; "
                        "the Cloud drops a key it does not know without a word.")
        if not set(change) & set(_LP_SETTING_FIELDS):
            return [], f"{where}: no field to change."
        price_filter = change.get("priceFilter")
        if isinstance(price_filter, dict):
            unknown = sorted(set(price_filter) - set(_LP_PRICE_FILTER_KEYS))
            if unknown:
                return [], (f"{where}: unknown key(s) {unknown} in priceFilter - the keys are "
                            f"{list(_LP_PRICE_FILTER_KEYS)} (null turns the filter off); the "
                            "Cloud drops a key it does not know without a word.")
    for index, name in enumerate(remove):
        if not isinstance(name, str) or not name.strip():
            return [], f"remove[{index}]: a symbol name is missing."
    return [dict(change) for change in changes], ""


def _plan_lp_symbol_list(rows: list[dict[str, Any]], changes: list[dict[str, Any]],
                         remove: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any], str]:
    """(the list to send, {change, remove, unchanged}, a refusal or "") for the changes
    and removals asked for, applied to the rows the LP holds.

    A name is looked up exactly, then letter case aside when one held symbol fits; the
    list carries the held name, which is what the Cloud matches.
    """
    exact = {row["name"]: row for row in rows}
    folded: dict[str, list[str]] = {}
    for row in rows:
        folded.setdefault(row["name"].lower(), []).append(row["name"])

    def held(name: str) -> str | None:
        name = name.strip()
        if name in exact:
            return name
        alike = folded.get(name.lower(), [])
        return alike[0] if len(alike) == 1 else None

    missing = [n for n in [c["name"] for c in changes] + remove if held(n) is None]
    if missing:
        return [], {"notFound": missing}, (
            "The LP does not hold these symbols (a name is matched exactly, or letter case "
            "aside when one held symbol fits). This route adds no symbol: one enters an "
            "LP's list when it is mapped to the LP in a liquidity pool "
            "(apply_liquidity_pool_symbol_configuration).")
    wanted = {held(c["name"]): c for c in changes}
    leaving = {held(n) for n in remove}
    asked = [held(c["name"]) for c in changes] + [held(n) for n in remove]
    twice = sorted({n for n in asked if asked.count(n) > 1})
    if twice:
        return [], {"listedTwice": twice}, (
            "A symbol is listed more than once, in changes, in remove or in both.")

    plan: dict[str, Any] = {"change": [], "remove": [], "unchanged": []}
    to_send: list[dict[str, Any]] = []
    for row in rows:
        name, have = row["name"], _lp_setting(row)
        if name in leaving:
            plan["remove"].append({
                "name": name, "inUse": row.get("inUse"),
                "matchingEngines": [e.get("name") for e in row.get("matchingEngines") or []
                                    if isinstance(e, dict)]})
            continue
        change = wanted.get(name)
        want = have if change is None else {
            **have, **{f: change[f] for f in _LP_SETTING_FIELDS if f in change}}
        if change is not None:
            differs = _lp_setting_diff(have, want)
            if differs:
                plan["change"].append({"name": name, "changed": differs})
            else:
                plan["unchanged"].append(name)
        to_send.append(want)
    return to_send, plan, ""


def _plan_given_lp_symbols(rows: list[dict[str, Any]] | None,
                           symbols: list[Any]) -> dict[str, Any]:
    """What a whole list given by the caller would do to the rows the LP holds: {change,
    remove, notHeld}. Names are compared exactly, as the Cloud does. Without the rows -
    the read failed - only the count is known."""
    if rows is None:
        return {"heldNotRead": True}
    given = {entry["name"]: entry for entry in symbols
             if isinstance(entry, dict) and isinstance(entry.get("name"), str)}
    held = {row["name"]: row for row in rows}
    plan: dict[str, Any] = {"change": [], "remove": [], "notHeld": sorted(set(given) - set(held))}
    for name, row in held.items():
        if name not in given:
            plan["remove"].append({
                "name": name, "inUse": row.get("inUse"),
                "matchingEngines": [e.get("name") for e in row.get("matchingEngines") or []
                                    if isinstance(e, dict)]})
            continue
        differs = _lp_setting_diff(_lp_setting(row), given[name])
        if differs:
            plan["change"].append({"name": name, "changed": differs})
    return plan


def _lp_symbol_plan_warnings(plan: dict[str, Any], to_send: int, held: int | None) -> list[str]:
    """What the Cloud will do with a planned list that the caller should know first."""
    warnings: list[str] = []
    in_use = [entry["name"] for entry in plan.get("remove") or [] if entry.get("inUse")]
    if in_use:
        warnings.append(
            f"in use by a matching engine: {in_use} - the Cloud refuses a list that leaves "
            "such a symbol out (400). Take it out of the liquidity pools first "
            "(remove_liquidity_pool_symbol_configuration)")
    if plan.get("notHeld"):
        warnings.append("notHeld: the Cloud refuses a list with a symbol the LP does not "
                        "hold (400)")
    if to_send == 0 and held:
        warnings.append("the list is empty: the Cloud then stops the connector and turns "
                        "its auto-start off")
    return warnings


async def _send_lp_symbol_list(lp_id: int, symbols: list[Any], as_role: str,
                               before: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Send the LP's whole symbol list and report what the LP holds afterwards.

    changed, removed and failed come from a second read, not from the answer: the Cloud
    can answer an error after the liquidity manager applied the list, and a 200 says
    nothing about a single symbol.
    """
    out = await _lp_write(
        "PUT", _LP_SYMBOLS, {"liquidityProviderId": lp_id, "symbols": symbols}, as_role,
        "the list may or may not have been applied", timeout=_LP_SET_SYMBOLS_TIMEOUT)
    out.update({"lpId": lp_id, "asRole": as_role, "symbolsSent": len(symbols)})
    sent_ok = bool(out["ok"])
    try:
        after = await _read_lp_symbol_list(lp_id)
    except (httpx.HTTPError, RuntimeError, json.JSONDecodeError) as exc:
        out["ok"] = False
        out["readBack"] = (f"what the LP holds now could not be read ({exc})"[:500]
                           + ": read get_liquidity_provider_symbols before repeating anything")
        return out
    sent = {entry["name"]: entry for entry in symbols
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)}
    now = {row["name"]: _lp_setting(row) for row in after}
    was = None if before is None else {row["name"]: _lp_setting(row) for row in before}
    changed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for name, entry in sent.items():
        if name not in now:
            failed.append({"name": name, "message": "not in the LP's list"})
            continue
        left = _lp_setting_diff(now[name], entry)   # {field: [held, sent]}
        if left:
            failed.append({"name": name, "differs": left,
                           "message": "the LP holds other values than were sent"})
        elif was is not None and name in was:
            differs = _lp_setting_diff(was[name], now[name])
            if differs:
                changed.append({"name": name, "changed": differs})
    failed += [{"name": name, "message": "left out of the list, and the LP still holds it"}
               for name in now if name not in sent]
    removed = sorted(set(was) - set(now)) if was is not None else None
    out["changed"], out["removed"] = (changed if was is not None else None), removed
    out["catalogue"] = {"before": None if before is None else len(before), "after": len(after)}
    if sent_ok:
        out["failed"] = failed
        out["ok"] = not failed
    elif changed or removed:
        out["warning"] = ("the Cloud answered with an error, yet the LP's list changed: its "
                          "liquidity manager can apply a list and lose the answer. changed "
                          "and removed say what the LP holds now - do not repeat the call "
                          "before reading them")
    return out


@mcp.tool(title="Liquidity providers: change or remove an LP's symbols", annotations=_CLOUD_WRITE)
async def set_lp_symbols(
    lp_id: int,
    changes: list[dict[str, Any]] | None = None,
    remove: list[str] | None = None,
    symbols: list[Any] | None = None,
    dry_run: bool = False,
    confirm: bool = False,
    as_role: str = "full",
) -> str:
    """Change symbols of an LP's own list, or remove symbols from it.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    ONLY ON A CLOUD THAT HAS THIS ROUTE (a release after v26.12.3); an older
    one answers an empty 404 / 405 and nothing changes: use update_lp_symbols there
    (Excel import, removes nothing).

    Endpoint: PUT liquidity-provider/symbols. It takes the LP's WHOLE list - a symbol
    left out is REMOVED. The tool reads the list, applies `changes` and `remove`, sends
    it and reads it again. ACTS ON THE RUNNING LP AT ONCE. Values go as given; the Cloud
    answers 400 with the reason, also for the removal of a symbol a matching engine
    uses (`inUse`) and for a stored LP-side name it refuses now.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        changes: one dict per symbol: "name" plus the fields to change, the others
            stay: connectorSymbolName (the LP-side name), markup (a whole number),
            priceFilter ({priceChangePercentage | priceChangePoints, tickCount}; null
            = off).
        remove: names of symbols to take out of the list; it needs confirm=True. A
            removed symbol loses its execution timeout; an emptied list stops the LP.
        symbols: INSTEAD of both, the whole list, sent as given - what it leaves out
            is removed. Needs confirm=True. For tests of the Cloud's refusals.
        dry_run: True returns the plan and sends nothing.
        confirm: False = a call that removes symbols returns the plan only.
        as_role: leave at "full"; "lp" / "me" send the permission-test PATs.

    Returns, plan: {dryRun, plan{change[{name, changed{field: [from, to]}}],
    remove[{name, inUse, matchingEngines}], unchanged[, notHeld]}, symbolsToSend[,
    warnings], note}. Returns, sent: {httpStatus, ok, changed[], removed[], failed[],
    catalogue{before, after}[, body, hint, error, warning]} - changed, removed and failed
    are read back from the LP. Or {error}: nothing was sent (`notFound` = names the LP
    does not hold). Needs the LiquidityProviderConfigure permission.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    changes, remove = list(changes or []), list(remove or [])
    if symbols is not None and (changes or remove):
        return _refusal("symbols is the whole list as given: do not pass changes or remove "
                        "with it.")
    if symbols is None and not changes and not remove:
        return _refusal("Nothing to change: give changes, remove or symbols.")

    if symbols is not None:
        try:
            before: list[dict[str, Any]] | None = await _read_lp_symbol_list(lp_id)
        except (httpx.HTTPError, RuntimeError):
            before = None   # the list is the caller's: it is sent whatever the LP holds
        plan = _plan_given_lp_symbols(before, symbols)
        to_send: list[Any] = symbols
        needs_confirm = True
    else:
        changes, refusal = _lp_symbol_changes(changes, remove)
        if refusal:
            return _refusal(refusal)
        before = await _read_lp_symbol_list(lp_id)
        if any("inUse" not in row for row in before):
            return _refusal(
                "This Cloud's read of the LP's symbols has no `inUse`: it is older than the "
                "route this tool sends, and its rows carry no price filter, so a list built "
                "from them would turn every filter off. Use update_lp_symbols here.")
        to_send, plan, refusal = _plan_lp_symbol_list(before, changes, remove)
        if refusal:
            return _refusal(refusal, **plan)
        if not plan["change"] and not plan["remove"]:
            return json.dumps({"ok": True, "changed": [], "removed": [],
                               "unchanged": plan["unchanged"],
                               "note": "the LP already holds these values - nothing was sent"},
                              indent=2)
        needs_confirm = bool(plan["remove"])

    if dry_run or (needs_confirm and not confirm):
        out: dict[str, Any] = {"dryRun": True, "lpId": lp_id, "plan": plan,
                               "symbolsToSend": len(to_send)}
        warnings = _lp_symbol_plan_warnings(plan, len(to_send),
                                            None if before is None else len(before))
        if warnings:
            out["warnings"] = warnings
        out["note"] = "nothing was sent" if dry_run else (
            "nothing was sent: " + ("a whole list given as `symbols`" if symbols is not None
                                    else "a call that removes symbols")
            + " is sent only with confirm=True")
        return json.dumps(out, indent=2)

    result = await _send_lp_symbol_list(lp_id, to_send, as_role, before)
    if symbols is None:
        result["unchanged"] = plan["unchanged"]
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# Execution timeouts of an LP: how long its trade session waits for the LP's answer to an
# order before it treats the order as stale, in milliseconds. One default for every
# symbol (13 000 ms unless set) and an own value per symbol - parameters of the LP's
# trade session (STALE_ORDER_TIMEOUT, <symbol>_STALE_ORDER_TIMEOUT). A symbol set to the
# default loses its own parameter.
#
# A write takes effect at once and reaches beyond the LP: the Cloud also sets the pending
# execution timeout of the liquidity pools the LP feeds with the symbol (on the running
# matching engines: the longest timeout of the symbol's LPs + 2 s) and, for a symbol, of
# the bridges and gateways that take it from such a pool - on the running bridge itself,
# not through its profile.
#
# The tools first check that the LP is one of the client's - by its FIX sessions
# (fix-session/maker) - and send nothing for any other id.
#
# The Excel pair: execution-timeout/export answers a link to a sheet "Execution timeouts"
# of two columns, a row per symbol and the row "[default]"; execution-timeout/import reads
# the first sheet by position. The import tool checks the rows itself and uploads a sheet it
# builds with only the rows that change a value.
# ---------------------------------------------------------------------------

_LP_TIMEOUTS = "/api/v1/config/liquidity-provider/trade-session/execution-timeout"
_LP_TIMEOUT_MAX_ITEMS = 50
_LP_TIMEOUT_WRITE_TIMEOUT = 300.0   # every item also visits the pools and bridges of its symbol
_LP_TIMEOUT_SYMBOL_MAX = 15         # the write refuses a longer symbol name
_LP_TIMEOUT_COLUMNS = ("Core symbol", "Execution timeout (in milliseconds)")
_LP_TIMEOUT_DEFAULT_ROW = "[default]"   # the Core symbol cell of the default's row


async def _lp_fix_sessions(lp_id: int) -> list[dict[str, Any]]:
    """The FIX sessions of one of the client's LPs (fix-session/maker), deleted ones left
    out. Empty when the id is not an LP of this client, or the LP has no session."""
    result = await _post("/api/v1/config/fix-session/maker",
                         {"skip": 0, "take": 1000, "includeDeleted": False, "makers": [lp_id]})
    items = result.get("items") if isinstance(result, dict) else None
    return [row for row in items or []
            if isinstance(row, dict) and str(row.get("makerId")) == str(lp_id)]


async def _lp_trade_session(lp_id: int) -> tuple[str | None, dict[str, Any] | None]:
    """(the name of the LP's trade session, None), or (None, the refusal) when the id is
    not an LP of this client with a trade session."""
    sessions = await _lp_fix_sessions(lp_id)
    trade = [s.get("fixSessionName") for s in sessions if s.get("fixSessionType") == "TradeSession"]
    if not sessions:
        return None, {"error": f"{lp_id} is not a liquidity provider of this client with a "
                               "FIX session. Nothing was sent.",
                      "fix": "get_fix_sessions_by_maker lists the client's LPs (makerId) "
                             "and their sessions"}
    if not trade:
        return None, {"error": f"LP {lp_id} has no trade session, and the execution timeouts "
                               "are parameters of it. Nothing was sent."}
    return trade[0], None


def _lp_timeout_rows(result: Any) -> tuple[Any, dict[str, dict[str, Any]], Any]:
    """(the default, {lower-cased symbol: {coreSymbol, executionTimeout}}, refs) of an LP,
    from the answer of execution-timeout/all: a row per symbol of the LP plus one
    without a symbol."""
    default = None
    rows: dict[str, dict[str, Any]] = {}
    for item in (result.get("items") or []) if isinstance(result, dict) else []:
        if not isinstance(item, dict):
            continue
        if item.get("coreSymbol") in (None, ""):
            default = item.get("executionTimeout")
        else:
            rows[str(item["coreSymbol"]).lower()] = {
                "coreSymbol": item["coreSymbol"], "executionTimeout": item.get("executionTimeout")}
    return default, rows, result.get("refs") if isinstance(result, dict) else None


async def _read_lp_timeouts(lp_id: int) -> tuple[Any, dict[str, dict[str, Any]], Any]:
    """_lp_timeout_rows of the LP's timeouts, read with the main PAT."""
    return _lp_timeout_rows(await _post(_LP_TIMEOUTS + "/all", {"liquidityProviderId": lp_id}))


async def _plan_lp_timeouts(
    lp_id: int, wanted: list[dict[str, Any]], name_max: int | None = None,
) -> tuple[list[dict[str, Any]], list[str | None], dict[str, Any] | None]:
    """(the timeouts that change [{coreSymbol, from, to}], the names that keep their value,
    None) for wanted [{coreSymbol - None the default, executionTimeout}]; or ([], [], the
    refusal) when the id is not an LP of this client with a trade session, when the LP
    does not serve a symbol, or when a stored name is longer than name_max. Reads with
    the main PAT; sends nothing else."""
    _, refusal = await _lp_trade_session(lp_id)
    if refusal:
        return [], [], refusal
    default, rows, _ = await _read_lp_timeouts(lp_id)
    missing = [w["coreSymbol"] for w in wanted
               if w["coreSymbol"] and w["coreSymbol"].lower() not in rows]
    if missing:
        return [], [], {
            "error": "the LP does not serve these symbols, and the Cloud would store a "
                     "timeout under any name. Nothing was sent.",
            "notFound": missing,
            "fix": "get_lp_execution_timeouts(include_all=True) lists the LP's symbols",
        }
    too_long = [rows[w["coreSymbol"].lower()]["coreSymbol"] for w in wanted
                if name_max is not None and w["coreSymbol"]
                and len(rows[w["coreSymbol"].lower()]["coreSymbol"]) > name_max]
    if too_long:
        return [], [], {"error": f"{too_long}: the write refuses a symbol name longer than "
                                 f"{name_max} characters. Nothing was sent."}
    plan: list[dict[str, Any]] = []
    unchanged: list[str | None] = []
    for w in wanted:
        row = rows.get((w["coreSymbol"] or "").lower())
        name, held = (row["coreSymbol"], row["executionTimeout"]) if row else (None, default)
        if held == w["executionTimeout"]:
            unchanged.append(name)
        else:
            plan.append({"coreSymbol": name, "from": held, "to": w["executionTimeout"]})
    return plan, unchanged, None


def _lp_timeout_answer(answer: dict[str, Any], sent: dict[str, int],
                       as_role: str) -> tuple[dict[str, Any], dict[str, str]]:
    """(the summary of a timeout write's answer, the Cloud's message per lower-cased symbol
    it did not take - "" the default). An item without `resource` is not a timeout: it is
    the refusal of a row or of the whole file by the import - `error` in the summary."""
    summary: dict[str, Any] = {"httpStatus": answer.get("httpStatus"), **sent}
    reply = answer.get("body")
    if not answer.get("ok"):
        detail = reply.get("detail") or reply.get("title") if isinstance(reply, dict) else reply
        summary["error"] = answer.get("error") or f"HTTP {answer.get('httpStatus')}: {detail}"
    if answer.get("hint"):
        summary["hint"] = answer["hint"]
    if as_role != "full" and not answer.get("ok") and reply is not None:
        summary["body"] = reply   # a permission test reads the Cloud's own refusal
    said: dict[str, str] = {}
    refused: list[str] = []
    for item in (reply.get("items") or []) if isinstance(reply, dict) else []:
        if not isinstance(item, dict) or str(item.get("status", "")).lower() == "success":
            continue
        message = str(item.get("message") or "the Cloud gave no message")
        if isinstance(item.get("resource"), dict):
            said[str(item["resource"].get("coreSymbol") or "").lower()] = message
        else:
            refused.append(message)
    if refused and "error" not in summary:
        summary["error"] = " | ".join(refused)
    return summary, said


# A bridge or gateway gets the LP's timeout + 2 s. 13 000 ms makes 15 s, the bridges' own
# default, so the Cloud removes the parameter there instead of setting it - and reads the
# component's configuration first. With such a component Offline that read fails and the
# item is Failed; any other value is set.
_LP_TIMEOUT_AT_BRIDGE_DEFAULT = 13_000
_LP_TIMEOUT_AT_BRIDGE_DEFAULT_HINT = (
    "13 000 ms is the bridges' default once 2 s are added, so the Cloud removes the "
    "parameter on each bridge and gateway that takes the symbol, reading its configuration "
    "first: one of them Offline (get_bridge_statuses) fails the item. Other values are set "
    "even then.")


async def _lp_timeouts_outcome(lp_id: int, plan: list[dict[str, Any]], unchanged: Any,
                               summary: dict[str, Any], said: dict[str, str], sent_as: str,
                               as_role: str) -> str:
    """The result of a timeout write: what a second read shows the LP holds, with the
    Cloud's messages. sent_as: the key of the summary - "put" or "import"."""
    try:
        default_after, rows_after, _ = await _read_lp_timeouts(lp_id)
    except httpx.HTTPError as exc:
        return json.dumps(_with_role(
            {"ok": False, sent_as: summary,
             "readBack": f"the timeouts were sent, but they could not be read "
                         f"back ({exc}): read get_lp_execution_timeouts before "
                         "repeating anything"}, as_role), indent=2)
    updated: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for p in plan:
        key = (p["coreSymbol"] or "").lower()
        now = default_after if p["coreSymbol"] is None \
            else (rows_after.get(key) or {}).get("executionTimeout")
        if now == p["to"]:
            updated.append(p)
        else:
            item = {"coreSymbol": p["coreSymbol"], "holds": now,
                    "message": said.get(key) or summary.get("error")
                    or "the LP holds another value than was sent"}
            if p["to"] == _LP_TIMEOUT_AT_BRIDGE_DEFAULT:
                item["hint"] = _LP_TIMEOUT_AT_BRIDGE_DEFAULT_HINT
            failed.append(item)
    return json.dumps(_with_role({"ok": not failed, "updated": updated, "unchanged": unchanged,
                                  "failed": failed, sent_as: summary}, as_role), indent=2)


_LP_SKIPPED = ("skipped: the tool sent the request without its own checks - this is the "
               "Cloud's answer as it came")


def _lp_timeouts_unchecked(lp_id: int, answer: dict[str, Any], as_role: str,
                           **sent: Any) -> str:
    """The Cloud's answer to a timeout call sent past the tool's own checks
    (skip_local_check): {lpId, localCheck, ...sent, httpStatus, ok[, body, hint]}."""
    return json.dumps(_with_role({"lpId": lp_id, "localCheck": _LP_SKIPPED, **sent, **answer},
                                 as_role), indent=2)


@mcp.tool(title="Liquidity providers: read an LP's execution timeouts", annotations=_READ_ONLY)
async def get_lp_execution_timeouts(
    lp_id: int,
    include_all: bool = False,
    as_role: str = "full",
    skip_local_check: bool = False,
) -> str:
    """Read the execution timeouts of one liquidity provider.

    Endpoint: POST liquidity-provider/trade-session/execution-timeout/all.

    An execution timeout is how long the LP's trade session waits for the LP's answer to
    an order before it treats the order as stale, in milliseconds. One value applies to
    every symbol - the default, 13 000 ms unless set - and a symbol may have its own.
    Both are parameters of the trade session; set_lp_execution_timeouts changes them.

    The tool first checks that the LP is one of this client's, by its FIX sessions
    (get_fix_sessions_by_maker), and sends nothing for any other id.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        include_all: True also returns every symbol's value (`items`).
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME) on the timeouts read - the check of the FIX
            sessions keeps the main PAT; any other value is refused, nothing sent. A
            refusal is then returned, {httpStatus, ok, asRole, body}, not raised.
        skip_local_check: True sends the read without the FIX-session check, for refusal
            tests (an LP outside the role, an unknown id): a refusal comes back as
            {lpId, localCheck, httpStatus, ok, body}, not raised.

    Returns {lpId, tradeSession, default, overrides[{coreSymbol, executionTimeout}],
    symbolCount[, items, asRole]}: overrides are the symbols whose value is not the
    default; symbolCount counts the symbols of the LP. Or {error, fix}: nothing was
    sent. Needs LiquidityProviderView.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    if skip_local_check:
        trade = None
        answer = await _post_status(_LP_TIMEOUTS + "/all", {"liquidityProviderId": lp_id},
                                    as_role=as_role)
        if not (answer["ok"] and isinstance(answer.get("body"), dict)):
            return _lp_timeouts_unchecked(lp_id, answer, as_role)
        listed = answer["body"]
    else:
        trade, refusal = await _lp_trade_session(lp_id)
        if refusal:
            return json.dumps(refusal, indent=2)
        listed, refusal = await _lp_read(_LP_TIMEOUTS + "/all", {"liquidityProviderId": lp_id},
                                         as_role)
        if refusal:
            return json.dumps({"lpId": lp_id, **refusal}, indent=2)
    default, rows, refs = _lp_timeout_rows(listed)
    session = refs.get("session") if isinstance(refs, dict) else None
    out: dict[str, Any] = {
        "lpId": lp_id,
        "tradeSession": session.get("name") if isinstance(session, dict) else trade,
        "default": default,
        "overrides": [row for row in rows.values() if row["executionTimeout"] != default],
        "symbolCount": len(rows),
    }
    if include_all:
        out["items"] = list(rows.values())
    if skip_local_check:
        out["localCheck"] = _LP_SKIPPED
    return json.dumps(_with_role(out, as_role), indent=2)


@mcp.tool(title="Liquidity providers: set an LP's execution timeouts", annotations=_CLOUD_WRITE)
async def set_lp_execution_timeouts(
    lp_id: int,
    timeouts: list[dict[str, Any]],
    allow_default: bool = False,
    dry_run: bool = False,
    as_role: str = "full",
    skip_local_check: bool = False,
) -> str:
    """Set the execution timeouts of one liquidity provider, in milliseconds.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    Endpoint: PUT liquidity-provider/trade-session/execution-timeout.

    TAKES EFFECT AT ONCE and reaches beyond the LP: the LP's running trade session, the
    pending execution timeout of the pools the LP feeds with the symbol (the longest
    timeout of the symbol's LPs + 2 s), and the running bridges and gateways that take
    the symbol from such a pool.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        timeouts: [{coreSymbol, executionTimeout}] - coreSymbol a symbol the LP serves
            (letter case aside), or null for the default of every symbol without its own
            value; executionTimeout 1 ms or more. A symbol set to the default loses its
            own value. Up to 50 a call.
        allow_default: True lets the call change the default. It changes every symbol of
            the LP that has no own value, and the defaults of the pools and bridges.
        dry_run: True returns the plan and sends nothing.
        as_role: leave at "full"; "lp" / "me" send a permission-test PAT on the PUT alone.
        skip_local_check: True sends the items as given, past the LP and symbol checks
            (refusal tests); returns the Cloud's answer, no read-back.

    The tool checks first that the LP is one of this client's (get_fix_sessions_by_maker)
    and reads its timeouts; it sends NOTHING for another id, for a symbol the LP does not
    serve (`notFound`), for a default change without allow_default. A value that would
    not change is not sent.

    Returns {ok, updated[{coreSymbol, from, to}], unchanged[], failed[{coreSymbol,
    message, holds[, hint]}], put{httpStatus, itemsSent[, error, body]}[, asRole]}: updated is
    read back from the LP. httpStatus null = no answer: do NOT repeat -
    get_lp_execution_timeouts first. Or {error, ...}: nothing was sent. Needs
    LiquidityProviderExecutionTimeoutSetup.
    """
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    if not timeouts:
        return json.dumps({"error": "timeouts is empty - nothing to set."}, indent=2)
    if len(timeouts) > _LP_TIMEOUT_MAX_ITEMS:
        return json.dumps({
            "error": f"{len(timeouts)} timeouts in one call; the limit is "
                     f"{_LP_TIMEOUT_MAX_ITEMS}. Nothing was sent.",
            "fix": "send them in batches, one after another",
        }, indent=2)
    wanted: list[dict[str, Any]] = []
    for index, item in enumerate(timeouts):
        try:
            if not isinstance(item, dict) or "executionTimeout" not in item \
                    or set(item) - {"coreSymbol", "executionTimeout"}:
                raise ValueError("an item is {coreSymbol, executionTimeout}; coreSymbol null "
                                 "is the default")
            symbol = item.get("coreSymbol")
            if symbol is not None and not isinstance(symbol, str):
                raise ValueError("coreSymbol is a symbol name, or null for the default")
            ms = _whole_number(item["executionTimeout"], "executionTimeout")
            if ms < 1:
                raise ValueError("executionTimeout must be 1 ms or more")
        except ValueError as exc:
            return json.dumps({"error": f"timeouts[{index}]: {exc}. Nothing was sent."},
                              indent=2)
        wanted.append({"coreSymbol": (symbol or "").strip() or None, "executionTimeout": ms})
    twice = _names_twice([w["coreSymbol"] or "the default" for w in wanted])
    if twice:
        return json.dumps({"error": f"{twice} listed more than once (letter case aside). "
                                    "Nothing was sent."}, indent=2)
    if not allow_default and any(w["coreSymbol"] is None for w in wanted):
        return json.dumps({
            "error": "the call changes the default: it is the timeout of every symbol of the "
                     "LP without a value of its own, and the Cloud also changes the defaults "
                     "of the pools the LP feeds and of their bridges. Nothing was sent.",
            "fix": "repeat with allow_default=True, or set the symbols one by one",
        }, indent=2)

    if skip_local_check:   # a refusal test: the items as given, no LP or symbol check
        body = {"liquidityProviderId": lp_id, "items": wanted}
        if dry_run:
            return json.dumps(_with_role({"dryRun": True, "wouldSend": body,
                                          "note": "nothing was sent"}, as_role), indent=2)
        try:
            answer = await _put_status(_LP_TIMEOUTS, body, timeout=_LP_TIMEOUT_WRITE_TIMEOUT,
                                       **_role_arg(as_role))
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - read "
                               "get_lp_execution_timeouts before repeating"}
        return _lp_timeouts_unchecked(lp_id, answer, as_role, itemsSent=len(wanted))

    plan, unchanged, refusal = await _plan_lp_timeouts(lp_id, wanted, _LP_TIMEOUT_SYMBOL_MAX)
    if refusal:
        return json.dumps(refusal, indent=2)
    if dry_run:
        return json.dumps(_with_role({"dryRun": True, "plan": plan, "unchanged": unchanged,
                                      "note": "nothing was sent"}, as_role), indent=2)
    if not plan:
        return json.dumps(_with_role(
            {"ok": True, "updated": [], "unchanged": unchanged,
             "note": "the LP already holds these values - nothing was sent"}, as_role),
            indent=2)

    body = {"liquidityProviderId": lp_id,
            "items": [{"coreSymbol": p["coreSymbol"], "executionTimeout": p["to"]} for p in plan]}
    try:
        answer = await _put_status(_LP_TIMEOUTS, body, timeout=_LP_TIMEOUT_WRITE_TIMEOUT,
                                   **_role_arg(as_role))
    except httpx.TransportError as exc:
        answer = {"httpStatus": None, "ok": False,
                  "error": f"no answer from the Cloud ({type(exc).__name__}) - the timeouts "
                           "may still have been set: do NOT repeat, read "
                           "get_lp_execution_timeouts"}
    summary, said = _lp_timeout_answer(answer, {"itemsSent": len(plan)}, as_role)
    return await _lp_timeouts_outcome(lp_id, plan, unchanged, summary, said, "put", as_role)


def _write_lp_timeout_sheet(plan: list[dict[str, Any]], path: str) -> None:
    """Write the planned timeouts as the sheet execution-timeout/import reads: the header
    in row 1, then a row per timeout - the import wants the sheet two columns wide and
    reads the default from the row named "[default]"."""
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Execution timeouts"
    sheet.append(list(_LP_TIMEOUT_COLUMNS))
    for entry in plan:
        sheet.append([entry["coreSymbol"] or _LP_TIMEOUT_DEFAULT_ROW, entry["to"]])
    _save_book(workbook, path)


@mcp.tool(title="Liquidity providers: export an LP's execution timeouts to Excel",
          annotations=_FILE_WRITE)
async def export_lp_execution_timeouts(
    lp_id: int,
    save_to: str = "",
    as_role: str = "full",
    skip_local_check: bool = False,
    overwrite: bool = False,
) -> str:
    """Export the execution timeouts of one liquidity provider as an Excel file.

    Endpoint: POST liquidity-provider/trade-session/execution-timeout/export.

    The Cloud answers a link, not the rows: {originalFileName, contentType: "XLSX",
    signedUrl}, valid for one hour. Pass save_to to get the file: sheet "Execution
    timeouts", columns Core symbol and Execution timeout (in milliseconds), a row per
    symbol of the LP and the row "[default]" for the default of every symbol without its
    own value. It is the sheet import_lp_execution_timeouts takes back;
    get_lp_execution_timeouts returns the same values as JSON.

    The tool first checks that the LP is one of this client's, by its FIX sessions
    (get_fix_sessions_by_maker), and sends nothing for any other id.

    Gotchas:
      - A header-only sheet means the Cloud could not read the LP's timeouts: it answers
        the link all the same. With save_to the tool counts the rows - rowCount 0 comes
        with a `warning`; check with get_lp_execution_timeouts.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
        as_role: leave at "full". "lp" / "me" send the optional permission-test PATs
            (YB_CLOUD_PAT_TOKEN_LP / _ME) on the export - the check of the FIX sessions
            keeps the main PAT; any other value is refused, nothing sent. A refusal is
            then returned, {httpStatus, ok, asRole, body}, not raised.
        skip_local_check: True sends the export without the FIX-session check, for
            refusal tests: a refusal comes back as {lpId, localCheck, httpStatus, ok, body}.

    Returns the export metadata[, asRole], plus savedTo / savedBytes / rowCount (or
    saveError) with save_to. Or {error, fix}: nothing was sent. Needs
    LiquidityProviderView.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    if skip_local_check:
        sent = await _post_status(_LP_TIMEOUTS + "/export", {"liquidityProviderId": lp_id},
                                  as_role=as_role)
        if not (sent["ok"] and isinstance(sent.get("body"), dict)):
            return _lp_timeouts_unchecked(lp_id, sent, as_role)
        answer = sent["body"]
    else:
        _, refusal = await _lp_trade_session(lp_id)
        if refusal:
            return json.dumps(refusal, indent=2)
        answer, refusal = await _lp_read(_LP_TIMEOUTS + "/export",
                                         {"liquidityProviderId": lp_id}, as_role)
        if refusal:
            return json.dumps({"lpId": lp_id, **refusal}, indent=2)
    result = await _save_signed_url(answer, save_to)
    if isinstance(result, dict):
        result = _with_role(result, as_role)
        if skip_local_check:
            result["localCheck"] = _LP_SKIPPED
    if isinstance(result, dict) and result.get("savedTo"):
        count = _xlsx_data_rows(result["savedTo"])
        if count is not None:
            result["rowCount"] = count
        if count == 0:
            result["warning"] = (
                "the sheet holds no rows, not even the default's: the Cloud could not read "
                "the LP's timeouts and answered a header-only sheet. Check with "
                "get_lp_execution_timeouts")
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity providers: import an LP's execution-timeout sheet",
          annotations=_CLOUD_WRITE)
async def import_lp_execution_timeouts(
    lp_id: int,
    file_path: str,
    allow_default: bool = False,
    dry_run: bool = False,
    as_role: str = "full",
    skip_local_check: bool = False,
) -> str:
    """Import an edited execution-timeout sheet of an LP; it TAKES EFFECT AT ONCE.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    As set_lp_execution_timeouts does, pools and bridges included. Endpoint: POST
    liquidity-provider/trade-session/execution-timeout/import.

    The file is what export_lp_execution_timeouts saves: the first sheet, its 2 columns
    in order, a row per symbol, the row "[default]" for the default. Unlisted symbols are
    left alone. The tool uploads only the rows that change a value.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        file_path: the .xlsx: a file name or a full path in the user's folder for files.
        allow_default: True lets the "[default]" row change the default - every symbol
            without an own value, and the pools' and bridges' defaults.
        dry_run: True returns the plan and sends nothing.
        as_role: leave at "full"; "lp" / "me" send a permission-test PAT on the upload alone.
        skip_local_check: True uploads the file as it is, with none of the checks below
            (refusal tests); returns the Cloud's answer, no read-back.

    Nothing is sent, and {error, ...} is returned, when
      - a row is invalid (`invalidRows[{row, name, problem}]`): no symbol, a timeout that
        is not a whole number of 1 ms or more, a symbol twice, a header not the export's;
      - the LP is not one of this client's with a trade session, or a row names a symbol
        the LP does not serve (`notFound`);
      - the "[default]" row would change the default without allow_default.
    plan = [{coreSymbol, from, to}], coreSymbol null = the default.

    Returns {ok, updated[{coreSymbol, from, to}], unchanged, failed[{coreSymbol, message,
    holds[, hint]}], import{httpStatus, rowsSent[, error, body]}[, asRole]}: updated is read back
    from the LP; unchanged = how many rows change nothing. httpStatus null = no answer:
    do NOT repeat - get_lp_execution_timeouts first. Needs
    LiquidityProviderExecutionTimeoutSetup.
    """
    file_path = _local_path(file_path)
    import pathlib
    import tempfile

    _get_headers(as_role)   # an unknown role, or one without a PAT: raised, nothing sent
    if skip_local_check:   # a refusal test: the file as it is, no check of LP or rows
        if dry_run:
            return json.dumps({"dryRun": True, "wouldUpload": pathlib.Path(file_path).name,
                               "note": "nothing was sent"}, indent=2)
        try:
            answer = await _post_file(_LP_TIMEOUTS + "/import", file_path,
                                      {"liquidityProviderId": lp_id},
                                      timeout=_LP_TIMEOUT_WRITE_TIMEOUT, **_role_arg(as_role))
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - read "
                               "get_lp_execution_timeouts before repeating"}
        return _lp_timeouts_unchecked(lp_id, answer, as_role,
                                      fileSent=pathlib.Path(file_path).name)
    sheet_rows, problem = _read_sheet(file_path, _LP_TIMEOUT_COLUMNS,
                                      "sheet of an LP's execution timeouts")
    if problem:
        return json.dumps({"error": f"{problem}. Nothing was sent."}, indent=2)
    if not sheet_rows:
        return json.dumps({"error": "the sheet holds no timeout rows - nothing to import."},
                          indent=2)
    wanted: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for item in sheet_rows:
        name = _cell_text(item["cells"][0])
        try:
            if not name:
                raise ValueError("Core symbol is not filled")
            if name.lower() in seen:
                raise ValueError(f"the symbol is in row {seen[name.lower()]} as well")
            seen[name.lower()] = item["row"]
            ms = _whole_number(item["cells"][1], "Execution timeout")
            if ms < 1:
                raise ValueError("Execution timeout must be 1 ms or more")
        except ValueError as exc:
            invalid.append({"row": item["row"], "name": name, "problem": str(exc)})
            continue
        is_default = name.lower() == _LP_TIMEOUT_DEFAULT_ROW
        wanted.append({"coreSymbol": None if is_default else name, "executionTimeout": ms})
    if invalid:
        return json.dumps({
            "error": f"{len(invalid)} row(s) of the file are invalid. Nothing was sent.",
            "invalidRows": invalid[:50],
            "fix": "correct the rows in the file, or take them out, and repeat",
        }, indent=2)

    plan, unchanged, refusal = await _plan_lp_timeouts(lp_id, wanted)
    if refusal:
        return json.dumps(refusal, indent=2)
    if not allow_default and any(p["coreSymbol"] is None for p in plan):
        return json.dumps({
            "error": "the [default] row changes the default: it is the timeout of every "
                     "symbol of the LP without a value of its own, and the Cloud also "
                     "changes the defaults of the pools the LP feeds and of their bridges. "
                     "Nothing was sent.",
            "plan": plan,
            "fix": "repeat with allow_default=True, or take the [default] row out of the file",
        }, indent=2)
    # a whole export comes back: the rows it leaves as they are are counted, not listed
    if dry_run:
        return json.dumps(_with_role({"dryRun": True, "plan": plan, "unchanged": len(unchanged),
                                      "note": "nothing was sent"}, as_role), indent=2)
    if not plan:
        return json.dumps(_with_role(
            {"ok": True, "updated": [], "unchanged": len(unchanged),
             "note": "the LP already holds these values - nothing was sent"}, as_role),
            indent=2)

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "execution-timeouts.xlsx"
        _write_lp_timeout_sheet(plan, str(path))
        try:
            answer = await _post_file(_LP_TIMEOUTS + "/import", str(path),
                                      {"liquidityProviderId": lp_id},
                                      timeout=_LP_TIMEOUT_WRITE_TIMEOUT, **_role_arg(as_role))
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the "
                               "timeouts may still have been set: do NOT repeat, read "
                               "get_lp_execution_timeouts"}
    summary, said = _lp_timeout_answer(answer, {"rowsSent": len(plan)}, as_role)
    return await _lp_timeouts_outcome(lp_id, plan, len(unchanged), summary, said, "import",
                                      as_role)


# ===========================================================================
# Matching Engine Tools
# ===========================================================================

async def _me_list_live() -> bool:
    """Whether this Cloud's spec lists matching-engine/all as working, not as a stub: the
    sign of Cloud v26.11.1 or newer, which also reads the statuses of several engines at
    once. False when the spec cannot be read."""
    try:
        doc, _ = await _get_spec("config")
    except Exception:  # noqa: BLE001 - without the spec, the safe way is taken
        return False
    op = (doc["paths"].get(_ME_ALL) or {}).get("post")
    return isinstance(op, dict) and not _op_text(op).get("beta")


@mcp.tool(title="Matching engines: list the engines and their liquidity pools",
          annotations=_READ_ONLY)
async def get_matching_engines(with_status: bool = False) -> str:
    """List the client's matching engines and the liquidity pools of each.

    Endpoint: POST matching-engine/all (Cloud 26.11.1 and newer).

    Each pool carries the ids the pool tools take (get_liquidity_pool_symbol_
    configuration and its two writes): matchingEngineId and liquidityPoolId (from 1000).
    The list has no baseStreamId: those tools default it to 1, the base stream of most
    pools. If one answers 404 "Virtual liquidity pool not found", read the pool's
    baseStreamId in get_bridge_configuration(shape="full", verbose=True, take=1) ->
    refs.liquidityPools.

    The engines follow the PAT's role; the pools follow the roles of the user who issued
    the PAT, so an engine can show fewer pools than it has. An empty list:
    get_faq("empty_list"). Hot / cold backups and deleted engines are not listed.

    Args:
        with_status: also read each engine's state and build (matching-engine/statuses,
            one request for all of them).

    Returns {items[{id, name, location, liquidityPools[{matchingEngineId,
    liquidityPoolId, name}][, status, version]}], metaData{total, hasMore}[, hint,
    statusError]}. id is an int (the Cloud writes a string); location is the data centre.
    An older Cloud answers 501 (a stub): there the engine and pool ids are in
    get_bridge_configuration(shape="full", verbose=True, take=1) -> refs.liquidityPools.
    """
    result = await _post(_ME_ALL, {})
    for engine in result.get("items") or []:
        if not isinstance(engine, dict):
            continue
        engine["id"] = _int_id(engine.get("id"))
        engine["liquidityPools"] = [
            {"matchingEngineId": engine["id"], "liquidityPoolId": pool.get("id"),
             "name": pool.get("name")}
            for pool in engine.get("liquidityPools") or [] if isinstance(pool, dict)]
    if with_status:
        await _add_states(result, _ME_STATUSES, "matchingEngineIds")
    return json.dumps(_hint_if_empty(result, "empty_list"), indent=2)


@mcp.tool(title="Matching engines: state and build", annotations=_READ_ONLY)
async def get_matching_engine_statuses(
    matching_engine_ids: list[int] | int,
) -> str:
    """Read the state and build of matching engines.

    Endpoint: POST matching-engine/statuses.

    On a Cloud whose spec lists matching-engine/all as working (26.11.1 and newer) the
    ids go in one request. On an older one the tool sends ONE REQUEST PER ID: asked about
    several engines at once, such a Cloud answers `Unknown` with a null version for
    healthy ones.

    Args:
        matching_engine_ids: one matching-engine id or a list of them
            (get_matching_engines: `id`).

    Returns {items[{id, status, version}], metaData{total, hasMore}[, notReturned]}.
      - id: a string.
      - status: Running, or Unknown when the engine does not answer; an engine that is
        being created or deleted reports that state instead.
      - version: the engine build, null unless Running.
      - notReturned: ids you asked for that are missing from items. The Cloud drops an
        id that does not exist or belongs to another client without an error — a
        missing row is not "Unknown".
    """
    ids = _id_list(matching_engine_ids)
    if len(ids) > 1 and await _me_list_live():
        answer = await _post(_ME_STATUSES, {"matchingEngineIds": ids})
        return json.dumps(_note_missing_ids(answer, ids), indent=2)
    items: list[Any] = []
    for me_id in ids:
        answer = await _post(_ME_STATUSES, {"matchingEngineIds": [me_id]})
        items.extend(answer.get("items") or [] if isinstance(answer, dict) else [])
    result = {"items": items, "metaData": {"total": len(items), "hasMore": False}}
    return json.dumps(_note_missing_ids(result, ids), indent=2)


# ===========================================================================
# Component Validation
# ===========================================================================

# Valid ValidationSeverity values (serialized as strings by the API).
_VALIDATION_SEVERITIES = ("Info", "Warning", "Error", "Critical")
_VALIDATION_SHAPES = ("compact", "summary", "full")
# The fields of a compact issue, in this order; relatedComponentId only when it is set.
_VALIDATION_COMPACT = ("componentId", "severity", "code", "message", "relatedComponentId")
# Where an issue names its symbol: these context keys, else "symbol '<name>'" in the
# message (ME_SYMBOL_NO_MAKERS, ME_VLP_INVALID_COMPONENT and others have no context).
_VALIDATION_SYMBOL_KEYS = ("EcnSymbolName", "Symbol", "CoreSymbol")
_VALIDATION_SYMBOL_RE = re.compile(r"\bsymbol '([^']+)'", re.IGNORECASE)


def _validation_symbol(issue: dict[str, Any]) -> str | None:
    """The symbol a validation issue names, or None."""
    context = issue.get("context")
    if isinstance(context, dict):
        for key in _VALIDATION_SYMBOL_KEYS:
            if context.get(key):
                return str(context[key])
    found = _VALIDATION_SYMBOL_RE.search(str(issue.get("message") or ""))
    return found.group(1) if found else None


def _validation_components(issues: list[dict[str, Any]],
                           refs: Any) -> list[dict[str, Any]]:
    """One entry per component with issues: its name, the time of its run, the counts."""
    names = {str(c.get("id")): c.get("name") for c in (refs or {}).get("components") or []
             if isinstance(c, dict)} if isinstance(refs, dict) else {}
    out: dict[str, dict[str, Any]] = {}
    for issue in issues:
        key = str(issue.get("componentId"))
        entry = out.setdefault(key, {"componentId": issue.get("componentId"),
                                     "name": names.get(key),
                                     "validatedAt": issue.get("validatedAt"),
                                     "issues": 0, "byCode": {}})
        entry["issues"] += 1
        code = str(issue.get("code"))
        entry["byCode"][code] = entry["byCode"].get(code, 0) + 1
    return list(out.values())


@mcp.tool(title="Components: latest configuration validation results", annotations=_READ_ONLY)
async def get_component_validation_results(
    component_ids: list[int] | None = None,
    error_code: str | None = None,
    severities: list[str] | None = None,
    symbol_search: str | None = None,
    shape: str = "compact",
    skip: int = 0,
    take: int = 100,
) -> str:
    """Get the latest component-configuration validation results of the client.

    The Cloud validates bridges, matching engines and FIX servers after every bridge /
    FIX session-set profile run and once an hour, and keeps the latest run per component;
    a component with no issues is left out. This tool does NOT start a validation: apply
    a profile (apply_bridge_profile / apply_fix_session_set_profile), then poll it.

    Uses: that a rule fires its code (FIXSERVER_NOT_TAKER_FOR_SYMBOL, ME_SYMBOL_NO_MAKERS,
    BRIDGE_NOT_TAKER_FOR_SYMBOL, ...); that a clean configuration has none; that a profile
    run did not drop a taker (*_NOT_TAKER_FOR_*).

    SIZE: a matching engine can carry ~100 issues, ~700 chars each in shape "full".

    Args:
        component_ids: bridge / matching-engine / FIX-server ids; omit for every
            component of the client. An empty list [] returns nothing.
        error_code: part of an issue code, case-insensitive ("taker_for").
        severities: "Info", "Warning", "Error", "Critical"; omit for all.
        symbol_search: part of the symbol an issue names (its context, else "symbol
            '<name>'" in its message), case-insensitive; an issue naming none is left out.
        shape: "compact" - per issue componentId, severity, code, message
            [, relatedComponentId]; "summary" - the counts only; "full" - the Cloud's
            rows (configPath, suggestedAction, context, validatedAt) and refs.
        skip, take: page over the issues, take 1..1000.

    Returns {components[{componentId, name, validatedAt, issues, byCode{code: n}}],
    items[], metaData{total, shown, hasMore}}; "summary" has no items, "full" adds refs.
    The symbol filter and the page are applied here, after the Cloud's answer.
      - An empty list: no issues, a component never validated, or an id not this
        client's - the answer does not tell which. `validatedAt` says how fresh a run is.
      - A FIX server is named "Component <id>".
    """
    if severities:
        invalid = [s for s in severities if s not in _VALIDATION_SEVERITIES]
        if invalid:
            return json.dumps({
                "error": f"Invalid severities {invalid}. "
                         f"Allowed: {list(_VALIDATION_SEVERITIES)}",
            }, indent=2)
    if shape not in _VALIDATION_SHAPES:
        return json.dumps({"error": f"shape must be one of {list(_VALIDATION_SHAPES)}. "
                                    "Nothing was sent."})
    if skip < 0 or not 1 <= take <= 1000:
        return json.dumps({"error": "skip must be >= 0 and take 1..1000. Nothing was sent."})

    body: dict[str, Any] = {}
    if component_ids is not None:
        body["componentIds"] = component_ids
    if error_code:
        body["errorCode"] = error_code
    if severities:
        body["severities"] = severities

    result = await _post("/api/v1/config/component-validation/results/latest", body)
    if not isinstance(result, dict):
        return json.dumps(result, indent=2)
    issues = [i for i in result.get("items") or [] if isinstance(i, dict)]
    if symbol_search:
        wanted = symbol_search.lower()
        issues = [i for i in issues if wanted in (_validation_symbol(i) or "").lower()]
    page = issues[skip:skip + take]
    out: dict[str, Any] = {
        "components": _validation_components(issues, result.get("refs")),
        "metaData": {"total": len(issues), "shown": 0 if shape == "summary" else len(page),
                     "hasMore": shape != "summary" and skip + len(page) < len(issues)},
    }
    if shape == "summary":
        return json.dumps(out, separators=(",", ":"))
    if shape == "full":
        out["items"] = page
        out["refs"] = result.get("refs")
        return json.dumps(out, indent=2)
    out["items"] = [{k: i.get(k) for k in _VALIDATION_COMPACT
                     if k != "relatedComponentId" or i.get(k) is not None} for i in page]
    return json.dumps(out, separators=(",", ":"))


# ===========================================================================
# Operation Status
# ===========================================================================

@mcp.tool(title="Operations: status of a background operation", annotations=_READ_ONLY)
async def get_operation_status(
    operation_id: str,
) -> str:
    """Read the status of a background operation, e.g. a profile apply.

    Endpoint: POST operation/status.

    Args:
        operation_id: the GUID an apply returned (apply_bridge_profile,
            apply_fix_session_set_profile) or a past-runs row carries (`operationId`).

    Returns {status, problem, progress, progressMessage, progressUrl}.
      - status: Pending, InProgress, Completed, Failed, Scheduled, Canceled, Disabled.
      - Completed = the run finished, NOT that every parameter was applied: a profile
        run in which some symbols failed is still Completed. Check the configuration
        the run was meant to change (get_bridge_configuration, ...).
      - problem: {status, detail} when the operation failed, else null.
      - progress: 0-100.

    Errors:
      - An id that does not exist: 500 "Operation <id> not found" (not a 404).
      - An operation started by ANOTHER USER: 403, also inside your own client.
      - Not a GUID: 400.
    """
    body = {"operationId": operation_id}
    result = await _post("/api/v1/config/operation/status", body)
    return json.dumps(result, indent=2)


@mcp.tool(title="Operations: details of a background operation", annotations=_READ_ONLY)
async def get_operation_details(
    operation_id: str,
) -> str:
    """Read the details of a background operation.

    Endpoint: POST operation/details.

    get_operation_status plus who and what: use it to see which command an operation id
    belongs to, or the exception text of a failed one.

    Args:
        operation_id: the GUID an apply returned or a past-runs row carries.

    Returns {operationId, commandType, status, problem, progress, progressMessage,
    progressUrl, created, lastModified, createdBy, lastModifiedBy, lastException}.
      - commandType: the Cloud command that ran, e.g. "...ApplyBridgeProfileCommand...".
      - createdBy / lastModifiedBy: user ids (numbers).
      - lastException: the text of the last exception, null on a clean run.
      - status, problem and the errors: as in get_operation_status — Completed does not
        mean every parameter was applied; an unknown id answers 500, another user's
        operation 403.
    """
    body = {"operationId": operation_id}
    result = await _post("/api/v1/config/operation/details", body)
    return json.dumps(result, indent=2)


# ===========================================================================
# Symbol Tools
# ===========================================================================

@mcp.tool(title="Symbols: search the core symbols", annotations=_READ_ONLY)
async def search_symbols(
    search_term: str = "",
    skip: int = 0,
    take: int = 50,
    name_only: bool = False,
) -> str:
    """Search the client's core symbols.

    Endpoint: POST symbol/search.

    Args:
        search_term: text to find, case-insensitive; "" lists every symbol. It is
            matched against the name, the description AND the margin / profit currency:
            "EUR" also returns CAC40 (profit currency EUR).
        name_only: True matches the name only.
        skip, take: paging (take 1-1000).

    Returns {items[{symbolId, name, type, description, decimalPlaces, marginCurrency,
    profitCurrency, contractSize, initialMargin, tickSize, tickValue}], metaData{total,
    hasMore[, totalCapped]}}.
      - The Cloud counts at most take x 10 rows of a search. Below that `total` is the
        real count. At it the tool sets totalCapped: there are at least `total`
        symbols, and this take reaches only the first take x 10 + 1 of them.
      - So to read EVERY symbol page with take=1000 (reaches 10 001) until hasMore is
        false. hasMore is computed by the tool; the Cloud's own flag only says the cap
        was passed.
      - A skip beyond the reach of the take is refused before sending (the Cloud
        answers it with a bare 500).
    """
    take = max(1, min(take, 1000))
    skip = max(skip, 0)
    refused = _beyond_cap(skip, take)
    if refused:
        return refused
    body: dict[str, Any] = {"skip": skip, "take": take}
    if search_term:
        body["nameFilter" if name_only else "searchTerm"] = search_term
    result = await _post("/api/v1/config/symbol/search", body)
    return json.dumps(_capped_page(result, skip, take), indent=2)


@mcp.tool(title="Symbols: read one core symbol", annotations=_READ_ONLY)
async def get_symbol_details(
    symbol: str,
) -> str:
    """Read one core symbol by its exact name.

    Endpoint: POST symbol/details.

    Args:
        symbol: the core symbol name, CASE-SENSITIVE ("EURUSD.x"; "eurusd.x" is
            404). search_symbols finds the exact spelling.

    Returns {symbolId, name, type, description, decimalPlaces, marginCurrency,
    profitCurrency, contractSize, initialMargin, tickSize, tickValue} — the same fields
    as a search_symbols row. 404 "Symbol with name=<x> not found" otherwise.
    """
    result = await _post("/api/v1/config/symbol/details", {"name": symbol})
    return json.dumps(result, indent=2)


@mcp.tool(title="Symbols: where core symbols are used", annotations=_READ_ONLY)
async def get_symbol_usage(
    symbol: str | list[str],
) -> str:
    """Show where core symbols are used: bridges and liquidity pools.

    Endpoint: POST symbol/usage.

    Args:
        symbol: one core symbol name or a list of them (case-insensitive here).

    Returns {items[{type, componentName, symbolName}]}, a row per symbol and place:
      - type "MTBridge": an MT4 bridge or MT5 gateway that has the symbol in its
        running configuration.
      - type "MatchingEngine": a liquidity pool that holds the symbol; componentName is
        "<pool id> (<matching engine name>)".
    LPs and FIX servers are not listed. A symbol nothing uses and a symbol that does not
    exist both return an empty list, not an error.

    Read this before remove_liquidity_pool_symbol_configuration: a bridge row means the
    removal can strip that bridge's settings for the symbol.
    """
    symbols = [symbol] if isinstance(symbol, str) else list(symbol)
    result = await _post("/api/v1/config/symbol/usage", {"symbols": symbols})
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# Core symbols are written through the Excel import only: POST symbol and DELETE symbol
# answer 501. What POST symbol/import does:
#   - a row acts on one symbol, found by its name without regard to letter case. A
#     symbol the file does not name is left alone;
#   - "Mark as deleted" TRUE deletes the symbol - refused for one a liquidity pool or a
#     bridge uses. FALSE creates it, or overwrites every field of an existing one but
#     the name;
#   - Initial margin is kept only for a Commodity CFD, Tick size and Tick value only for
#     a Commodity or a Stock index CFD: 0 is stored for any other type. An empty number
#     cell is stored as 0; a 0 written out in a cell the type keeps is refused;
#   - the answer is 200 whatever happened. The refusal of a whole file (a matching
#     engine of the client that is not running, an unreadable file, a first sheet that
#     is not 11 columns wide) and a save that failed are one item without `resource`;
#     after a failed save the row items still read Success;
#   - the rows are counted from the used range of the first sheet, so a sheet that does
#     not start in row 1 loses its last rows without an error.
# Hence the four tools that write build the sheet themselves - the header in row 1 and
# only the rows that change something - after reading the catalogue, and report what a
# second read of the catalogue shows, not what the answer says.
# ---------------------------------------------------------------------------

_SYMBOL_EXPORT = "/api/v1/config/symbol/export"
_SYMBOL_IMPORT = "/api/v1/config/symbol/import"
_SYMBOL_IMPORT_TIMEOUT = 180.0   # the import asks every matching engine before it reads a row
_SYMBOL_MAX_ROWS = 1000
_SYMBOL_NAME_MAX = 15            # the import's limit; the catalogue itself holds longer names
_SYMBOL_DESCRIPTION_MAX = 512
_SYMBOL_COLUMNS = ("Type", "Name", "Margin currency", "Profit currency", "Decimal places",
                   "Contract size", "Initial margin", "Tick size", "Tick value",
                   "Description", "Mark as deleted")
# API name of a symbol type -> its label in the sheet. The import takes the label only.
_SYMBOL_TYPES = {
    "Forex": "Forex", "Metals": "Precious metals", "Crypto": "Cryptocurrency",
    "SingleStockCfd": "Single stock CFD", "StockIndexCfd": "Stock index CFD",
    "CommodityCfd": "Commodity CFD", "BondCfd": "Bond CFD", "EtfCfd": "ETF CFD",
}
_SYMBOL_NUMBERS = ("contractSize", "initialMargin", "tickSize", "tickValue")
_SYMBOL_FIELDS = ("type", "marginCurrency", "profitCurrency", "decimalPlaces",
                  *_SYMBOL_NUMBERS, "description")


def _symbol_type(value: Any) -> str:
    """The API name of a symbol type given as that name or as the sheet's label, any case."""
    text = "" if value is None else str(value).strip().lower()
    for api, label in _SYMBOL_TYPES.items():
        if text in (api.lower(), label.lower()):
            return api
    raise ValueError(f"type {value!r} is not one of {list(_SYMBOL_TYPES)}")


def _symbol_unkept(symbol_type: str) -> tuple[str, ...]:
    """The number fields the import stores as 0 for this type, whatever the row says."""
    if symbol_type == "CommodityCfd":
        return ()
    if symbol_type == "StockIndexCfd":
        return ("initialMargin",)
    return ("initialMargin", "tickSize", "tickValue")


def _symbol_number(value: Any, field: str) -> float:
    """A cell or an argument as a number of 0 or more. None and "" are 0: that is how the
    import reads an empty cell."""
    if value is None or value == "":
        return 0.0
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value.replace(",", ".") if isinstance(value, str) else value)
    except (TypeError, ValueError):
        raise ValueError(f"{field} {value!r} is not a number") from None
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} {value!r} must be 0 or more")
    return number


def _symbol_row(raw: dict[str, Any], new: bool) -> dict[str, Any]:
    """One symbol as the import takes it, checked by the import's own rules. ValueError
    says what is wrong.

    new=True is a symbol to create. It also refuses a name the import does not take, and
    what the import would accept and store as 0: no contract size, or a value in a
    field the type does not keep.
    """
    name = "" if raw.get("name") is None else str(raw["name"])
    if not name.strip() or name != name.strip() or "\n" in name or "\r" in name:
        raise ValueError(f"name {name!r} is empty or has spaces around it")
    if new:
        _symbol_refuse_long_name(name)
    row: dict[str, Any] = {"name": name, "type": _symbol_type(raw.get("type"))}
    for key in ("marginCurrency", "profitCurrency"):
        text = "" if raw.get(key) is None else str(raw[key]).strip()
        if len(text) != 3:
            raise ValueError(f"{key} {raw.get(key)!r} must be 3 characters")
        row[key] = text
    places = raw.get("decimalPlaces")
    if isinstance(places, str) and places.strip().isdigit():
        places = int(places)
    elif isinstance(places, float) and places.is_integer():
        places = int(places)
    if isinstance(places, bool) or not isinstance(places, int) or not 0 <= places <= 12:
        raise ValueError(f"decimalPlaces {raw.get('decimalPlaces')!r} must be a whole "
                         "number from 0 to 12")
    row["decimalPlaces"] = places
    for key in _SYMBOL_NUMBERS:
        row[key] = _symbol_number(raw.get(key), key)
    description = raw.get("description")
    row["description"] = None if description in (None, "") else str(description)
    if len(row["description"] or "") > _SYMBOL_DESCRIPTION_MAX:
        raise ValueError(f"description is longer than {_SYMBOL_DESCRIPTION_MAX} characters")
    if new:
        if row["contractSize"] <= 0:
            raise ValueError("contractSize must be greater than 0")
        _symbol_refuse_unkept(row, _SYMBOL_NUMBERS)
    return row


def _symbol_refuse_long_name(name: str) -> None:
    """ValueError for a name the import does not take in a row that creates or changes a
    symbol. The catalogue holds longer names, and a row that deletes one is accepted."""
    if len(name) > _SYMBOL_NAME_MAX:
        raise ValueError(f"name {name!r} is longer than {_SYMBOL_NAME_MAX} characters: the "
                         "import refuses a row that creates or changes such a symbol")


def _symbol_refuse_unkept(row: dict[str, Any], given: Any) -> None:
    """ValueError when one of the `given` fields holds a value the type does not keep."""
    lost = [key for key in _symbol_unkept(row["type"]) if key in given and row[key]]
    if lost:
        raise ValueError(f"{' and '.join(lost)} cannot be set for type {row['type']}: the "
                         "Cloud stores 0 there without an error (initialMargin is kept for "
                         "CommodityCfd, tickSize and tickValue for CommodityCfd and "
                         "StockIndexCfd)")


def _symbol_stored(row: dict[str, Any]) -> dict[str, Any]:
    """The row as the import stores it: 0 in the number fields the type does not keep."""
    return {**row, **{key: 0.0 for key in _symbol_unkept(row["type"])}}


def _symbol_diff(stored: dict[str, Any], wanted: dict[str, Any]) -> dict[str, list[Any]]:
    """{field: [stored, wanted]} for the fields in which two symbol rows differ."""
    out: dict[str, list[Any]] = {}
    for key in _SYMBOL_FIELDS:
        have, want = stored.get(key), wanted.get(key)
        if key == "decimalPlaces" or key in _SYMBOL_NUMBERS:
            same = math.isclose(float(have or 0), float(want or 0), rel_tol=1e-9, abs_tol=1e-12)
        elif key == "description":
            same = (have or None) == (want or None)
        else:
            same = have == want
        if not same:
            out[key] = [have, want]
    return out


def _symbol_flag(cell: Any) -> bool:
    """A "Mark as deleted" cell as a bool. ValueError for what the import refuses."""
    if isinstance(cell, bool):
        return cell
    text = "" if cell is None else str(cell).strip().lower()
    if text in ("true", "false"):
        return text == "true"
    raise ValueError("Mark as deleted is not filled" if not text
                     else f"Mark as deleted {cell!r} is not TRUE or FALSE")


def _names_twice(names: list[str]) -> list[str]:
    """The names that occur more than once, letter case aside."""
    seen: set[str] = set()
    twice: list[str] = []
    for name in names:
        if name.lower() in seen and name not in twice:
            twice.append(name)
        seen.add(name.lower())
    return twice


def _too_many_symbols(count: int) -> str:
    """The refusal for a call with more rows than one import takes, or ""."""
    if count <= _SYMBOL_MAX_ROWS:
        return ""
    return json.dumps({
        "error": f"{count} symbols in one call; the limit is {_SYMBOL_MAX_ROWS}. "
                 "Nothing was sent.",
        "fix": "send them in batches, one after another - the Cloud applies one "
               "configuration change at a time",
    }, indent=2)


async def _read_core_symbols() -> dict[str, dict[str, Any]]:
    """Every core symbol of the client by lower-cased name: the read before and after a
    symbol import.

    Pages of 1 000. Raises when the catalogue is larger than the search can page - a
    partial read would pass an existing name as a new one - and what the search raises.
    """
    rows: dict[str, dict[str, Any]] = {}
    skip = 0
    while True:
        page = await _post("/api/v1/config/symbol/search", {"skip": skip, "take": 1000})
        items = [r for r in (page.get("items") or []) if isinstance(r, dict)]
        for row in items:
            rows[str(row.get("name")).lower()] = row
        skip += len(items)
        if len(items) < 1000:
            return rows
        if skip > 9999:   # the API does not accept a larger skip
            raise RuntimeError("the client has more core symbols than the API can page "
                               "(10 000) - the catalogue cannot be read in full; nothing "
                               "was sent")


async def _symbols_in_use(names: list[str]) -> dict[str, list[str]]:
    """{symbol: ["<component> (<type>)", ...]} for the names a bridge or a liquidity pool
    uses (symbol/usage). A name nothing uses is not in the answer."""
    if not names:
        return {}
    usage = await _post("/api/v1/config/symbol/usage", {"symbols": names})
    by_lower = {name.lower(): name for name in names}
    used: dict[str, list[str]] = {}
    for row in (usage.get("items") or []) if isinstance(usage, dict) else []:
        name = by_lower.get(str(row.get("symbolName")).lower()) if isinstance(row, dict) else None
        if name:
            used.setdefault(name, []).append(f"{row.get('componentName')} ({row.get('type')})")
    return used


async def _symbol_usage_refusal(
        plan: list[dict[str, Any]], allow_in_use: bool,
) -> tuple[dict[str, Any] | None, dict[str, list[str]]]:
    """(the refusal for planned rows that touch a symbol in use, or None; usedBy).

    Asked about: every delete, and every update of something other than the
    description. A delete of a symbol in use is always refused - the Cloud refuses the
    row; an update is refused unless allow_in_use.
    """
    deletes = [e["name"] for e in plan if e["action"] == "delete"]
    updates = [e["name"] for e in plan
               if e["action"] == "update" and set(e["changed"]) - {"description"}]
    used = await _symbols_in_use(deletes + updates)
    if any(name in used for name in deletes):
        return {
            "error": "a liquidity pool or a bridge uses these symbols, and the Cloud does "
                     "not delete a symbol in use. Nothing was sent.",
            "usedBy": {name: used[name] for name in deletes if name in used},
            "fix": "take the symbol off the bridge first, then out of the pool "
                   "(remove_liquidity_pool_symbol_configuration - read its warning), "
                   "then delete it",
        }, used
    if not allow_in_use and any(name in used for name in updates):
        return {
            "error": "a liquidity pool or a bridge uses these symbols. The import changes "
                     "the catalogue only: the running matching engine and LPs keep the "
                     "copy they took when the symbol was added to the pool, so the two "
                     "would disagree. Nothing was sent.",
            "usedBy": {name: used[name] for name in updates if name in used},
            "fix": "repeat with allow_in_use=True to change the catalogue all the same; "
                   "a change of the description alone needs no flag",
        }, used
    return None, used


async def _backup_symbols(save_to: str, count: int) -> dict[str, Any]:
    """Export the whole catalogue to save_to before a write: {savedTo, savedBytes,
    symbolCount}, or {error} when the file does not hold `count` symbols - the export
    answers a header-only sheet when its own read of the catalogue fails."""
    saved = await _save_signed_url(await _post(_SYMBOL_EXPORT, {}), save_to)
    path = saved.get("savedTo") if isinstance(saved, dict) else None
    rows = _xlsx_data_rows(path) if path else None
    if rows != count:
        why = saved.get("saveError") if isinstance(saved, dict) else None
        return {"error": "the backup was not taken ("
                         + (why or f"the export holds {rows} symbols, the catalogue {count}")
                         + "). Nothing was sent."}
    return {"savedTo": path, "savedBytes": saved.get("savedBytes"), "symbolCount": rows}


def _write_symbol_sheet(plan: list[dict[str, Any]], path: str) -> None:
    """Write the planned rows as the sheet symbol/import reads.

    The header is in row 1 and the workbook holds nothing else: the import counts the
    rows from the used range of the first sheet and wants it 11 columns wide. A number
    of 0 is left empty: the import stores an empty cell as 0 and refuses a 0.
    """
    import openpyxl

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Symbols"
    sheet.append(list(_SYMBOL_COLUMNS))
    for entry in plan:
        row = entry["row"]
        numbers = [row.get(key) or None for key in _SYMBOL_NUMBERS]
        sheet.append([
            _SYMBOL_TYPES.get(row.get("type"), row.get("type")),
            row.get("name"), row.get("marginCurrency"), row.get("profitCurrency"),
            row.get("decimalPlaces"),
            *[int(n) if isinstance(n, float) and n.is_integer() else n for n in numbers],
            row.get("description") or None,
            entry["action"] == "delete",
        ])
    _save_book(workbook, path)


def _read_symbol_sheet(file_path: str) -> tuple[list[dict[str, Any]], str]:
    """The symbol rows of an .xlsx as ([{row, cells}], ""), or ([], what is wrong with it).

    Reads the first sheet, as the import does. The header must be the export's: the
    import reads the columns by position and does not look at the captions, so a sheet
    with a moved column would be imported as it stands.
    """
    return _read_sheet(file_path, _SYMBOL_COLUMNS, "symbol sheet")


def _read_sheet(file_path: str, columns: tuple[str, ...],
                what: str) -> tuple[list[dict[str, Any]], str]:
    """The rows of an .xlsx's first sheet as ([{row, cells}], ""), or ([], what is wrong).

    The Cloud's Excel imports read the first sheet and its columns by position, without
    looking at the captions, and refuse a sheet wider than they expect. So row 1 must
    hold `columns` in this order, and nothing may stand beyond the last one. Empty rows
    are left out. `what` names the sheet in the refusal.
    """
    import pathlib
    import warnings

    import openpyxl

    if not pathlib.Path(file_path).is_file():
        return [], f"no such file: {file_path}"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # an export carries data-validation extensions
            workbook = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
            try:
                rows = [list(r) for r in workbook.worksheets[0].iter_rows(values_only=True)]
            finally:
                workbook.close()
    except Exception as exc:  # noqa: BLE001 - whatever is wrong, the file is not a sheet
        return [], f"the file cannot be read as an .xlsx ({type(exc).__name__})"
    width = len(columns)
    header = [_cell_text(c).lower() for c in (rows[0] if rows else [])]
    while header and not header[-1]:
        header.pop()
    if header != [c.lower() for c in columns]:
        return [], (f"the first sheet is not a {what}: row 1 must hold the columns "
                    + ", ".join(columns) + " in this order (the import reads them "
                    "by position)")
    out: list[dict[str, Any]] = []
    for number, cells in enumerate(rows[1:], start=2):
        cells = cells + [None] * (width - len(cells))
        if any(c not in (None, "") for c in cells[width:]):
            return [], (f"row {number} has a value beyond column {chr(ord('A') + width - 1)}: "
                        f"the import refuses a sheet that is not {width} columns wide")
        if any(c not in (None, "") for c in cells[:width]):
            out.append({"row": number, "cells": cells[:width]})
    return out, ""


def _cell_text(cell: Any) -> str:
    """A cell as the import reads a text cell: trimmed, line breaks removed."""
    return "" if cell is None else str(cell).replace("\n", "").replace("\r", "").strip()


def _symbol_import_answer(answer: dict[str, Any],
                          sent: int) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """(the summary of a symbol import's answer, its row items by sheet row).

    An item without `resource` is not a row. It is the refusal of the whole file, or a
    save that failed after every row had been marked Success - `error` in the summary.
    """
    summary: dict[str, Any] = {"httpStatus": answer.get("httpStatus"), "rowsSent": sent,
                               "rowsAnswered": 0}
    rows: dict[int, dict[str, Any]] = {}
    errors = [str(answer["error"])] if answer.get("error") else []
    body = answer.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    if answer.get("httpStatus") is not None and not isinstance(items, list):
        detail = body.get("detail") or body.get("title") if isinstance(body, dict) else body
        errors.append(f"HTTP {answer.get('httpStatus')}: {detail or 'no rows in the answer'}")
    for item in items or []:
        if not isinstance(item, dict):
            continue
        resource = item.get("resource")
        number = resource.get("importedRowId") if isinstance(resource, dict) else None
        if isinstance(number, int) and not isinstance(number, bool):
            rows[number] = item
        elif str(item.get("status", "")).lower() != "success":
            errors.append(str(item.get("message") or "the Cloud gave no message"))
    summary["rowsAnswered"] = len(rows)
    if errors:
        summary["error"] = " | ".join(errors)
    if answer.get("hint"):
        summary["hint"] = answer["hint"]
    return summary, rows


async def _run_symbol_import(plan: list[dict[str, Any]],
                             before: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Upload the planned rows and report what the catalogue holds afterwards.

    plan: [{action: create | update | delete, name, row[, expected, changed]}]. The
    lists of the result come from a second read of the catalogue, not from the answer:
    the import answers 200 for a file it refused, marks rows Success before a save that
    can fail, and can pass rows over without an item. The answer supplies the messages.
    """
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "symbols.xlsx"
        _write_symbol_sheet(plan, str(path))
        try:
            answer = await _post_file(_SYMBOL_IMPORT, str(path), {},
                                      timeout=_SYMBOL_IMPORT_TIMEOUT)
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the import "
                               "may still have been applied; the lists say what the "
                               "catalogue holds now"}
    summary, items = _symbol_import_answer(answer, len(plan))
    after = await _read_core_symbols()

    out: dict[str, Any] = {"ok": True, "created": [], "updated": [], "deleted": [],
                           "failed": []}
    for index, entry in enumerate(plan):
        name, action = entry["name"], entry["action"]
        item = items.get(index + 2) or {}   # row 1 of the sheet is the header
        said = item.get("message") if str(item.get("status", "")).lower() != "success" else None
        said = said or summary.get("error")
        now = after.get(name.lower())
        failure: dict[str, Any] | None = None
        if action == "delete":
            if now is None:
                out["deleted"].append(name)
            else:
                failure = {"message": said or "still in the catalogue after the import"}
        elif now is None:
            failure = {"message": said or "not in the catalogue after the import"}
        else:
            left = _symbol_diff(now, entry["expected"])
            if left:   # {field: [stored, sent]}
                failure = {"message": said or "the catalogue holds other values than were sent",
                           "differs": left}
            elif action == "create":
                out["created"].append(name)
            else:
                out["updated"].append({"name": name, "changed": entry["changed"]})
        if failure:
            out["failed"].append({"name": name, "action": action, **failure})
    out["ok"] = not out["failed"]

    planned = {entry["name"].lower() for entry in plan}
    others = {
        "appeared": sorted(after[k]["name"] for k in set(after) - set(before) - planned),
        "disappeared": sorted(before[k]["name"] for k in set(before) - set(after) - planned),
        "changed": sorted(after[k]["name"] for k in set(after) & set(before) - planned
                          if _symbol_diff(before[k], after[k])),
    }
    out["catalogue"] = {"before": len(before), "after": len(after)}
    if any(others.values()):
        # Not rows of this call: another user of the client, or a defect to report.
        out["catalogue"]["otherChanges"] = {k: v for k, v in others.items() if v}
    out["import"] = summary
    return out


def _symbol_result(result: dict[str, Any], *lists: str, **extra: Any) -> str:
    """The result of _run_symbol_import with only the lists a tool deals in, plus extras."""
    drop = {"created", "updated", "deleted"} - set(lists)
    out = {k: v for k, v in result.items() if k not in drop}
    out.update(extra)
    return json.dumps(out, indent=2)


@mcp.tool(title="Symbols: export the core symbols to an Excel file", annotations=_FILE_WRITE)
async def export_symbols(
    save_to: str = "",
    search_term: str = "",
    name_only: bool = False,
    types: list[str] | None = None,
    overwrite: bool = False,
) -> str:
    """Export the client's core symbols as an Excel file.

    Endpoint: POST symbol/export.

    The Cloud answers a link, not the rows: {originalFileName, contentType: "XLSX",
    signedUrl}, valid for one hour. Pass save_to to get the file. For rows as JSON use
    search_symbols; use this for a backup before a change, or for the sheet a person
    edits and import_symbols takes back.

    The file: first sheet "Symbols", a row per symbol, columns Type, Name, Margin
    currency, Profit currency, Decimal places, Contract size, Initial margin, Tick size,
    Tick value, Description, Mark as deleted (always FALSE in an export). Type is a
    label, not the API name: "Precious metals" for Metals, "Cryptocurrency" for Crypto,
    "Stock index CFD", "Commodity CFD", "Single stock CFD", "Bond CFD", "ETF CFD".

    Gotchas:
      - No paging and no row limit: one call returns every symbol that matches.
      - "No symbol matched" and "the Cloud could not read the catalogue" look the same:
        a sheet with the header only. With save_to the tool counts the rows —
        symbolCount 0 comes with a `warning`; check with search_symbols.

    Args:
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.
        search_term: text to find in the name, the description or either currency,
            case-insensitive; "" = every symbol.
        name_only: True matches the name only.
        types: API type names to keep: Forex, Metals, Crypto, SingleStockCfd,
            StockIndexCfd, CommodityCfd, BondCfd, EtfCfd.

    Returns the export metadata, plus savedTo / savedBytes / symbolCount (or saveError)
    with save_to. Needs SymbolView.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    body: dict[str, Any] = {}
    if search_term:
        body["nameFilter" if name_only else "searchTerm"] = search_term
    if types:
        try:
            body["types"] = [_symbol_type(t) for t in
                             ([types] if isinstance(types, str) else types)]
        except ValueError as exc:
            return json.dumps({"error": f"{exc}. Nothing was sent."}, indent=2)
    result = await _save_signed_url(await _post(_SYMBOL_EXPORT, body), save_to)
    if isinstance(result, dict) and result.get("savedTo"):
        count = _xlsx_data_rows(result["savedTo"])
        if count is not None:
            result["symbolCount"] = count
        if count == 0:
            result["warning"] = (
                "the sheet holds no symbols: either nothing matched, or the Cloud failed "
                "to read the catalogue - it answers a header-only sheet for both. Check "
                "with search_symbols")
    return json.dumps(result, indent=2)


@mcp.tool(title="Symbols: create core symbols", annotations=_CLOUD_WRITE)
async def create_symbols(
    symbols: list[dict[str, Any]],
) -> str:
    """Create core symbols; for MT5 quotes see get_recipe("mt5_symbol_quotes").

    Endpoint: POST symbol/import, an Excel upload the tool builds.

    Writes to the client's symbol catalogue at once. A new symbol is used by nothing
    until it is in a liquidity pool and on a bridge: get_recipe("mt5_symbol_quotes")
    gives those steps in order.

    Args:
        symbols: one dict per symbol, with the keys of a search_symbols row:
            name: up to 15 characters. It can never be changed afterwards.
            type: Forex | Metals | Crypto | SingleStockCfd | StockIndexCfd |
                CommodityCfd | BondCfd | EtfCfd.
            marginCurrency, profitCurrency: 3 characters each.
            decimalPlaces: 0-12. Fixed once a liquidity pool uses the symbol.
            contractSize: greater than 0.
            initialMargin: optional, kept only for CommodityCfd.
            tickSize, tickValue: optional, kept only for CommodityCfd and
                StockIndexCfd.
            description: optional, up to 512 characters.
          An unknown key, or a value the type does not keep, is an error.

    The tool reads the catalogue first and sends NOTHING when a name already exists, in
    any letter case: the Cloud would overwrite that symbol with the new row. Change an
    existing symbol with update_symbols.

    Returns {ok, created[], failed[{name, action, message}], catalogue{before, after},
    import{httpStatus, rowsSent, rowsAnswered[, error]}}:
      - created is read back from the catalogue with every field compared. It is not
        taken from the answer, which is 200 whatever happened.
      - import.error = the Cloud refused the whole file, e.g. while one of the
        client's matching engines is not running.
      - httpStatus null = no answer; the lists still say what the catalogue holds.
    Or {error, ...}: nothing was sent. Up to 1000 symbols a call. Needs SymbolEdit.
    """
    if not symbols:
        return json.dumps({"error": "symbols is empty - nothing to create."}, indent=2)
    refused = _too_many_symbols(len(symbols))
    if refused:
        return refused
    allowed = {"name", *_SYMBOL_FIELDS}
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(symbols):
        try:
            if not isinstance(raw, dict):
                raise ValueError("it is not a dict")
            unknown = sorted(set(raw) - allowed)
            if unknown:
                raise ValueError(f"unknown key(s) {unknown} - the keys are {sorted(allowed)}")
            rows.append(_symbol_row(raw, new=True))
        except ValueError as exc:
            return json.dumps({"error": f"symbols[{index}]: {exc}. Nothing was sent."}, indent=2)
    twice = _names_twice([row["name"] for row in rows])
    if twice:
        return json.dumps({"error": f"{twice} listed more than once (letter case aside). "
                                    "Nothing was sent."}, indent=2)

    before = await _read_core_symbols()
    exist = [before[row["name"].lower()]["name"] for row in rows if row["name"].lower() in before]
    if exist:
        return json.dumps({
            "error": "these symbols already exist (names are compared without regard to "
                     "letter case), and an import row for an existing name overwrites "
                     "that symbol. Nothing was sent.",
            "alreadyExist": exist,
            "fix": "change an existing symbol with update_symbols; create the others "
                   "without these names",
        }, indent=2)
    plan = [{"action": "create", "name": row["name"], "row": row,
             "expected": _symbol_stored(row)} for row in rows]
    return _symbol_result(await _run_symbol_import(plan, before), "created")


@mcp.tool(title="Symbols: change existing core symbols", annotations=_CLOUD_WRITE)
async def update_symbols(
    changes: list[dict[str, Any]],
    allow_in_use: bool = False,
    backup_to: str = "",
    overwrite: bool = False,
) -> str:
    """Change fields of existing core symbols; writes to the catalogue at once.

    Endpoint: POST symbol/import, an Excel upload the tool builds.

    The import overwrites EVERY field of a symbol from its row, so the tool reads the
    symbol and sends it back with only the named fields changed.

    Args:
        changes: one dict per symbol: "name" plus the fields to change — type,
            marginCurrency, profitCurrency, decimalPlaces, contractSize, initialMargin,
            tickSize, tickValue, description (rules as in create_symbols). The name is
            matched without regard to letter case and cannot be changed. "symbolId" may
            be given as a check that the name is the symbol you read.
        allow_in_use: True changes a symbol that a liquidity pool or a bridge uses.
        backup_to: path to save an export of the whole catalogue to before the change.

    Gotchas:
      - A SYMBOL IN USE: the import changes the catalogue only. The running matching
        engine and LPs keep the copy they took when the symbol was added to the pool,
        so the two then disagree. The tool refuses such a change (get_symbol_usage
        rows) unless allow_in_use=True; the description alone is always allowed.
      - decimalPlaces of a symbol a pool uses cannot be changed: the Cloud fails the
        row.
      - initialMargin is kept only for CommodityCfd, tickSize / tickValue only for
        CommodityCfd and StockIndexCfd; the Cloud stores 0 otherwise. When a change
        would reset a field you did not name, the tool refuses and names it.
      - A name that does not exist is refused: the import would create it.

    Returns {ok, updated[{name, changed{field: [from, to]}}], unchanged[], failed[],
    catalogue, import[, backup]} — updated is read back from the catalogue — or
    {error, notFound | usedBy | ...}: nothing was sent. Needs SymbolEdit.
    """
    backup_to = _local_path(backup_to)
    _check_target(backup_to, overwrite)
    if not changes:
        return json.dumps({"error": "changes is empty - nothing to change."}, indent=2)
    refused = _too_many_symbols(len(changes))
    if refused:
        return refused
    allowed = {"name", "symbolId", *_SYMBOL_FIELDS}
    for index, change in enumerate(changes):
        problem = ""
        if not isinstance(change, dict) or not isinstance(change.get("name"), str) \
                or not change["name"].strip():
            problem = "name is missing"
        elif sorted(set(change) - allowed):
            problem = (f"unknown key(s) {sorted(set(change) - allowed)} - the keys are "
                       f"{sorted(allowed)}")
        elif not set(change) & set(_SYMBOL_FIELDS):
            problem = "no field to change"
        if problem:
            return json.dumps({"error": f"changes[{index}]: {problem}. Nothing was sent."},
                              indent=2)
    twice = _names_twice([change["name"] for change in changes])
    if twice:
        return json.dumps({"error": f"{twice} listed more than once (letter case aside). "
                                    "Nothing was sent."}, indent=2)

    before = await _read_core_symbols()
    missing = [c["name"] for c in changes if c["name"].lower() not in before]
    if missing:
        return json.dumps({
            "error": "these symbols do not exist, and an import row for a new name "
                     "creates a symbol. Nothing was sent.",
            "notFound": missing,
            "fix": "search_symbols finds the exact names; create_symbols makes a new symbol",
        }, indent=2)
    plan: list[dict[str, Any]] = []
    unchanged: list[str] = []
    for index, change in enumerate(changes):
        current = before[change["name"].lower()]
        name = current["name"]
        asked = {k: v for k, v in change.items() if k in _SYMBOL_FIELDS}
        try:
            if "symbolId" in change and str(change["symbolId"]) != str(current.get("symbolId")):
                raise ValueError(f"symbolId {change['symbolId']} is not the id of this symbol "
                                 f"({current.get('symbolId')}) - a symbol cannot be renamed, "
                                 "and this name is another symbol")
            row = _symbol_row({**{k: current.get(k) for k in _SYMBOL_FIELDS}, **asked,
                               "name": name}, new=False)
            if "contractSize" in asked and row["contractSize"] <= 0:
                raise ValueError("contractSize must be greater than 0")
            _symbol_refuse_unkept(row, asked)
        except ValueError as exc:
            return json.dumps({"error": f"changes[{index}] ({name}): {exc}. Nothing was "
                                        "sent."}, indent=2)
        expected = _symbol_stored(row)
        changed = _symbol_diff(current, expected)
        unasked = sorted(set(changed) - set(asked))
        if unasked:
            return json.dumps({
                "error": f"{name}: the import would also reset {' and '.join(unasked)} to 0 "
                         f"- the Cloud does not keep them for type {row['type']}, and it "
                         "rewrites every field of a symbol it imports. Nothing was sent.",
                "wouldAlsoChange": {k: changed[k] for k in unasked},
                "fix": "to accept it, name these fields in the change with the value 0",
            }, indent=2)
        if not changed:
            unchanged.append(name)
            continue
        try:
            _symbol_refuse_long_name(name)
        except ValueError as exc:
            return json.dumps({"error": f"changes[{index}]: {exc}. Nothing was sent."},
                              indent=2)
        plan.append({"action": "update", "name": name, "row": expected,
                     "expected": expected, "changed": changed})
    if not plan:
        return json.dumps({"ok": True, "updated": [], "unchanged": unchanged,
                           "note": "every symbol already holds these values - nothing "
                                   "was sent"}, indent=2)
    refusal, _ = await _symbol_usage_refusal(plan, allow_in_use)
    if refusal:
        return json.dumps(refusal, indent=2)
    extra: dict[str, Any] = {"unchanged": unchanged}
    if backup_to:
        extra["backup"] = await _backup_symbols(backup_to, len(before))
        if "error" in extra["backup"]:
            return json.dumps(extra["backup"], indent=2)
    return _symbol_result(await _run_symbol_import(plan, before), "updated", **extra)


@mcp.tool(title="Symbols: delete core symbols (no undo)", annotations=_CLOUD_WRITE)
async def delete_symbols(
    names: list[str],
    backup_to: str = "",
    overwrite: bool = False,
) -> str:
    """Delete core symbols; writes to the catalogue at once, and THERE IS NO UNDO.

    ASK FIRST: show the user the symbols that go, and call only after their explicit yes.
    A symbol created again is a new one, with a new id, in no symbol profile. Endpoint:
    POST symbol/import with "Mark as deleted", an Excel upload the tool builds.

    Args:
        names: exact core symbol names (letter case aside), up to 1000 a call.
        backup_to: path to save an export of the whole catalogue to first — the rows to
            create the symbols again from.

    All or nothing, before anything is sent: the tool reads the catalogue and the
    usage (as get_symbol_usage), and sends NOTHING when
      - a name does not exist (`notFound`) — a typo must not pass as done;
      - a liquidity pool or a bridge uses a symbol (`usedBy`). The Cloud refuses such a
        row itself. Take the symbol off the bridge first, then out of the pool
        (remove_liquidity_pool_symbol_configuration — read its warning).
    Not checked, by the Cloud or by the tool: an LP that still lists the symbol in its
    own catalogue (get_liquidity_provider_symbols), floating-leverage masks, swaps.

    Returns {ok, deleted[], failed[{name, action, message}], catalogue{before, after},
    import{httpStatus, rowsSent, rowsAnswered[, error]}[, backup]}: deleted is read
    back from the catalogue — a symbol is listed only when it is gone. Or {error, ...}:
    nothing was sent. Needs SymbolEdit.
    """
    backup_to = _local_path(backup_to)
    _check_target(backup_to, overwrite)
    wanted: list[str] = []
    seen: set[str] = set()
    for name in ([names] if isinstance(names, str) else names or []):
        if str(name).lower() not in seen:
            seen.add(str(name).lower())
            wanted.append(str(name))
    if not wanted:
        return json.dumps({"error": "names is empty - nothing to delete."}, indent=2)
    refused = _too_many_symbols(len(wanted))
    if refused:
        return refused

    before = await _read_core_symbols()
    missing = [name for name in wanted if name.lower() not in before]
    if missing:
        return json.dumps({
            "error": "these symbols do not exist. Nothing was sent - not for the other "
                     "names either.",
            "notFound": missing,
            "fix": "search_symbols finds the exact names; repeat with the names that exist",
        }, indent=2)
    plan = [{"action": "delete", "name": before[name.lower()]["name"],
             "row": before[name.lower()]} for name in wanted]
    refusal, _ = await _symbol_usage_refusal(plan, allow_in_use=False)
    if refusal:
        return json.dumps(refusal, indent=2)
    extra: dict[str, Any] = {}
    if backup_to:
        extra["backup"] = await _backup_symbols(backup_to, len(before))
        if "error" in extra["backup"]:
            return json.dumps(extra["backup"], indent=2)
    return _symbol_result(await _run_symbol_import(plan, before), "deleted", **extra)


@mcp.tool(title="Symbols: import an edited core-symbol sheet", annotations=_CLOUD_WRITE)
async def import_symbols(
    file_path: str,
    dry_run: bool = False,
    allow_updates: bool = False,
    allow_deletes: bool = False,
    allow_in_use: bool = False,
    backup_to: str = "",
    overwrite: bool = False,
) -> str:
    """Import a core-symbol sheet a person edited; writes to the catalogue at once.

    Endpoint: POST symbol/import.

    ASK FIRST: show the user the plan of dry_run=True, and write only after their
    explicit yes.

    The file is what export_symbols saves: the first sheet, its 11 columns in order, a
    row per symbol. A row creates the symbol when its name is new, overwrites it when
    the name exists (letter case aside), deletes it when "Mark as deleted" is TRUE.
    Symbols the file does not list are left alone.

    The tool does not upload the file as it is. It reads it, compares every row with
    the catalogue, and uploads a sheet of its own with only the rows that change
    something — the Cloud would rewrite an untouched row all the same.

    Args:
        file_path: the .xlsx: a file name or a full path in the user's folder for files.
        dry_run: True returns the plan and sends nothing.
        allow_updates: True lets rows change existing symbols.
        allow_deletes: True lets rows delete symbols. There is no undo.
        allow_in_use: True lets a row change a symbol a liquidity pool or a bridge
            uses (see update_symbols). A row never deletes one: the Cloud refuses it.
        backup_to: path to save an export of the whole catalogue to first.

    Nothing is sent, and {error, ...} is returned, when
      - a row is invalid (`invalidRows[{row, name, problem}]`): the rules of
        create_symbols, a name listed twice, a header that is not the export's;
      - the plan holds updates or deletes the flags do not allow, a delete of a name
        that does not exist (`notFound`), or a symbol in use (`usedBy`).
    plan = {create[], update[{name, changed{field: [from, to]}}], delete[], unchanged}.

    Returns {ok, created[], updated[], deleted[], unchanged, failed[], catalogue,
    import[, backup]} — the three lists are read back from the catalogue, not taken
    from the answer. Needs SymbolEdit.
    """
    file_path = _local_path(file_path)
    backup_to = _local_path(backup_to)
    _check_target(backup_to, overwrite)
    sheet_rows, problem = _read_symbol_sheet(file_path)
    if problem:
        return json.dumps({"error": f"{problem}. Nothing was sent."}, indent=2)
    if not sheet_rows:
        return json.dumps({"error": "the sheet holds no symbol rows - nothing to import."},
                          indent=2)

    before = await _read_core_symbols()
    plan: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    missing: list[str] = []
    seen: dict[str, int] = {}
    unchanged = 0
    keys = ("type", "name", "marginCurrency", "profitCurrency", "decimalPlaces",
            *_SYMBOL_NUMBERS, "description")
    for item in sheet_rows:
        cells = item["cells"]
        name = _cell_text(cells[1])
        try:
            if not name:
                raise ValueError("Name is not filled")
            if name.lower() in seen:
                raise ValueError(f"the name is in row {seen[name.lower()]} as well")
            seen[name.lower()] = item["row"]
            current = before.get(name.lower())
            if _symbol_flag(cells[10]):
                if current is None:
                    missing.append(name)
                else:
                    plan.append({"action": "delete", "name": current["name"], "row": current})
                continue
            raw = dict(zip(keys, cells[:10]))
            raw["name"] = current["name"] if current else name
            expected = _symbol_stored(_symbol_row(raw, new=current is None))
            if current is None:
                plan.append({"action": "create", "name": name, "row": expected,
                             "expected": expected})
                continue
            changed = _symbol_diff(current, expected)
            if not changed:
                unchanged += 1
                continue
            if "contractSize" in changed and expected["contractSize"] <= 0:
                raise ValueError("contractSize must be greater than 0")
            _symbol_refuse_long_name(current["name"])
            plan.append({"action": "update", "name": current["name"], "row": expected,
                         "expected": expected, "changed": changed})
        except ValueError as exc:
            invalid.append({"row": item["row"], "name": name, "problem": str(exc)})

    if invalid:
        return json.dumps({
            "error": f"{len(invalid)} row(s) of the file are invalid. Nothing was sent.",
            "invalidRows": invalid[:50],
            "fix": "correct the rows in the file, or take them out, and repeat",
        }, indent=2)
    summary = {
        "create": [e["name"] for e in plan if e["action"] == "create"],
        "update": [{"name": e["name"], "changed": e["changed"]}
                   for e in plan if e["action"] == "update"],
        "delete": [e["name"] for e in plan if e["action"] == "delete"],
        "unchanged": unchanged,
    }
    refused = _too_many_symbols(len(plan))
    if refused:
        return refused
    refusal, used = await _symbol_usage_refusal(plan, allow_in_use)
    if missing:
        refusal = {"error": "rows marked as deleted name symbols that do not exist. "
                            "Nothing was sent.",
                   "notFound": missing,
                   "fix": "take those rows out of the file and repeat"}
    elif summary["update"] and not allow_updates:
        refusal = {"error": f"the file changes {len(summary['update'])} existing symbol(s) "
                            "- see plan.update. Nothing was sent.",
                   "fix": "repeat with allow_updates=True, or take those rows out of the file"}
    elif summary["delete"] and not allow_deletes:
        refusal = {"error": f"the file deletes {len(summary['delete'])} symbol(s) - see "
                            "plan.delete. There is no undo. Nothing was sent.",
                   "fix": "repeat with allow_deletes=True, or take those rows out of the file"}
    if dry_run:
        out: dict[str, Any] = {"dryRun": True, "plan": summary}
        if used:
            out["usedBy"] = used
        if refusal:
            out["wouldBeRefused"] = refusal["error"].replace(" Nothing was sent.", "")
        out["note"] = "nothing was sent"
        return json.dumps(out, indent=2)
    if refusal:
        if used:
            refusal.setdefault("usedBy", used)
        return json.dumps({**refusal, "plan": summary}, indent=2)
    if not plan:
        return json.dumps({"ok": True, "created": [], "updated": [], "deleted": [],
                           "unchanged": unchanged,
                           "note": "the file changes nothing - nothing was sent"}, indent=2)
    extra: dict[str, Any] = {"unchanged": unchanged}
    if backup_to:
        extra["backup"] = await _backup_symbols(backup_to, len(before))
        if "error" in extra["backup"]:
            return json.dumps(extra["backup"], indent=2)
    return _symbol_result(await _run_symbol_import(plan, before),
                          "created", "updated", "deleted", **extra)


# ===========================================================================
# Report Tools
# ===========================================================================

# A wide window is slow, so the reports get more time than _post's 30 s.
_REPORT_TIMEOUT = 120.0

# Rows a report serves per window. It reads at most min(skip + take x 10, cap) of them, and
# what lies past the cap cannot be paged to.
_CAP_BLOTTER = 1000  # trade-blotter, order-blotter, markouts, fix-message
_CAP_EXECUTION = 10_000  # trade-execution, maker ticks, MiFIR
_CAP_MAKER_POSITIONS = 100
_CAP_MARKOUTS_AGGREGATED = 50_000  # past paging's reach: no report takes a skip above _MAX_SKIP


def _report_filter(date_from: str | None = None, date_to: str | None = None,
                   **fields: Any) -> dict[str, Any]:
    """A report's `filter`: the window as Absolute dates plus every field that is not None.

    An empty list is sent: `makers: []` and `servers: []` mean "none of them", where an
    omitted field means "all of them". Pass `value or None` for a filter where an empty
    list should mean "no filter".
    """
    filt: dict[str, Any] = {}
    if date_from is not None:
        filt["from"] = {"type": "Absolute", "value": date_from}
    if date_to is not None:
        filt["to"] = {"type": "Absolute", "value": date_to}
    filt.update({k: v for k, v in fields.items() if v is not None})
    return filt


def _report_page(result: Any, skip: int, cap: int) -> Any:
    """Make a report page say what is left, in place.

    A report reads at most min(skip + take x 10, cap) rows of its window. The reports that
    carry a `total` set hasMore only when that bound is passed: below it hasMore is
    recomputed, above it total is only a floor (`totalCapped`). Rows past `cap` cannot be
    paged to - the Cloud answers an empty page with hasMore true - and neither can the
    rows a skip above _MAX_SKIP would reach: every report refuses such a skip (400). So
    `capReached` and a hint are added there.
    """
    meta = result.get("metaData") if isinstance(result, dict) else None
    items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(meta, dict) or not isinstance(items, list):
        return result
    end = skip + len(items)
    if isinstance(meta.get("total"), int):
        if meta.get("hasMore"):
            meta["totalCapped"] = True
        else:
            meta["hasMore"] = end < meta["total"]
    if meta.get("hasMore") and (end >= cap or end > _MAX_SKIP):
        meta["capReached"] = True
        reason = (f"this report serves only the first {cap} rows of a window and no skip "
                  "reaches the rest" if end >= cap
                  else f"the API takes no skip above {_MAX_SKIP}, so no page reaches the rest")
        result["hint"] = (f"{reason}: narrow the window (continue from the last row's time) "
                          "or add filters")
    return result


def _report_rows(result: Any, columns: list[str] | None, default: tuple[str, ...] | None,
                 full: bool) -> Any:
    """Keep `columns` (else `default`) of every row, in place; full=True keeps whole rows."""
    keep = tuple(columns) if columns else default
    if full or not keep or not isinstance(result, dict) or not isinstance(result.get("items"), list):
        return result
    result["items"] = [{k: row[k] for k in keep if k in row} if isinstance(row, dict) else row
                       for row in result["items"]]
    return result


def _column_refusal(result: Any, columns: list[str] | None, full: bool) -> dict[str, Any] | None:
    """The refusal for a `columns` name that no row of the answer has, or None.

    A name that matched no field used to be dropped without a word, so a guessed name
    (`time` for `createdTimestamp`) came back as rows that simply lacked it. With no rows
    there is nothing to check against, and full=True does not use `columns`.
    """
    if full or not columns or not isinstance(result, dict):
        return None
    rows = [r for r in result.get("items") or [] if isinstance(r, dict)]
    if not rows:
        return None
    known = set().union(*(r.keys() for r in rows))
    unknown = [c for c in columns if c not in known]
    if not unknown:
        return None
    return {"error": f"unknown column(s) {unknown}: no row of this answer has them - "
                     "name the row's own fields (availableColumns)",
            "unknownColumns": unknown, "availableColumns": sorted(known)}


def _no_bridge_ids(bridge_ids: Any) -> str:
    """The refusal for the old `bridge_ids` argument, or "".

    No report has a `bridgeIds` filter: the Cloud ignored the field and answered with every
    server's rows, so a call that still passes it must not come back looking filtered.
    """
    if not bridge_ids:
        return ""
    return json.dumps({
        "error": "bridge_ids is not a filter of this report: the Cloud ignored it and returned "
                 "every server's rows. Nothing was sent.",
        "fix": "pass server_ids - a bridge's `senderId` from get_bridges (for MT4 it equals the "
               "bridge id) or a componentId from get_report_components",
    }, indent=2)


@mcp.tool(title="Reports: list the components for report filters", annotations=_READ_ONLY)
async def get_report_components(
    types: list[str] | None = None,
    include_deleted: bool = False,
) -> str:
    """List the components the reports know - ids for their server and LP filters.

    Args:
        types: keep only these: "LiquidityProvider", "FixServer", "MT4", "MT5",
            "MatchingEngine", "DataWarehouse". Omitted = all.
        include_deleted: also list deleted components; their history stays in the reports.

    Returns {items[{componentId, internalId, name, type, isDeleted}]}. `componentId` is the
    id to filter a report by: for an MT4 / MT5 server it is the bridge's `senderId` (not the
    bridge id), for an LP its id, for a FIX server its sender id. An MT server is listed
    twice, as MT4 / MT5 and as DataWarehouse.
    """
    body: dict[str, Any] = {}
    if types:
        body["types"] = types
    if include_deleted:
        body["includeDeleted"] = True
    result = await _post("/api/v1/report/config/component", body)
    return json.dumps(result, indent=2)


@mcp.tool(title="Reports: list the core symbols as the reports know them", annotations=_READ_ONLY)
async def get_report_core_symbols(
    search: str = "",
    skip: int = 0,
    take: int = 1000,
) -> str:
    """List the client's core symbols as the reports know them.

    Each: {name, type, decimalPlaces}.

    The Cloud returns the whole list in one answer and has no filter, so the search and
    the paging are done here.

    Args:
        search: keep the symbols whose name contains this text (case-insensitive).
        skip, take: page of the filtered list (take default 1000).

    Returns {items, metaData{total, hasMore}, refs}; total counts the filtered list.
    """
    result = await _post("/api/v1/report/config/core-symbols", {})
    items = result.get("items") if isinstance(result, dict) else None
    if not isinstance(items, list):
        return json.dumps(result, indent=2)
    needle = search.lower()
    rows = [row for row in items
            if needle in str(row.get("name", "") if isinstance(row, dict) else row).lower()]
    skip, take = max(skip, 0), max(take, 1)
    page = rows[skip:skip + take]
    result["items"] = page
    result["metaData"] = {"total": len(rows), "hasMore": skip + len(page) < len(rows)}
    return json.dumps(result, separators=(",", ":"))


_TRADE_EXECUTION_COLUMNS = (
    "createdTimestamp", "takerComponentId", "takerAccountNumber", "takerAccountGroup",
    "takerDealId", "takerOrderId", "coreSymbol", "takerSymbol", "orderSide", "orderType",
    "volumeInLots", "hedgingType", "executionResult", "executionId", "takerRequestPrice",
    "takerClientPrice", "otherType", "otherComponentId", "otherFillPrice",
    "otherClientOrderId", "otherRejectReason", "traceId",
)


@mcp.tool(title="Reports: Trade Execution", annotations=_READ_ONLY)
async def get_trade_execution_report(
    date_from: str,
    date_to: str,
    server_ids: list[int] | None = None,
    liquidity_provider_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    logins: list[str] | None = None,
    groups: list[str] | None = None,
    hedging_types: list[str] | None = None,
    execution_results: list[str] | None = None,
    trace_ids: list[str] | None = None,
    newest_first: bool = False,
    columns: list[str] | None = None,
    full: bool = False,
    skip: int = 0,
    take: int = 100,
) -> str:
    """Run the Trade Execution report: one row per execution.

    Endpoint: POST /report/trade-execution.

    Was get_trade_blotter until 2026-10-10. It is NOT the Cloud UI's Trade Blotter page -
    that is get_trade_blotter_rows.

    Args:
        date_from, date_to: ISO UTC, e.g. "2026-09-15T09:32:00.000Z".
        server_ids: taker component ids - a bridge's `senderId` from get_bridges or a
            componentId from get_report_components, NOT the bridge id. Omitted = all.
        liquidity_provider_ids: LP ids (sent as `makers`).
        symbols: core symbols. logins: accounts as strings ("!1004" excludes one).
        groups: MT group names. trace_ids: exact trace ids ("<component>_<id>").
        hedging_types: any of "ABook", "BBook", "Mixed".
        execution_results: any of New, Filled, PartiallyFilled, Rejected, Cancelled,
            Expired, Updated, Replaced, ...
        newest_first: rows come oldest first unless set.
        columns: row fields to keep, by the row's own names (createdTimestamp,
            takerAccountNumber, hedgingType, executionResult, otherFillPrice, ...); default:
            22 of them - time, taker ids, login, group, symbols, side, volume, book, result,
            prices, LP id / order id / reject reason, traceId. A name no row has is refused
            (availableColumns lists the row's fields). full=True returns whole rows (~100
            fields, 3.5 KB each).
        skip, take: page (take max 1000).

    Returns {items, metaData{hasMore, capReached?}, refs{makers, takers}, hint?}, or {error,
    unknownColumns, availableColumns}. Only the first 10 000 rows of a window can be read;
    past that narrow the window.

    An id that is not this client's is dropped without an error. No server id left -> 400
    "At least one server must be provided"; no LP id left -> an empty report. A symbol
    the client does not have -> 400 "At least one symbol should be selected".
    """
    filt = _report_filter(
        date_from, date_to, servers=server_ids or None, makers=liquidity_provider_ids or None,
        symbols=symbols or None, logins=logins or None, groups=groups or None,
        hedgingTypes=hedging_types or None, executionResults=execution_results or None,
        traceIds=trace_ids or None, sorting="Desc" if newest_first else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/trade-execution", body, timeout=_REPORT_TIMEOUT)
    refusal = _column_refusal(result, columns, full)
    if refusal:
        return json.dumps(refusal)
    _report_rows(result, columns, _TRADE_EXECUTION_COLUMNS, full)
    return json.dumps(_report_page(result, skip, _CAP_EXECUTION), separators=(",", ":"))


# The five execution results the Trade Blotter page offers and sends (its "Result" filter,
# seen 2026-10-10); the endpoint returns nothing without the list. "New" is not among them:
# the page never shows such rows, and they count against the 1 000-row cap of a window.
_TRADE_BLOTTER_RESULTS = ["Filled", "PartiallyFilled", "Rejected", "Cancelled", "Expired"]

_TRADE_BLOTTER_COLUMNS = (
    "tradeId", "dealId", "executionId", "senderId", "gatewayId", "timestamp", "symbol",
    "orderSide", "volume", "aBookVolume", "aBookFilledVolume", "executionResult",
    "liquidityProviderName", "liquidityProviderOrderId", "clOrderId", "execId",
    "__fromCache",
)


@mcp.tool(title="Reports: Trade Blotter rows", annotations=_READ_ONLY)
async def get_trade_blotter_rows(
    date_from: str,
    date_to: str,
    server_ids: list[int] | None = None,
    execution_results: list[str] | None = None,
    hedging_type: str = "Any",
    trade_id: int | None = None,
    columns: list[str] | None = None,
    full: bool = False,
    skip: int = 0,
    take: int = 100,
    newest_first: bool = False,
) -> str:
    """Read the rows of the Cloud UI's Trade Blotter page.

    Endpoint: POST /report/trade-blotter.

    Args:
        date_from, date_to: ISO UTC, e.g. "2026-09-15T09:32:00.000Z".
        server_ids: taker component ids — the bridge's `senderId` from get_bridges,
            or a componentId from get_report_components. Omitted = every server, as
            the page asks. A bridge `id` / internal id is rejected (400 "At least one
            server must be provided").
        execution_results: default = the five the page offers: Filled, PartiallyFilled,
            Rejected, Cancelled, Expired. The page never shows "New" rows (no execution
            result yet) - name it to get them; also Updated, Replaced, CancelPending, ...
        hedging_type: "Any", "ABook", "BBook" or "Partial".
        trade_id: keep only rows of this tradeId (filtered here, in this page only).
        columns: fields to keep per row, by the row's own names; default: tradeId, dealId,
            executionId, senderId, gatewayId (the bridge id), timestamp, symbol,
            orderSide, volume, aBookVolume, aBookFilledVolume, executionResult,
            liquidityProviderName,
            liquidityProviderOrderId, clOrderId, execId, __fromCache. A name no row has is
            refused (availableColumns). full=True returns whole rows (2 KB each).
        skip, take: page (take max 1000). newest_first: oldest first unless set.

    Returns {total, shown, hasMore, items[], capReached?, hint?}, or {error, unknownColumns,
    availableColumns}. `total` is the rows in
    this page, not in the window: read hasMore. Only the first 1 000 rows of a window can
    be read - past that the Cloud answers an empty page with hasMore true; narrow the window.
    tradeId is the Cloud's own id, not the MT5 deal ticket. Rows arrive only after
    the ECN execution reports (~15 min). A row with no liquidityProviderOrderId cannot be
    drilled into (404). Drill-down: get_trade_blotter_execution.
    """
    filt = _report_filter(date_from, date_to, servers=server_ids or None,
                          executionResults=execution_results or _TRADE_BLOTTER_RESULTS,
                          hedgingType=hedging_type, sorting="Desc" if newest_first else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/trade-blotter", body, timeout=_REPORT_TIMEOUT)
    refusal = _column_refusal(result, columns, full)
    if refusal:
        return json.dumps(refusal)
    _report_page(result, skip, _CAP_BLOTTER)
    meta = result.get("metaData") or {}
    rows = [r for r in (result.get("items") or []) if isinstance(r, dict)]
    if trade_id is not None:
        rows = [r for r in rows if str(r.get("tradeId")) == str(trade_id)]
    if not full:
        keep = tuple(columns) if columns else _TRADE_BLOTTER_COLUMNS
        rows = [{k: r[k] for k in keep if k in r} for r in rows]
    out: dict[str, Any] = {"total": meta.get("total", len(result.get("items") or [])),
                           "shown": len(rows), "hasMore": bool(meta.get("hasMore")), "items": rows}
    if meta.get("capReached"):
        out.update(capReached=True, hint=result["hint"])
    if trade_id is not None and not rows and meta.get("hasMore"):
        out["warning"] = ("trade_id was looked for in this page only and the window holds more "
                          "rows: page on, or narrow the window around the trade")
    return json.dumps(out, separators=(",", ":"))


@mcp.tool(title="Reports: one Trade Blotter trade with its LP executions", annotations=_READ_ONLY)
async def get_trade_blotter_execution(
    sender_id: int,
    trade_id: int | str,
    execution_id: str,
    liquidity_provider_order_id: str | None = None,
) -> str:
    """Drill into one Trade Blotter row: the trade plus its LP executions.

    Was get_trade_execution until 2026-10-10 (POST /report/trade-blotter/execution).

    Take every id from a get_trade_blotter_rows row, and pass execution_id and
    liquidity_provider_order_id AS STRINGS exactly as the row shows them: they are
    19-digit int64s, and a JSON number that large is rounded on its way through the
    client (above 2^53: 9007199254740993 arrives as ...992), so the API answers
    404 "Trade <id> cannot be found" for a trade that exists.

    Args:
        sender_id: the taker component id — the same value passed as server_ids
            (the bridge's `senderId`). MT4 and MT5 trade ids can coincide: the result
            carries `warning` when the trade belongs to another server.
        trade_id: the row's tradeId (the Cloud's own id, not the MT5 deal ticket).
        execution_id: the row's executionId (matching-engine execution id).
        liquidity_provider_order_id: the row's liquidityProviderOrderId. The spec
            marks it optional, but without it the API answers 404
            "Trade <id> cannot be found". A row that has none (a "Rejected" row
            can lack it) always 404s.

    Returns {trade, executions[], warning?} with fills and LP responses.
    """
    try:
        body: dict[str, Any] = {
            "senderId": int(sender_id),
            "tradeId": int(str(trade_id)),
            "executionId": int(str(execution_id)),
        }
        if liquidity_provider_order_id not in (None, ""):
            body["liquidityProviderOrderId"] = int(str(liquidity_provider_order_id))
    except ValueError:
        return json.dumps({"error": "ids must be whole numbers, passed as strings, e.g. execution_id=\"9007199254740993\""})
    result = await _post("/api/v1/report/trade-blotter/execution", body)
    trade = result.get("trade") if isinstance(result, dict) else None
    found = trade.get("senderId") if isinstance(trade, dict) else None
    if found is not None and str(found) != str(body["senderId"]):
        result["warning"] = (f"this trade belongs to server {found}, not {body['senderId']}: take "
                             "sender_id and trade_id from the same row")
    return json.dumps(result, indent=2)


_ORDER_BLOTTER_COLUMNS = (
    "createdTimestamp", "traceId", "takerComponentId", "takerAccountNumber",
    "takerAccountGroup", "takerOrderId", "coreSymbol", "takerSymbol", "orderSide",
    "orderType", "volumeNotional", "volumeABookNotional", "matchingEngineExecutionResult",
    "matchingEngineExecutedPrice", "makerComponentId", "makerOrderId", "makerRejectReason",
    "executions",
)


@mcp.tool(title="Reports: Order Blotter", annotations=_READ_ONLY)
async def get_order_blotter(
    date_from: str,
    date_to: str,
    bridge_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    skip: int = 0,
    take: int = 100,
    server_ids: list[int] | None = None,
    liquidity_provider_ids: list[int] | None = None,
    logins: list[str] | None = None,
    groups: list[str] | None = None,
    trace_ids: list[str] | None = None,
    newest_first: bool = False,
    columns: list[str] | None = None,
    full: bool = False,
) -> str:
    """Run the Order Blotter report: one row per order.

    Why an order was B-booked: get_faq("hedging_rule_ignored") for a bridge or gateway,
    get_faq("fix_hedging_rule_ignored") for a FIX session.

    Endpoint: POST /report/order-blotter.

    Args:
        date_from, date_to: ISO UTC, e.g. "2026-09-15T09:32:00.000Z".
        bridge_ids: REMOVED - it was never a filter (the Cloud ignored it). Passing it is
            refused; use server_ids.
        server_ids: taker component ids - a bridge's `senderId` from get_bridges or a
            componentId from get_report_components, NOT the bridge id. Omitted = all.
        liquidity_provider_ids: LP ids (sent as `makers`).
        symbols: core symbols. logins: accounts as strings. groups: MT group names.
        trace_ids: exact trace ids ("<component>_<id>").
        newest_first: rows come oldest first unless set.
        columns: row fields to keep, by the row's own names. Default: createdTimestamp,
            traceId, takerComponentId, takerAccountNumber, takerAccountGroup, takerOrderId,
            coreSymbol, takerSymbol, orderSide, orderType, volumeNotional,
            volumeABookNotional, matchingEngineExecutionResult, matchingEngineExecutedPrice,
            makerComponentId, makerOrderId, makerRejectReason, and `executions` = how many
            child executions the order has. A name no row has is refused (availableColumns
            lists the row's fields). full=True returns whole rows with `orderExecutions[]`
            (about 13 KB a row).
        skip, take: page (take max 1000).

    Returns {items, metaData{hasMore, capReached?}, refs, hint?}, or {error, unknownColumns,
    availableColumns}. Only the first 1 000 rows of a window can be read - past that the
    Cloud answers an empty page with hasMore true; narrow the window.

    An id that is not this client's is dropped without an error; no server id left -> 400
    "At least one server must be provided".
    """
    refusal = _no_bridge_ids(bridge_ids)
    if refusal:
        return refusal
    filt = _report_filter(
        date_from, date_to, servers=server_ids or None, makers=liquidity_provider_ids or None,
        symbols=symbols or None, logins=logins or None, groups=groups or None,
        traceIds=trace_ids or None, sorting="Desc" if newest_first else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/order-blotter", body, timeout=_REPORT_TIMEOUT)
    if not full and isinstance(result.get("items"), list):
        for row in result["items"]:
            if isinstance(row, dict) and isinstance(row.get("orderExecutions"), list):
                row["executions"] = len(row["orderExecutions"])
    refusal = _column_refusal(result, columns, full)
    if refusal:
        return json.dumps(refusal)
    _report_rows(result, columns, _ORDER_BLOTTER_COLUMNS, full)
    return json.dumps(_report_page(result, skip, _CAP_BLOTTER), separators=(",", ":"))


@mcp.tool(title="Reports: Markouts", annotations=_READ_ONLY)
async def get_markouts_report(
    date_from: str,
    date_to: str,
    bridge_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    skip: int = 0,
    take: int = 100,
    server_ids: list[int] | None = None,
    liquidity_provider_ids: list[int] | None = None,
    logins: list[str] | None = None,
    groups: list[str] | None = None,
    newest_first: bool = False,
    columns: list[str] | None = None,
) -> str:
    """Run the Markouts report — trade-level markout analysis (toxic-flow detection).

    Args:
        date_from, date_to: ISO UTC, e.g. "2026-08-18T00:00:00.000Z".
        bridge_ids: REMOVED - it was never a filter (the Cloud ignored it). Passing it is
            refused; use server_ids.
        server_ids: taker component ids - a bridge's `senderId` from get_bridges or a
            componentId from get_report_components, NOT the bridge id. Omitted = all.
        liquidity_provider_ids: LP ids (sent as `makers`).
        symbols: core symbols (e.g. ["EURUSD", "XAUUSD"]).
        logins: accounts as strings. groups: MT group names or masks ("real\\*", "!demo*").
        newest_first: rows come oldest first unless set.
        columns: row fields to keep, by the row's own names; default: whole rows. A name no
            row has is refused (availableColumns lists the row's fields).
        skip, take: page (take max 1000).

    Returns {items, metaData{hasMore, capReached?}, refs, hint?}, or {error, unknownColumns,
    availableColumns}. Only the first 1 000 rows of a window can be read - past that the
    Cloud answers an empty page with hasMore true; narrow the window.

    Markouts come from a cache the Cloud builds with the Trade Blotter one: no rows for a
    period that has trades usually means the cache was not built for it. A wide window is slow.
    """
    refusal = _no_bridge_ids(bridge_ids)
    if refusal:
        return refusal
    filt = _report_filter(
        date_from, date_to, servers=server_ids or None, makers=liquidity_provider_ids or None,
        symbols=symbols or None, logins=logins or None, groups=groups or None,
        sorting="Desc" if newest_first else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/markouts", body, timeout=_REPORT_TIMEOUT)
    refusal = _column_refusal(result, columns, False)
    if refusal:
        return json.dumps(refusal)
    _report_rows(result, columns, None, False)
    return json.dumps(_report_page(result, skip, _CAP_BLOTTER), indent=2)


_MARKOUTS_AGG_DIMENSIONS = ("Login", "Symbol", "Group")
_MARKOUTS_AGG_KEYS = ("entityId", "hedgingType")


@mcp.tool(title="Reports: Markouts Aggregated View", annotations=_READ_ONLY)
async def get_markouts_aggregated(
    date_from: str,
    date_to: str,
    dimension: str = "Login",
    logins: list[str] | None = None,
    groups: list[str] | None = None,
    symbols: list[str] | None = None,
    servers: list[int] | None = None,
    fields: list[str] | None = None,
    include_curve: bool = False,
    skip: int = 0,
    take: int = 100,
) -> str:
    """Run the Markouts Aggregated View — markouts grouped by login, symbol or group.

    Gotchas:
    - Exists from Cloud v26.10.2. On an older one the
      endpoint is absent: check with search_api_endpoints("markouts", spec="report").
    - commissionInUsd: positive = earned by the broker. totalRevenueInUsd = spreadRevenueInUsd + markupRevenueInUsd +
      commissionInUsd; netCostInUsd = totalMarkoutInUsd - totalRevenueInUsd.
    - Every row is split by hedging book (ABook / BBook / Mixed); rows come ordered by
      totalMarkoutInUsd descending. Markout sign: positive = in the client's favour.
    - Same data source as get_markouts_report: empty when the markouts cache has not been
      built for the period.

    Args:
        date_from: start, ISO UTC (e.g. "2026-08-31T00:00:00.000Z").
        date_to: end, ISO UTC, exclusive.
        dimension: "Login", "Symbol" or "Group".
        logins: account logins as strings (e.g. ["1001"]).
        groups: MT group names.
        symbols: core symbols.
        servers: componentIds from get_report_components (a bridge's `senderId`, not its
            id); omitted = all. An id that is not the client's is dropped silently.
        fields: keep only these row fields (entityId and hedgingType always kept),
            e.g. ["spreadRevenueInUsd", "commissionInUsd", "totalRevenueInUsd"].
        include_curve: keep the per-row markout curve (~25 points per row; dropped
            by default to keep the result small).
        skip: pagination offset, at most 9999 (the API takes no larger one).
        take: rows to return (max 1000).

    Returns {items, metaData{hasMore}, methodology}; each item is one row of the view.
    """
    if dimension not in _MARKOUTS_AGG_DIMENSIONS:
        raise ValueError(f"dimension must be one of {list(_MARKOUTS_AGG_DIMENSIONS)}, got {dimension!r}")
    filt = _report_filter(date_from, date_to, dimension=dimension, logins=logins or None,
                          groups=groups or None, symbols=symbols or None, servers=servers or None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/markouts/aggregated", body, timeout=_REPORT_TIMEOUT)
    _report_page(result, skip, _CAP_MARKOUTS_AGGREGATED)
    keep = (set(fields) | set(_MARKOUTS_AGG_KEYS)) if fields else None
    if keep is not None and include_curve:
        keep.add("curve")
    shaped = []
    for row in result.get("items") or []:
        if keep is not None:
            row = {k: v for k, v in row.items() if k in keep}
        elif not include_curve:
            row = {k: v for k, v in row.items() if k != "curve"}
        shaped.append(row)
    out = {"items": shaped, "metaData": result.get("metaData"),
           "methodology": result.get("methodology")}
    if result.get("hint"):
        out["hint"] = result["hint"]
    return json.dumps(out, indent=2)


_MIFIR = "/api/v1/report/regulatory/mifir"
# One endpoint per part. "summary" reads the report's own endpoint, which answers both parts
# at once ({trades, users, refs}).
_MIFIR_PARTS = {"trades": "/trades", "users": "/users", "summary": ""}
# A trade row has 37 fields (~1 KB) and most of them are empty unless the client fills them.
_MIFIR_TRADE_COLUMNS = (
    "createdTimestamp", "dealId", "login", "symbol", "side", "volume", "openPrice",
    "tradeEntryType", "countryIsoCode", "investmentDecision", "executionWithinFirm",
    "takerComponentId",
)
_MIFIR_LIST_CAP = 50  # logins and deal ids a summary lists


def _mifir_count(rows: list[dict[str, Any]], field: str,
                 names: dict[Any, str] | None = None) -> dict[str, int]:
    """Rows per value of `field`, most first; an empty value counts as "(none)"."""
    counts: dict[str, int] = {}
    for row in rows:
        value = row.get(field)
        key = "(none)" if value in (None, "") else (names or {}).get(value, str(value))
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def _mifir_summary(result: Any) -> Any:
    """Counts instead of rows, from one answer of the report's own endpoint (both parts)."""
    if not isinstance(result, dict):
        return result
    trades, users = result.get("trades") or {}, result.get("users") or {}
    t_rows = [r for r in trades.get("items") or [] if isinstance(r, dict)]
    u_rows = [r for r in users.get("items") or [] if isinstance(r, dict)]
    t_meta, u_meta = trades.get("metaData") or {}, users.get("metaData") or {}
    out_t: dict[str, Any] = {"total": t_meta.get("total"), "hasMore": bool(t_meta.get("hasMore")),
                             "read": len(t_rows)}
    if t_rows:
        deals = sorted(r["dealId"] for r in t_rows if isinstance(r.get("dealId"), int))
        times = sorted(str(r["createdTimestamp"]) for r in t_rows if r.get("createdTimestamp"))
        decisions: dict[str, list[Any]] = {}
        filled: dict[str, int] = {}
        for row in t_rows:
            if row.get("investmentDecision") not in (None, ""):
                decisions.setdefault(str(row["investmentDecision"]), []).append(row.get("dealId"))
            for key, value in row.items():
                if value not in (None, ""):
                    filled[key] = filled.get(key, 0) + 1
        if times:
            out_t.update(firstTime=times[0], lastTime=times[-1])
        if deals:
            out_t["dealIds"] = {"min": deals[0], "max": deals[-1],
                                "contiguous": deals == list(range(deals[0], deals[-1] + 1))}
        out_t.update(
            logins=len({str(r.get("login")) for r in t_rows}),
            bySymbol=_mifir_count(t_rows, "symbol"),
            bySide=_mifir_count(t_rows, "side", {0: "buy", 1: "sell"}),
            byTradeEntryType=_mifir_count(t_rows, "tradeEntryType"),
            byCountryIsoCode=_mifir_count(t_rows, "countryIsoCode"),
            investmentDecision={v: {"rows": len(ids), "dealIds": ids[:_MIFIR_LIST_CAP]}
                                for v, ids in decisions.items()},
            filled=filled)
    logins = sorted((r.get("login") for r in u_rows), key=str)
    out_u = {"total": u_meta.get("total"), "hasMore": bool(u_meta.get("hasMore")),
             "read": len(u_rows), "logins": logins[:_MIFIR_LIST_CAP],
             "withoutClientIdCode": sum(1 for r in u_rows if not r.get("clientIdCode"))}
    takers = [{k: t.get(k) for k in ("componentId", "name", "type")}
              for t in (result.get("refs") or {}).get("takers") or [] if isinstance(t, dict)]
    out: dict[str, Any] = {"trades": out_t, "users": out_u, "takers": takers}
    if out_t["hasMore"] or out_u["hasMore"]:
        out["hint"] = ("the summary counts only the first 1000 rows of each part: narrow the "
                       "window for a complete one")
    return out


@mcp.tool(title="Reports: MiFIR", annotations=_READ_ONLY)
async def get_mifir_report(
    date_from: str,
    date_to: str,
    part: str = "trades",
    server_ids: list[int] | None = None,
    logins: list[str] | None = None,
    groups: list[str] | None = None,
    symbols: list[str] | None = None,
    columns: list[str] | None = None,
    full: bool = False,
    skip: int = 0,
    take: int = 100,
) -> str:
    """Read the MiFIR regulatory report; EMIR is only on the Cloud portal.

    Its trades, its users, or a summary: POST /report/regulatory/mifir (/trades, /users).
    EMIR has no tool: it is the portal page /report/emir.

    Args:
        date_from, date_to: ISO UTC, e.g. "2026-09-15T09:32:00.000Z".
        part: "trades" (default) - one row per deal; "users" - one row per login of
            those trades (names, client id code and its type, date of birth);
            "summary" - counts instead of rows, from one read of up to 1 000 rows of
            each part: time span, deal-id range, rows per symbol / side / entry
            type / country, investmentDecision values, rows filling each field.
        server_ids: taker component ids - a bridge's `senderId` from get_bridges or a
            componentId from get_report_components, NOT the bridge id. Omitted = all.
        logins: accounts as strings ("!1004" excludes one). groups: MT group names.
        symbols: as the rows name them - MT symbols; a core symbol matches nothing.
        columns: row fields to keep, by the row's own names. Default for trades:
            createdTimestamp, dealId, login, symbol, side, volume, openPrice,
            tradeEntryType, countryIsoCode, investmentDecision, executionWithinFirm,
            takerComponentId; users: whole rows. A name no row has is refused
            (availableColumns). full=True returns whole trade rows (37 fields, ~1 KB).
        skip, take: page (take max 1000); summary ignores them.

    Returns {items, metaData{total, hasMore, capReached?}, refs, hint?}; summary:
    {trades, users, takers, hint?}; or {error, ...}. Only the first 10 000 rows of a
    window can be read.

    A trade row: side 0 = buy, 1 = sell; tradeEntryType Open / Close = the deal's entry
    in / out; createdTimestamp is UTC; most other fields are empty unless the client's
    setup fills them. Codes for countries the Cloud cannot match are given on the portal
    page /report/mifir ("Missed country ISO codes") - no API reads or sets them. No rows:
    no trades, or a role that does not reach the server - get_faq("empty_list").
    """
    suffix = _MIFIR_PARTS.get(part)
    if suffix is None:
        return json.dumps({"error": f"part must be one of {list(_MIFIR_PARTS)}, got {part!r}. "
                                    "Nothing was sent."})
    filt = _report_filter(date_from, date_to, servers=server_ids or None,
                          logins=logins or None, groups=groups or None, symbols=symbols or None)
    if part == "summary":
        body = {"filter": filt, "pagination": {"skip": 0, "take": 1000}}
        result = await _post(_MIFIR, body, timeout=_REPORT_TIMEOUT)
        return json.dumps(_mifir_summary(result), separators=(",", ":"))
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post(_MIFIR + suffix, body, timeout=_REPORT_TIMEOUT)
    refusal = _column_refusal(result, columns, full)
    if refusal:
        return json.dumps(refusal)
    _report_rows(result, columns, _MIFIR_TRADE_COLUMNS if part == "trades" else None, full)
    return json.dumps(_report_page(result, skip, _CAP_EXECUTION), separators=(",", ":"))


# FIX tags whose values are secrets: they are masked before anything leaves this server.
_FIX_SECRET_TAGS = {554: "Password", 925: "NewPassword", 96: "RawData",
                    1402: "EncryptedPassword", 1404: "EncryptedNewPassword"}
_FIX_SECRET_IDS = {str(tag) for tag in _FIX_SECRET_TAGS}
_FIX_SECRET_NAMES = {name.lower() for name in _FIX_SECRET_TAGS.values()}
_FIX_SECRET_ALT = "|".join(sorted(_FIX_SECRET_IDS))
# `raw` is SOH-delimited. A copy delimited by "|" is masked too, but only when it has no SOH:
# a password may itself hold a "|".
_FIX_SECRET_RE = re.compile(rf"(^|\x01)({_FIX_SECRET_ALT})=[^\x01]*")
_FIX_SECRET_PIPE_RE = re.compile(rf"(^|\|)({_FIX_SECRET_ALT})=[^|]*")


def _mask_fix_secrets(result: Any) -> int:
    """Mask secret tag values in a fix-message report in place; return how many were masked."""
    masked = 0
    for item in (result.get("items") or []) if isinstance(result, dict) else []:
        if not isinstance(item, dict):
            continue
        raw = item.get("raw")
        if isinstance(raw, str):
            pattern = _FIX_SECRET_RE if "\x01" in raw else _FIX_SECRET_PIPE_RE
            item["raw"], n = pattern.subn(lambda m: f"{m.group(1)}{m.group(2)}=***", raw)
            masked += n
        for field in item.get("fields") or []:
            if not isinstance(field, dict) or not field.get("value"):
                continue
            names = {str(field.get(key, "")).lower() for key in ("tagName", "tag")}
            if str(field.get("tagId")) in _FIX_SECRET_IDS or names & _FIX_SECRET_NAMES:
                field["value"] = "***"
                masked += 1
    return masked


# The tags get_fix_messages(summary=True) keeps, under their FIX 4.4 names: what an order trace
# needs to tell fills apart. 583 (ClOrdLinkID) is the tag a FIX server reads the client account /
# group from by default; 820 (TradeLinkID) carries the trace id on the LP side.
_FIX_SUMMARY_TAGS = {
    "1": "Account", "6": "AvgPx", "11": "ClOrdID", "14": "CumQty", "17": "ExecID",
    "31": "LastPx", "32": "LastQty", "37": "OrderID", "38": "OrderQty", "39": "OrdStatus",
    "40": "OrdType", "44": "Price", "54": "Side", "55": "Symbol", "58": "Text",
    "59": "TimeInForce", "60": "TransactTime", "150": "ExecType", "151": "LeavesQty",
    "262": "MDReqID", "583": "ClOrdLinkID", "820": "TradeLinkID"}
_FIX_SUMMARY_ITEM_KEYS = ("timestamp", "type", "direction", "componentId", "senderCompId",
                          "targetCompId", "traceId")


def _fix_summary(item: dict) -> dict:
    """One fix-message row reduced to its key tags; a book snapshot also to bids / asks."""
    out = {k: item[k] for k in _FIX_SUMMARY_ITEM_KEYS if item.get(k) not in (None, "")}
    raw = item.get("raw")
    if not isinstance(raw, str):
        return out
    msg: dict[str, str] = {}
    book: dict[str, list[list[str | None]]] = {"bids": [], "asks": []}
    side = None
    for pair in raw.split("\x01" if "\x01" in raw else "|"):
        tag, eq, value = pair.partition("=")
        if not eq:
            continue
        if tag == "269":  # MDEntryType opens a level: 0 = bid, 1 = offer, anything else is skipped
            side = {"0": "bids", "1": "asks"}.get(value)
            if side:
                book[side].append([None, None])
        elif tag in ("270", "271"):
            if side:
                book[side][-1][0 if tag == "270" else 1] = value
        elif tag in _FIX_SUMMARY_TAGS:
            msg.setdefault(_FIX_SUMMARY_TAGS[tag], value)
    out["msg"] = msg
    # A Market Data Request names the entry types it wants (269=0 / 269=1) with no price:
    # those are not levels of a book.
    book = {name: [lv for lv in levels if lv[0] is not None] for name, levels in book.items()}
    out.update({name: levels for name, levels in book.items() if levels})
    return out


@mcp.tool(title="Reports: FIX Messages", annotations=_READ_ONLY)
async def get_fix_messages(
    date_from: str,
    date_to: str,
    liquidity_provider_ids: list[int] | None = None,
    server_ids: list[int] | None = None,
    sender_comp_ids: list[str] | None = None,
    target_comp_ids: list[str] | None = None,
    accounts: list[str] | None = None,
    trace_ids: list[str] | None = None,
    symbols: list[str] | None = None,
    message_types: list[str] | None = None,
    direction: str | None = None,
    skip: int = 0,
    take: int = 100,
    include_fields: bool = False,
    summary: bool = False,
) -> str:
    """Run the FIX Messages report: raw FIX of LPs and FIX servers, newest first.

    Passwords (tags 554, 925, 96, 1402, 1404) come back as `***`; `maskedSecrets` counts them.

    Args:
        date_from / date_to: ISO UTC, e.g. "2026-01-01T00:00:00.000Z". Keep windows short
            (1-5 min): only the newest 1 000 messages of a window can be read. Give whole
            seconds: the Cloud drops the milliseconds of both, so a window inside one
            second returns nothing. Rows land in batches: read a window 15 s after its
            end.
        liquidity_provider_ids: LP component ids (sent as `makers`).
        server_ids: FIX server component ids (sent as `servers`), e.g. the `takerSenderId` of
            get_fix_sessions_by_taker — not its internal id.
            With one of the two given, the other side is off. Neither given = all.
        sender_comp_ids / target_comp_ids: exact SenderCompID / TargetCompID ("<Name>_t"):
            one session's messages.
        accounts / trace_ids ("<component>_<id>"): exact values.
        symbols: exact, on the row's `symbol`: tag 55 - but a MarketDataRequest's is its
            MDReqID (262), so find those by 55 in `raw` (`msg.Symbol` with summary).
        message_types: e.g. ["NewOrderSingle", "ExecutionReport"]. Without it market data and
            heartbeats flood the result.
        direction: "Incoming" or "Outgoing".
        skip / take: pagination (take max 1000).
        include_fields: keep `fields[]`, the parsed tags (+1.2 KB a message; `raw` has them).
        summary: ~40-70 % smaller: the header fields and `msg`, the order / fill tags by
            FIX 4.4 name (ClOrdID, ExecID, OrdStatus, LastPx, ...); a book
            snapshot adds `bids` / `asks` ([price, size] levels). No `raw`.

    Returns {refs, metaData{hasMore, capReached?}, items[{timestamp, type, raw, senderCompId,
    targetCompId, direction, componentId, ...}], maskedSecrets, hint?}. An LP or server id
    that is not this client's is dropped without an error: no rows and empty `refs`, as
    for a window with no message.
    """
    makers, servers = liquidity_provider_ids or None, server_ids or None
    # An omitted `makers` is filled with every LP and an omitted `servers` with every FIX
    # server, so a filter on one side alone still returns the other side's messages.
    if makers and not servers:
        servers = []
    elif servers and not makers:
        makers = []
    filt = _report_filter(
        date_from, date_to, makers=makers, servers=servers,
        senderCompIds=sender_comp_ids or None, targetCompIds=target_comp_ids or None,
        accounts=accounts or None, traceIds=trace_ids or None, symbols=symbols or None,
        includedTypes=message_types or None, directions=[direction] if direction else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/fix-message", body, timeout=_REPORT_TIMEOUT)
    if isinstance(result, dict):
        result["maskedSecrets"] = _mask_fix_secrets(result)
        if summary:
            result["items"] = [_fix_summary(item) if isinstance(item, dict) else item
                               for item in result.get("items") or []]
        elif not include_fields:
            for item in result.get("items") or []:
                if isinstance(item, dict):
                    item.pop("fields", None)
    return json.dumps(_report_page(result, skip, _CAP_BLOTTER), separators=(",", ":"))


@mcp.tool(title="Reports: Open Positions Reconciliation", annotations=_READ_ONLY)
async def get_open_positions(
    bridge_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    skip: int = 0,
    take: int = 50,
    server_ids: list[int] | None = None,
    liquidity_provider_ids: list[int] | None = None,
    logins: list[str] | None = None,
    groups: list[str] | None = None,
) -> str:
    """Open Positions Reconciliation: the LPs' positions next to the takers', now.

    Args:
        bridge_ids: REMOVED - it was never a filter (the Cloud ignored it). Passing it is
            refused; use server_ids.
        server_ids: taker component ids - a bridge's `senderId` from get_bridges or a
            componentId from get_report_components, NOT the bridge id. Omitted = all.
        liquidity_provider_ids: LP ids (sent as `makers`). Omitted = all; the LP rows cannot
            be switched off.
        symbols: core symbols. logins: accounts as strings. groups: MT groups or masks.
        skip, take: page. The Cloud has no paging here and returns every row; the page is
            cut from that answer.

    Returns {items, metaData{total, hasMore}, refs}. An LP row has `componentId` = the LP,
    `makerVolumeNotional` and `price`; a taker row has `componentId` = the server and the
    taker* fields (login, group, volumes).

    A server id that is not this client's is dropped without an error - the taker rows are
    then missing, the LP rows still come. No LP id left -> 400 "At least one maker must be
    provided".
    """
    refusal = _no_bridge_ids(bridge_ids)
    if refusal:
        return refusal
    filt = _report_filter(servers=server_ids or None, makers=liquidity_provider_ids or None,
                          symbols=symbols or None, logins=logins or None, groups=groups or None)
    result = await _post("/api/v1/report/open-position", {"filter": filt},
                         timeout=_REPORT_TIMEOUT)
    items = result.get("items") if isinstance(result, dict) else None
    if isinstance(items, list):
        skip, take = max(skip, 0), max(take, 1)
        result["items"] = items[skip:skip + take]
        result["metaData"] = {"total": len(items),
                              "hasMore": skip + len(result["items"]) < len(items)}
    return json.dumps(result, indent=2)


@mcp.tool(title="Reports: open positions of the LPs", annotations=_READ_ONLY)
async def get_maker_open_positions(
    liquidity_provider_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    skip: int = 0,
    take: int = 50,
) -> str:
    """Get the LPs' (makers') open positions, as of now.

    Args:
        liquidity_provider_ids: LP ids (sent as `makers`). Omitted = every LP of the client.
        symbols: core symbols.
        skip, take: page (take max 100).

    Returns {items[{makerComponentId, timestamp, symbol, side, volumeNotional, price}],
    metaData{total, hasMore, capReached?}, refs, hint?}. Only the first 100 positions can
    be read; past that filter by LP or symbol.

    An LP id that is not this client's is dropped without an error; when none is left the
    Cloud answers 400 "At least one maker must be provided".
    """
    filt = _report_filter(makers=liquidity_provider_ids or None, symbols=symbols or None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 100)}}
    result = await _post("/api/v1/report/maker/open-position", body, timeout=_REPORT_TIMEOUT)
    return json.dumps(_report_page(result, skip, _CAP_MAKER_POSITIONS), indent=2)


# The raw tick report reads its window in slices - the first 15 minutes, then each clock
# hour - and takes at most this many ticks from a slice. It does not say when a slice was cut.
_TICKS_PER_SLICE = 1001


@mcp.tool(title="Reports: raw LP ticks", annotations=_READ_ONLY)
async def get_maker_ticks_raw(
    liquidity_provider_ids: list[int],
    symbols: list[str],
    minutes_back: int = 1,
    skip: int = 0,
    take: int = 10,
    date_from: str | None = None,
    date_to: str | None = None,
    newest_first: bool = False,
) -> str:
    """Raw LP (maker) ticks: the top-of-book quotes each LP sent, before any markup.

    Gotcha - the report is silently incomplete on a busy window. The Cloud reads the window
    in slices (its first 15 minutes, then each clock hour) and takes at most 1 001 ticks
    from a slice, with no flag: an hour of EURUSD came back as two bursts with gaps that
    were not gaps in the quotes. When `total` reaches 1 001 the result carries `warning`;
    for a complete series keep the window so short that total stays below it (one LP, one
    symbol, a few minutes). The newest ticks appear only in the Cloud's batches, about
    every 30 s.

    Args:
        liquidity_provider_ids: LP ids (sent as `makers`). An id that is not this client's
            is dropped without an error: no rows.
        symbols: core symbols, e.g. ["EURUSD", "XAUUSD"]. All unknown -> 400. A symbol
            deleted from the catalogue is unknown from then on, for past windows too:
            read its ticks before deleting it.
        minutes_back: the window is the last N minutes (default 1), by this machine's
            clock ...
        date_from, date_to: ... unless both are given: ISO UTC, e.g.
            "2026-10-09T12:00:00.000Z". The Cloud drops the milliseconds of both: a window
            inside one second returns nothing, and rows from the start of date_from's
            second come back. Give whole seconds.
        newest_first: ticks come oldest first unless set.
        skip, take: page (take default 10, max 1000).

    Returns {items[{coreSymbol, timestamp, makerId, bestBid, bestAsk, spread, bidQuantity,
    askQuantity}], metaData{total, hasMore, totalCapped?}, refs{makers}, warning?}.
    totalCapped = total is only a floor (the Cloud counted skip + take x 10 rows): page on
    or raise take. `refs.makers` lists every LP of the client, not the ones with ticks.
    """
    if date_from and date_to:
        start, end = date_from, date_to
    else:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=minutes_back)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        end = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    filt = _report_filter(start, end, makers=liquidity_provider_ids, symbols=symbols,
                          sorting="Desc" if newest_first else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/ticks/maker/raw", body, timeout=_REPORT_TIMEOUT)
    _report_page(result, skip, _CAP_EXECUTION)
    meta = result.get("metaData") if isinstance(result, dict) else None
    if isinstance(meta, dict) and isinstance(meta.get("total"), int) \
            and meta["total"] >= _TICKS_PER_SLICE:
        result["warning"] = (
            f"total reached {_TICKS_PER_SLICE}: the Cloud takes at most {_TICKS_PER_SLICE} ticks "
            "from each slice of the window (its first 15 minutes, then each clock hour) and "
            "does not say when a slice was cut, so a gap in these rows may be the cut, not a "
            "pause in quotes. Narrow the window until total stays below it.")
    return json.dumps(result, separators=(",", ":"))


# ===========================================================================
# LP FIX Session (Connector) Tools
# ===========================================================================

def _xlsx_data_rows(path: str) -> int | None:
    """Rows below the header of an .xlsx's first sheet that hold a value; None when the
    file cannot be read. A courtesy count: it must never turn a good export into an error."""
    try:
        import warnings

        import openpyxl

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")   # the export carries data-validation extensions
            workbook = openpyxl.load_workbook(path, read_only=True)
            try:
                rows = workbook.worksheets[0].iter_rows(min_row=2, values_only=True)
                return sum(1 for row in rows if any(cell not in (None, "") for cell in row))
            finally:
                workbook.close()
    except Exception:  # noqa: BLE001
        return None


@mcp.tool(title="LP FIX sessions: export a session's parameters to an Excel file",
          annotations=_FILE_WRITE)
async def export_lp_session_parameters(
    lp_id: int,
    session_name: str,
    save_to: str = "",
    overwrite: bool = False,
) -> str:
    """Export the parameters of one LP (maker-side) FIX session as an Excel file.

    POST liquidity-provider/session/parameter/export answers a link, not the values:
    {originalFileName, contentType, signedUrl}, valid for one hour. Pass save_to to get
    the file: one sheet, columns Name / Type / Value (SenderCompID, TargetCompID,
    ResetSequenceNumber, MarketDepth, UserPassword, ...). update_lp_session_parameters
    changes the values.

    Gotchas:
      - A value of type Password (UserPassword) is EMPTY in the file: the Cloud does
        not export it, and no API reads it.
      - A session name the LP does not have answers 200 with an EMPTY sheet, not an
        error. With save_to the tool counts the rows: parameterCount 0 comes with a
        `warning`. Without save_to nothing tells the two apart.
      - A bare 500: no LP with this id. 403 "No access": another client's LP.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        session_name: the session NAME, e.g. "YOURBOURSE-QUOTES"
            (get_fix_sessions_by_maker: `fixSessionName`) — not the SenderCompID.
        save_to: optional: a file name for the .xlsx (it lands in the user's folder for
            files) or a full path in it.

    Returns {httpStatus, ok, body{originalFileName, contentType, signedUrl[, savedTo,
    savedBytes, parameterCount, warning, saveError]}[, hint]}. Needs
    LiquidityProviderView.
    """
    save_to = _local_path(save_to)
    _check_target(save_to, overwrite)
    body = {"liquidityProviderId": lp_id, "sessionName": session_name}
    result = await _post_status(
        "/api/v1/config/liquidity-provider/session/parameter/export", body
    )
    if result["httpStatus"] == 500:
        result["hint"] = ("a bare 500 here means no liquidity provider with this id "
                          "(get_fix_sessions_by_maker lists them)")
    saved = await _save_signed_url(result.get("body"), save_to)
    if isinstance(saved, dict) and saved.get("savedTo"):
        count = _xlsx_data_rows(saved["savedTo"])
        if count is not None:
            saved["parameterCount"] = count
        if count == 0:
            saved["warning"] = (
                "the sheet holds no parameters: the Cloud answers 200 with an empty sheet "
                f"for a session name the LP does not have - check {session_name!r} against "
                "fixSessionName in get_fix_sessions_by_maker")
        result["body"] = saved
    elif saved is not None:
        result["body"] = saved
    return json.dumps(result, indent=2)


# ---------------------------------------------------------------------------
# The parameters of an LP session are written through one API:
# liquidity-provider/session/parameter/import, the export's sheet uploaded (Name, Type,
# Value). What the Cloud and the LP's liquidity manager do with it:
#   - a row updates the parameter of that name, letter case aside, or adds it; the type
#     of the row becomes the parameter's type. A parameter the file does not list is
#     left alone, and no row removes one;
#   - a row with an empty value is refused - so the export's empty password is never
#     written over the stored one;
#   - a session name the LP does not have makes a new session under that name;
#   - the liquidity manager stores the session in its configuration only: the running
#     FIX session uses it from the LP's next start;
#   - the answer is 200 whatever happened, and rows the liquidity manager did not take
#     still read Success.
# Hence the tool checks the session against the LP's own (fix-session/maker), never
# writes a password, uploads only the rows that change something and reads the export
# again.
# ---------------------------------------------------------------------------

_LP_SESSION_EXPORT = "/api/v1/config/liquidity-provider/session/parameter/export"
_LP_SESSION_IMPORT = "/api/v1/config/liquidity-provider/session/parameter/import"
_LP_SESSION_COLUMNS = ("Name", "Type", "Value")
_LP_SESSION_TYPES = ("String", "Boolean", "Integer", "Double")   # Password is never written
_LP_COMP_ID_NAMES = ("sendercompid", "targetcompid")
_LP_COMP_ID_MAX = 64   # the liquidity connector cuts a longer CompID
_LP_SESSION_IMPORT_TIMEOUT = 60.0


def _is_timeout_parameter(name: str) -> bool:
    upper = name.upper()
    return upper == "STALE_ORDER_TIMEOUT" or upper.endswith("_STALE_ORDER_TIMEOUT")


def _session_type(value: Any) -> str:
    """A writable parameter type by its name, any case. ValueError otherwise."""
    for kind in _LP_SESSION_TYPES:
        if str(value).strip().lower() == kind.lower():
            return kind
    raise ValueError(f"type {value!r} is not one of {list(_LP_SESSION_TYPES)}")


def _session_value(value: Any, kind: str, name: str) -> str:
    """A parameter value as the import takes it - text, checked by the import's rules
    for the type. ValueError for what it would refuse."""
    if kind == "Boolean":
        if isinstance(value, bool):
            return "True" if value else "False"
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            return value.strip().capitalize()
        raise ValueError(f"{value!r} is not True or False")
    if kind == "Integer":
        number = _whole_number(value, "the value")
        if not -2 ** 63 <= number < 2 ** 63:
            raise ValueError(f"{value!r} is out of the range of an Integer")
        return str(number)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{value!r} is not a {kind}")
    text = value.strip() if isinstance(value, str) else str(value)
    if not text:
        raise ValueError("the value is empty - the import refuses an empty value")
    if kind == "Double":
        try:
            if not math.isfinite(float(text)):
                raise ValueError
        except ValueError:
            raise ValueError(f"{value!r} is not a number") from None
        return text
    if any(c in text for c in "\r\n\t"):
        raise ValueError("the value has a line break or a tab")
    if name.lower() in _LP_COMP_ID_NAMES and len(text) > _LP_COMP_ID_MAX:
        raise ValueError(f"{name} is longer than {_LP_COMP_ID_MAX} characters: the "
                         "liquidity connector would cut it")
    return text


def _session_same(held: str, wanted: str, kind: str) -> bool:
    """Whether a stored value and a wanted one are the same value of the type."""
    try:
        if kind == "Boolean":
            return held.strip().lower() == wanted.strip().lower()
        if kind == "Integer":
            return int(held) == int(wanted)
        if kind == "Double":
            return math.isclose(float(held), float(wanted), rel_tol=1e-12, abs_tol=0.0)
    except ValueError:
        return False
    return held == wanted


async def _read_lp_session(lp_id: int, session: str) -> dict[str, dict[str, str]]:
    """The parameters of one LP session by lower-cased name - {name, type, value} - from
    its export. A Password value is empty there. Raises when the file cannot be read."""
    import pathlib
    import tempfile

    answer = await _post_500_hint(_LP_SESSION_EXPORT,
                                  {"liquidityProviderId": lp_id, "sessionName": session},
                                  _LP_500_HINT)
    with tempfile.TemporaryDirectory() as folder:
        path = str(pathlib.Path(folder) / "session.xlsx")
        saved = await _save_signed_url(answer, path)
        if not (isinstance(saved, dict) and saved.get("savedTo")):
            why = saved.get("saveError") if isinstance(saved, dict) else None
            raise RuntimeError("the export of the session could not be downloaded"
                               + (f" ({why})" if why else ""))
        rows, problem = _read_sheet(path, _LP_SESSION_COLUMNS, "parameter sheet")
    if problem:
        raise RuntimeError(f"the export of the session cannot be read: {problem}")
    out: dict[str, dict[str, str]] = {}
    for item in rows:
        name, kind, value = item["cells"]
        out[_cell_text(name).lower()] = {"name": _cell_text(name), "type": _cell_text(kind),
                                         "value": "" if value is None else str(value).strip()}
    return out


def _session_import_answer(answer: dict[str, Any],
                           sent: int) -> tuple[dict[str, Any], dict[str, str]]:
    """(the summary of a session-parameter import's answer, the messages of its refused
    rows by lower-cased parameter name). An item without `resource` is not a row: the
    refusal of the whole file, or a save that failed. The values the answer repeats are
    left out."""
    summary: dict[str, Any] = {"httpStatus": answer.get("httpStatus"), "rowsSent": sent}
    refused: dict[str, str] = {}
    errors = [str(answer["error"])] if answer.get("error") else []
    body = answer.get("body")
    items = body.get("items") if isinstance(body, dict) else None
    if answer.get("httpStatus") is not None and not isinstance(items, list):
        detail = body.get("detail") or body.get("title") if isinstance(body, dict) else body
        errors.append(f"HTTP {answer.get('httpStatus')}: {detail or 'no rows in the answer'}")
    for item in items or []:
        if not isinstance(item, dict) or str(item.get("status", "")).lower() == "success":
            continue
        message = str(item.get("message") or "the Cloud gave no message")
        resource = item.get("resource")
        if isinstance(resource, dict) and resource.get("name"):
            refused[str(resource["name"]).lower()] = message
        else:
            errors.append(message)
    if errors:
        summary["error"] = " | ".join(errors)
    if answer.get("hint"):
        summary["hint"] = answer["hint"]
    return summary, refused


@mcp.tool(title="LP FIX sessions: change a session's parameters", annotations=_CLOUD_WRITE)
async def update_lp_session_parameters(
    lp_id: int,
    session_name: str,
    parameters: list[dict[str, Any]],
    allow_new: bool = False,
    dry_run: bool = False,
) -> str:
    """Change parameters of one LP (maker-side) FIX session.

    For example SenderCompID, TargetCompID, MarketDepth, ResetSequenceNumber. Endpoint: POST
    liquidity-provider/session/parameter/import, an Excel upload the tool builds.

    NOT LIVE UNTIL A RESTART: the LP keeps the change in its configuration, and its FIX
    session uses it from the LP's next start. restart_liquidity_provider applies it now -
    it interrupts the LP's quotes in every pool. This tool never restarts.

    Args:
        lp_id: the LP id (get_liquidity_providers: `id`).
        session_name: the session NAME, e.g. "YOURBOURSE-QUOTES" (get_fix_sessions_by_maker:
            `fixSessionName`) - not the SenderCompID.
        parameters: [{name, value[, type]}]. A parameter of the session keeps its type (a
            `type` given must be it). value: True / False for a Boolean, a whole number
            for an Integer, a number for a Double, text for a String.
        allow_new: True adds a parameter the session does not have - `type` (String,
            Boolean, Integer or Double) is then required. No API removes one; the Cloud
            portal does.
        dry_run: True returns the plan and sends nothing.

    Refused, nothing sent:
      - a session the LP does not have - the import would create one under that name;
      - any password: the tool never sends one, empty or not. A session password is
        changed on the Cloud portal;
      - STALE_ORDER_TIMEOUT and <symbol>_STALE_ORDER_TIMEOUT: set_lp_execution_timeouts
        sets them, and the pools and bridges with them;
      - a value the import refuses: empty, not of the type, a CompID over 64 characters.
    Only the parameters that change are uploaded; the others stay as they are.

    Returns {ok, updated[{name, changed: [from, to]}], failed[{name, message}], unchanged[],
    session, import{httpStatus, rowsSent[, error]}, note}: updated is read back from the
    session's export. The Cloud answers Success even for a row the LP did not take -
    failed lists it. Or {error, ...}: nothing was sent. Needs LiquidityProviderConfigure.
    """
    if not parameters:
        return json.dumps({"error": "parameters is empty - nothing to change."}, indent=2)
    wanted: list[dict[str, Any]] = []
    for index, raw in enumerate(parameters):
        try:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) \
                    or not raw["name"].strip():
                raise ValueError("name is missing")
            unknown = sorted(set(raw) - {"name", "value", "type"})
            if unknown:
                raise ValueError(f"unknown key(s) {unknown} - the keys are name, value, type")
            if "value" not in raw:
                raise ValueError("value is missing")
            name = raw["name"].strip()
            if "password" in name.lower() or str(raw.get("type") or "").strip().lower() == "password":
                raise ValueError("this tool does not change passwords - a session password "
                                 "is changed on the Cloud portal")
            if _is_timeout_parameter(name):
                raise ValueError("an execution timeout is set with set_lp_execution_timeouts, "
                                 "which also updates the pools and bridges the LP feeds")
        except ValueError as exc:
            return json.dumps({"error": f"parameters[{index}]: {exc}. Nothing was sent."},
                              indent=2)
        wanted.append({"name": name, "value": raw["value"], "type": raw.get("type")})
    twice = _names_twice([w["name"] for w in wanted])
    if twice:
        return json.dumps({"error": f"{twice} listed more than once (letter case aside). "
                                    "Nothing was sent."}, indent=2)

    sessions = [s.get("fixSessionName") for s in await _lp_fix_sessions(lp_id)]
    if not sessions:
        return json.dumps({"error": f"{lp_id} is not a liquidity provider of this client with "
                                    "a FIX session. Nothing was sent.",
                           "fix": "get_fix_sessions_by_maker lists the client's LPs (makerId) "
                                  "and their sessions"}, indent=2)
    session = next((s for s in sessions if str(s).lower() == session_name.strip().lower()), None)
    if session is None:
        return json.dumps({"error": f"LP {lp_id} has no session named {session_name!r}, and the "
                                    "import would create one under that name. Nothing was sent.",
                           "sessions": sessions}, indent=2)
    before = await _read_lp_session(lp_id, session)
    if not before:
        return json.dumps({"error": "the export of the session holds no parameter: the Cloud "
                                    "answers an empty sheet when it cannot read the session. "
                                    "Nothing was sent.",
                           "fix": "check the LP with get_liquidity_provider_statuses, and "
                                  "repeat"}, indent=2)

    plan: list[dict[str, Any]] = []
    unchanged: list[str] = []
    not_there: list[str] = []
    for w in wanted:
        held = before.get(w["name"].lower())
        try:
            if held is None:
                if not allow_new:
                    not_there.append(w["name"])
                    continue
                if w["type"] is None:
                    raise ValueError("a new parameter needs a type: String, Boolean, Integer "
                                     "or Double")
                kind = _session_type(w["type"])
            else:
                if held["type"].lower() == "password":
                    raise ValueError("this tool does not change passwords - a session "
                                     "password is changed on the Cloud portal")
                kind = _session_type(held["type"])
                if w["type"] is not None and _session_type(w["type"]) != kind:
                    raise ValueError(f"it is of type {kind}, and this tool does not change "
                                     "a parameter's type")
            value = _session_value(w["value"], kind, w["name"])
        except ValueError as exc:
            return json.dumps({"error": f"{w['name']}: {exc}. Nothing was sent."}, indent=2)
        if held is not None and _session_same(held["value"], value, kind):
            unchanged.append(held["name"])
            continue
        plan.append({"name": held["name"] if held else w["name"], "type": kind,
                     "from": held["value"] if held else None, "to": value})
    if not_there:
        return json.dumps({
            "error": "the session has no such parameters, and a parameter once added cannot "
                     "be removed through the API. Nothing was sent.",
            "notInSession": not_there,
            "fix": "check the names in export_lp_session_parameters; to add them, repeat with "
                   "allow_new=True and a type",
        }, indent=2)
    if dry_run:
        return json.dumps({"dryRun": True, "session": session,
                           "plan": [{"name": p["name"], "type": p["type"],
                                     "changed": [p["from"], p["to"]]} for p in plan],
                           "unchanged": unchanged, "note": "nothing was sent"}, indent=2)
    if not plan:
        return json.dumps({"ok": True, "updated": [], "unchanged": unchanged, "session": session,
                           "note": "the session already holds these values - nothing was "
                                   "sent"}, indent=2)

    import pathlib
    import tempfile

    import openpyxl

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "session_parameters.xlsx"
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Parameters"   # the import reads the first sheet, whatever its name
        sheet.append(list(_LP_SESSION_COLUMNS))
        for p in plan:
            sheet.append([p["name"], p["type"], p["to"]])
        _save_book(workbook, path)
        try:
            answer = await _post_file(_LP_SESSION_IMPORT, str(path),
                                      {"liquidityProviderId": lp_id, "sessionName": session},
                                      timeout=_LP_SESSION_IMPORT_TIMEOUT)
        except httpx.TransportError as exc:
            answer = {"httpStatus": None, "ok": False,
                      "error": f"no answer from the Cloud ({type(exc).__name__}) - the import "
                               "may still have been applied; read the session's export before "
                               "repeating it"}
    summary, refused = _session_import_answer(answer, len(plan))
    note = ("the LP keeps the change in its configuration: its FIX session uses it from the "
            "LP's next start (restart_liquidity_provider - it interrupts the LP's quotes in "
            "every pool it feeds). This tool did not restart it.")
    try:
        after = await _read_lp_session(lp_id, session)
    except (httpx.HTTPError, RuntimeError) as exc:
        return json.dumps({"ok": False, "session": session, "import": summary,
                           "readBack": f"the rows were sent, but the session could not be read "
                                       f"back ({exc}): read export_lp_session_parameters before "
                                       "repeating anything", "note": note}, indent=2)
    updated: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for p in plan:
        now = after.get(p["name"].lower())
        if now is not None and now["type"].lower() == p["type"].lower() \
                and _session_same(now["value"], p["to"], p["type"]):
            updated.append({"name": p["name"], "changed": [p["from"], p["to"]]})
        else:
            failed.append({"name": p["name"],
                           "message": refused.get(p["name"].lower()) or summary.get("error")
                           or "the session holds another value than was sent: the row was "
                              "not taken"})
    out: dict[str, Any] = {"ok": not failed, "updated": updated, "failed": failed,
                           "unchanged": unchanged, "session": session}
    planned = {p["name"].lower() for p in plan}
    others = sorted(after[k]["name"] if k in after else before[k]["name"]
                    for k in (set(before) | set(after)) - planned
                    if before.get(k) != after.get(k))
    if others:
        # Not rows of this call: another user of the client, or a defect to report.
        out["otherChanges"] = others
    out["import"] = summary
    out["note"] = note
    return json.dumps(out, indent=2)


@mcp.tool(title="LP FIX sessions: list the sessions of the liquidity providers",
          annotations=_READ_ONLY)
async def get_fix_sessions_by_maker(
    maker_ids: list[int] | None = None,
    fix_session_types: list[str] | None = None,
    include_deleted: bool = False,
    skip: int = 0,
    take: int = 100,
) -> str:
    """List the FIX sessions of the client's liquidity providers.

    Endpoint: POST fix-session/maker.

    The LPs themselves: get_liquidity_providers. On a Cloud older than 26.11.1 this is
    the way to them: `refs.makers[]` names every LP that has a session ({componentId,
    name, isDeleted}); an LP with no session yet is not listed. The rows are the Cloud's stored copy of
    the session list, not a read of the running LP. An empty list, or an LP missing
    from it: the PAT's role reaches only the LPs chosen for it - get_faq("empty_list").

    Args:
        maker_ids: LP ids to keep; omit for every LP. An empty list returns nothing.
        fix_session_types: "QuoteSession" and / or "TradeSession".
        include_deleted: also return deleted sessions and LPs (isDeleted true).
        skip, take: paging (take 1-1000).

    Returns {items[{makerId, connectorType, fixSessionType, fixSessionName,
    senderCompId, targetCompId, remoteHost, remotePort, isDeleted}], metaData{total,
    hasMore}, refs{makers[]}[, hint]}.
      - makerId = the LP id every liquidity-provider tool takes; fixSessionName = the
        session_name of export_lp_session_parameters.
      - No password and no connection state here: the state is
        get_liquidity_provider_statuses, the parameters export_lp_session_parameters.
      - hasMore is computed by the tool; the Cloud answers false with pages to come.
    """
    skip = max(skip, 0)
    body: dict[str, Any] = {
        "skip": skip,
        "take": max(1, min(take, 1000)),
        "includeDeleted": include_deleted,
    }
    if maker_ids is not None:
        body["makers"] = maker_ids
    if fix_session_types is not None:
        body["fixSessionTypes"] = fix_session_types
    result = _true_has_more(await _post("/api/v1/config/fix-session/maker", body), skip)
    if maker_ids != []:  # [] asks for nothing, and gets it
        _hint_if_empty(result, "empty_list", skip)
    return json.dumps(result, indent=2)


# ===========================================================================
# Matching Engine Pool Tools
#
# The list of matching engines with their pools works from Cloud v26.11.1:
# get_matching_engines, under Matching Engine Tools. It gives a pool {id, name} only - the
# id is the virtual pool's (VirtualStreamId), the liquidityPoolId below - and no
# baseStreamId, which every pool endpoint matches as well (a wrong one: 404 "Virtual
# liquidity pool not found"). The rest is reachable elsewhere:
#   - every id with the baseStreamId, also on an older Cloud: get_bridge_configuration(
#     shape="full", verbose=True, take=1) -> refs.liquidityPools[] {matchingEngineId,
#     baseStreamId, liquidityPoolId, name, symbols};
#   - symbols that can be added to a pool:
#     get_liquidity_pool_symbol_configuration(only_configured=False).
#
# The two writes below act on the running matching engine and LPs at once, and losing
# the last LP of a symbol cascades into the bridges and FIX servers that take it from
# the pool. Both tools read the pool before they write.
# ===========================================================================

_POOL_SYMBOLS = "/api/v1/config/matching-engine/liquidity-pool/symbol/configuration"
_POOL_WRITE_TIMEOUT = 300.0   # a batch of ~50 symbols takes over a minute
_POOL_APPLY_MAX = 100
_POOL_REMOVE_MAX = 20


def _pool_ref(matching_engine_id: int, liquidity_pool_id: int, base_stream_id: int) -> dict[str, int]:
    return {"matchingEngineId": matching_engine_id, "liquidityPoolId": liquidity_pool_id,
            "baseStreamId": base_stream_id}


def _is_id(value: Any) -> bool:
    """A positive whole number, as an int or as digits (refs carry maker ids as strings)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= 1
    return isinstance(value, str) and value.isdigit() and int(value) >= 1


def _row_makers(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The primary and secondary maker entries of a pool row."""
    return [m for key in ("primaryMakers", "secondaryMakers")
            for m in (row.get(key) or []) if isinstance(m, dict)]


def _fill_connector_names(result: Any) -> Any:
    """Copy the LP-side symbol names from refs.makerSymbols into the rows, in place.

    The query answers every maker entry of a row with connectorSymbolName "" and keeps
    the names in refs, one entry per maker and symbol of the page.
    """
    if not isinstance(result, dict):
        return result
    names = {(str(m.get("makerId")), m.get("coreSymbol")): m
             for m in (result.get("refs") or {}).get("makerSymbols") or []
             if isinstance(m, dict)}
    for row in result.get("items") or []:
        if not isinstance(row, dict):
            continue
        for maker in _row_makers(row):
            known = names.get((str(maker.get("makerId")), row.get("coreSymbol")))
            if known and not maker.get("connectorSymbolName"):
                maker["connectorSymbolName"] = known.get("connectorSymbolName") or ""
                maker["connectorSymbolNameSource"] = known.get("connectorSymbolNameSource")
    return result


async def _read_pool_rows(pool: dict[str, int]) -> dict[str, dict[str, Any]]:
    """Every symbol row of a pool by core symbol — the read before a pool write.

    Pages of 1 000 with onlyConfigured. Raises what the query raises: 404 for a matching
    engine or a pool that is not the client's.
    """
    rows: dict[str, dict[str, Any]] = {}
    skip = 0
    while True:
        page = await _post(_POOL_SYMBOLS + "/query", {
            "liquidityPool": pool, "onlyConfigured": True,
            "pagination": {"skip": skip, "take": 1000}})
        items = [r for r in (page.get("items") or []) if isinstance(r, dict)]
        for row in items:
            rows[str(row.get("coreSymbol"))] = row
        skip += len(items)
        if len(items) < 1000:
            return rows
        if skip > 9999:   # the API does not accept a larger skip
            raise RuntimeError("the pool holds more symbols than the API can page "
                               "(10 000) - it cannot be read in full; nothing was sent")


async def _pool_write(send, body: dict[str, Any]) -> Any:
    """Send a pool write with _post or _delete on a long timeout; no answer is a result.

    A batch takes minutes, and the Cloud goes on applying it after the caller has given
    up. A timeout, a dropped connection or a gateway error (502-504) is therefore
    returned with a warning not to repeat, instead of raised.
    """
    lost = ("the Cloud may still be applying this write - do NOT repeat it; read "
            "get_liquidity_pool_symbol_configuration to see what landed")
    try:
        return await send(_POOL_SYMBOLS, body, timeout=_POOL_WRITE_TIMEOUT)
    except httpx.TransportError as exc:
        return {"ok": False, "httpStatus": None,
                "error": f"no answer from the Cloud ({type(exc).__name__}): {lost}"}
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in (502, 503, 504):
            raise
        return {"ok": False, "httpStatus": exc.response.status_code,
                "error": f"the gateway answered {exc.response.status_code}: {lost}"}


def _pool_items(configurations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """The items of a pool write as the Cloud wants them, or ([], what is wrong).

    Each maker entry is rebuilt as {makerId, coreSymbol, connectorSymbolName}: the
    command requires all three, takes the symbol from the item anyway, and an empty
    connector name means "the name the LP already has for it, or the default one".
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, cfg in enumerate(configurations):
        symbol = cfg.get("coreSymbol") if isinstance(cfg, dict) else None
        if not isinstance(symbol, str) or not symbol:
            return [], f"item {index}: coreSymbol is missing."
        if symbol in seen:
            return [], f"item {index}: {symbol} is listed twice."
        seen.add(symbol)
        item = dict(cfg)
        for key in ("primaryMakers", "secondaryMakers"):
            makers = cfg.get(key)
            if makers is None:
                continue
            if not isinstance(makers, list) or any(
                    not isinstance(m, dict) or not _is_id(m.get("makerId")) for m in makers):
                return [], (f"item {index} ({symbol}): {key} must be a list of "
                            "{makerId, connectorSymbolName}.")
            item[key] = [{"makerId": int(m["makerId"]), "coreSymbol": symbol,
                          "connectorSymbolName": m.get("connectorSymbolName") or ""}
                         for m in makers]
        if not item.get("primaryMakers"):
            return [], (f"item {index} ({symbol}): primaryMakers is empty - the Cloud rejects "
                        "the whole request for it. To take a symbol out of the pool use "
                        "remove_liquidity_pool_symbol_configuration.")
        if len(item.get("secondaryMakers") or []) > 3:
            return [], f"item {index} ({symbol}): more than 3 secondaryMakers."
        items.append(item)
    return items, ""


def _pool_removals(items: list[dict[str, Any]],
                   current: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """What a pool write would take away from the symbols that are already in the pool:
    makers the new row does not list, and a failover it no longer has."""
    out: list[dict[str, Any]] = []
    for item in items:
        row = current.get(item["coreSymbol"])
        if not row:
            continue
        wanted = {int(m["makerId"]) for m in _row_makers(item)}
        gone = sorted({int(m["makerId"]) for m in _row_makers(row)
                       if _is_id(m.get("makerId"))} - wanted)
        failover = bool(row.get("secondaryMakers")) and not item.get("secondaryMakers")
        if gone or failover:
            entry: dict[str, Any] = {"coreSymbol": item["coreSymbol"], "makersRemoved": gone}
            if failover:
                entry["failoverRemoved"] = True
            out.append(entry)
    return out


@mcp.tool(title="Liquidity pools: read a pool's symbols and the LPs that feed them",
          annotations=_READ_ONLY)
async def get_liquidity_pool_symbol_configuration(
    matching_engine_id: int,
    liquidity_pool_id: int,
    base_stream_id: int = 1,
    core_symbol_search: str | None = None,
    skip: int = 0,
    take: int = 100,
    only_configured: bool = True,
    verbose: bool = False,
) -> str:
    """Read a virtual liquidity pool: its symbols and the LPs (makers) that feed each.

    POST matching-engine/liquidity-pool/symbol/configuration/query.

    Args:
        matching_engine_id, liquidity_pool_id, base_stream_id: the pool.
            get_matching_engines gives the first two (pool ids start at 1000); a 404 with
            base stream 1 means another one: all three are in get_bridge_configuration(
            shape="full", verbose=True, take=1) -> refs.liquidityPools[].
        core_symbol_search: part of a core symbol name (case-insensitive).
        only_configured: True (default) = the symbols that ARE in the pool. False =
            every core symbol of the client: the ones outside the pool come with empty
            primaryMakers and `total` is the client's symbol count — use it to see what
            can be added.
        skip, take: paging (take 1-1000).
        verbose: keep refs.makerSymbols — the LP-side name of every symbol of the page
            at every LP of the client, and where the name comes from. Large.

    Returns {items[{coreSymbol, coreSymbolDescription, primaryMakers[],
    secondaryMakers, failoverTimeoutSeconds, failbackDelaySeconds,
    failoverActiveHours}], metaData{total, hasMore}, refs{makers[],
    defaultFailoverTimeoutSeconds, defaultFailbackDelaySeconds, maxFailoverLimit}}.
      - primaryMakers: the LPs that quote the symbol. secondaryMakers: the failover
        LPs, with the three failover fields; null = no failover.
      - A maker entry is {makerId, coreSymbol, connectorSymbolName, ...}. The Cloud
        returns the LP-side name empty in the row; the tool fills it from refs, so a
        row can go back to apply_liquidity_pool_symbol_configuration as read.
      - refs.makers: the client's LPs — the only makers a row may name.
      - hasMore is computed by the tool; the Cloud always answers false.

    Errors: 404 "Matching engine not found" (also for another client's engine); 404
    "Virtual liquidity pool not found" (pool id or base_stream_id).
    """
    skip = max(skip, 0)
    body: dict[str, Any] = {
        "liquidityPool": _pool_ref(matching_engine_id, liquidity_pool_id, base_stream_id),
        "pagination": {"skip": skip, "take": max(1, min(take, 1000))},
        "onlyConfigured": only_configured,
    }
    if core_symbol_search:
        body["coreSymbolSearchTerm"] = core_symbol_search
    result = _fill_connector_names(_true_has_more(await _post(_POOL_SYMBOLS + "/query", body), skip))
    if not verbose and isinstance(result, dict) and isinstance(result.get("refs"), dict):
        result["refs"].pop("makerSymbols", None)
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity pools: set which LPs feed a pool's symbols", annotations=_CLOUD_WRITE)
async def apply_liquidity_pool_symbol_configuration(
    matching_engine_id: int,
    liquidity_pool_id: int,
    configurations: list[dict[str, Any]],
    base_stream_id: int = 1,
    allow_removals: bool = False,
) -> str:
    """Set which LPs feed a pool's symbols; see get_recipe("mt5_symbol_quotes").

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    ACTS ON THE RUNNING MATCHING ENGINE AND LPs AT ONCE — no save, no apply, no undo
    (POST matching-engine/liquidity-pool/symbol/configuration).

    Each item REPLACES the symbol's row:
      - a maker the symbol has and the item does not list is REMOVED from it;
      - no secondaryMakers = its failover is removed; omitted failover timeouts go
        back to the defaults, omitted failoverActiveHours are cleared.
    To add an LP, read the row (get_liquidity_pool_symbol_configuration), add the LP and
    send the row back. The tool reads the pool first and refuses a write that would
    remove a maker or a failover unless allow_removals=True.

    Item: {"coreSymbol": "EURUSD", "primaryMakers": [{"makerId": 1001,
    "connectorSymbolName": "EUR/USD"}], "secondaryMakers": [...],
    "failoverTimeoutSeconds": 15, "failbackDelaySeconds": 60}
      - primaryMakers must not be empty. To take a symbol out of the pool use
        remove_liquidity_pool_symbol_configuration.
      - connectorSymbolName (the LP-side name) counts only when the LP gets the symbol
        for the first time; "" = the default name. Later it is ignored.
      - A symbol new to the pool is added, and a running LP requests its market data
        at once.
      - secondaryMakers: up to 3, and required when a failover field is given.

    Not atomic: items are applied one by one, each answered Success or Failed. Up to
    100 items a call; a batch can take minutes. httpStatus null or 502-504 = no answer, and the Cloud may still be
    applying it: do NOT repeat, read the pool.

    Args:
        matching_engine_id, liquidity_pool_id, base_stream_id: the pool, as in
            get_liquidity_pool_symbol_configuration.
        configurations: the items.
        allow_removals: True sends a write that removes makers or a failover.

    Returns {items[{resource, status, message}], metaData{total, success, failed}}, or
    {error, wouldRemove[{coreSymbol, makersRemoved[, failoverRemoved]}]} — nothing sent.
    """
    if not configurations:
        return json.dumps({"error": "configurations is empty - nothing to send."}, indent=2)
    if len(configurations) > _POOL_APPLY_MAX:
        return json.dumps({
            "error": f"{len(configurations)} items in one call; the limit is "
                     f"{_POOL_APPLY_MAX}. Nothing was sent.",
            "fix": "send the symbols in batches, one after another - the Cloud applies "
                   "one configuration change at a time",
        }, indent=2)
    items, problem = _pool_items(configurations)
    if problem:
        return json.dumps({"error": f"{problem} Nothing was sent."}, indent=2)
    pool = _pool_ref(matching_engine_id, liquidity_pool_id, base_stream_id)
    if not allow_removals:
        removals = _pool_removals(items, await _read_pool_rows(pool))
        if removals:
            return json.dumps({
                "error": "this write would remove makers or a failover from symbols that "
                         "are in the pool - an item replaces the symbol's row. Nothing "
                         "was sent.",
                "wouldRemove": removals,
                "fix": "to keep them, list every maker the symbol should have (read the "
                       "row with get_liquidity_pool_symbol_configuration); to remove "
                       "them on purpose, repeat with allow_removals=True",
            }, indent=2)
    result = await _pool_write(_post, {"liquidityPool": pool, "items": items})
    return json.dumps(result, indent=2)


@mcp.tool(title="Liquidity pools: take symbols out of a pool", annotations=_CLOUD_WRITE)
async def remove_liquidity_pool_symbol_configuration(
    matching_engine_id: int,
    liquidity_pool_id: int,
    core_symbols: list[str],
    base_stream_id: int = 1,
    allow_cascade: bool = False,
) -> str:
    """Take symbols out of a virtual liquidity pool.

    ASK FIRST: show the user what changes, and call only after their explicit yes.

    ACTS AT ONCE AND CASCADES (DELETE matching-engine/liquidity-pool/symbol/
    configuration). For each symbol the Cloud removes every LP from it, then the symbol
    from the pool. When the last LP goes, whatever takes the symbol from this pool
    loses it:
      - an MT4 bridge / MT5 gateway whose primary pool for the symbol is this one loses
        the pool AND EVERY per-symbol setting (markups, spreads, ...) — on the running
        bridge, not as a staged edit. Quotes and trading on the symbol stop.
      - a FIX server loses the symbol in its session sets.
    Putting the symbol back restores none of it. Note the bridge's settings for these
    symbols first (get_bridge_configuration). To CHANGE a symbol's LPs do not remove
    it: send the new maker list with apply_liquidity_pool_symbol_configuration.
    The LP may keep the symbol in its own catalogue (get_liquidity_provider_symbols)
    and go on requesting it — the API cannot take it out of there.

    The tool reads before it deletes:
      - only symbols that are in the pool are sent. The Cloud answers Success for a
        name that is not there, so a typo would read as done; they come back in
        `notInPool`.
      - if get_symbol_usage shows a bridge or gateway using one of them, the tool
        refuses unless allow_cascade=True. A FIX server's use is not visible to it.

    Args:
        matching_engine_id, liquidity_pool_id, base_stream_id: the pool, as in
            get_liquidity_pool_symbol_configuration.
        core_symbols: exact core symbol names, up to 20 a call.
        allow_cascade: True deletes although a bridge uses a symbol.

    Returns {items[{resource, status, message}], metaData{total, success,
    failed}[, notInPool]}, or {error, usedBy{symbol: [bridges]}} — nothing sent.
    httpStatus null or 502-504 = no answer, and the Cloud may still be removing: do NOT
    repeat, read the pool.
    """
    names = list(dict.fromkeys(str(s) for s in core_symbols or []))
    if not names:
        return json.dumps({"error": "core_symbols is empty - nothing to remove."}, indent=2)
    if len(names) > _POOL_REMOVE_MAX:
        return json.dumps({
            "error": f"{len(names)} symbols in one call; the limit is {_POOL_REMOVE_MAX}. "
                     "Nothing was sent.",
            "fix": "remove them in batches, one after another",
        }, indent=2)
    pool = _pool_ref(matching_engine_id, liquidity_pool_id, base_stream_id)
    current = await _read_pool_rows(pool)
    in_pool = [s for s in names if s in current]
    not_in_pool = [s for s in names if s not in current]
    if not in_pool:
        return json.dumps({
            "items": [], "metaData": {"total": 0, "success": 0, "failed": 0},
            "notInPool": not_in_pool,
            "note": "none of these symbols is in the pool (names are exact) - nothing "
                    "was sent",
        }, indent=2)
    if not allow_cascade:
        usage = await _post("/api/v1/config/symbol/usage", {"symbols": in_pool})
        used_by: dict[str, list[str]] = {}
        for row in (usage.get("items") or []) if isinstance(usage, dict) else []:
            if isinstance(row, dict) and row.get("type") == "MTBridge":
                used_by.setdefault(str(row.get("symbolName")), []).append(
                    str(row.get("componentName")))
        if used_by:
            return json.dumps({
                "error": "a bridge or gateway uses these symbols. If this pool is its "
                         "primary pool for a symbol, the removal strips the pool and every "
                         "per-symbol setting from the running bridge. Nothing was sent.",
                "usedBy": used_by,
                "fix": "note the bridge's settings for these symbols first "
                       "(get_bridge_configuration), then repeat with allow_cascade=True; "
                       "to change the LPs of a symbol use "
                       "apply_liquidity_pool_symbol_configuration instead",
            }, indent=2)
    result = await _pool_write(_delete, {"liquidityPool": pool, "items": in_pool})
    if not_in_pool and isinstance(result, dict):
        result["notInPool"] = not_in_pool
    return json.dumps(result, indent=2)


# ===========================================================================
# Liquidity Finder Tools
#
# The catalogue of LPs a broker could sign up with (commercial terms, contacts) — not
# the client's own LPs. The two queries have no text search: `makers` (catalogue ids)
# and, for symbols, `makerSymbols` (exact names) are the only filters, and an unknown
# field is ignored without an error.
# ===========================================================================

_FINDER = "/api/v1/config/liquidity-finder"


@mcp.tool(title="Liquidity Finder: list the catalogue's LPs", annotations=_READ_ONLY)
async def find_liquidity_providers(
    search_term: str | None = None,
    skip: int = 0,
    take: int = 50,
    maker_ids: list[int] | None = None,
) -> str:
    """List the LPs of the Liquidity Finder catalogue.

    Endpoint: POST liquidity-finder/search.

    The catalogue is the marketplace of LPs a broker could sign up with: commercial
    terms and contacts. It is NOT the list of LPs configured for this client — that is
    get_liquidity_providers — and its `makerId` is a catalogue id, not an LP
    component id. The catalogue can be empty.

    Args:
        search_term: part of an LP name (case-insensitive). The API has no name filter:
            the tool reads the whole catalogue and filters it.
        maker_ids: catalogue ids to keep (the API's own filter).
        skip, take: paging (take 1-1000).

    Returns {items[{makerId, name, liquidityProviderTier, instrumentTypes, locations,
    connectorType, minDeposit, minDepositCurrency, monthlyMinFee, setupFee,
    regulationJurisdiction, contactEmail, contactPhoneNumber, isPremium, ...}],
    metaData{total, hasMore[, totalCapped]}}. Without search_term the paging is the
    Cloud's and metaData reads as in search_symbols.
    """
    take = max(1, min(take, 1000))
    skip = max(skip, 0)
    body: dict[str, Any] = {}
    if maker_ids is not None:
        body["makers"] = maker_ids
    if not search_term:
        refused = _beyond_cap(skip, take)
        if refused:
            return refused
        result = await _post(_FINDER + "/search", dict(body, skip=skip, take=take))
        return json.dumps(_capped_page(result, skip, take), indent=2)
    rows: list[Any] = []
    while True:
        page = await _post(_FINDER + "/search", dict(body, skip=len(rows), take=1000))
        items = page.get("items") or [] if isinstance(page, dict) else []
        rows.extend(items)
        if len(items) < 1000 or len(rows) > 9999:
            break
    needle = search_term.lower()
    found = [r for r in rows if isinstance(r, dict) and needle in str(r.get("name", "")).lower()]
    shown = found[skip:skip + take]
    return json.dumps({"items": shown,
                       "metaData": {"total": len(found), "hasMore": skip + len(shown) < len(found)}},
                      indent=2)


@mcp.tool(title="Liquidity Finder: find the LPs that offer a symbol", annotations=_READ_ONLY)
async def find_lp_by_symbol(
    core_symbol_search: str | list[str],
    skip: int = 0,
    take: int = 50,
    maker_ids: list[int] | None = None,
) -> str:
    """Find the Liquidity Finder LPs that offer a symbol.

    Endpoint: POST liquidity-finder/symbols.

    Searches the marketplace catalogue (see find_liquidity_providers), not the LPs
    configured for this client: for those use get_liquidity_provider_symbols.

    Args:
        core_symbol_search: the symbol AS THE LP NAMES IT — an EXACT match, case-
            insensitive: "EURUSD" does not find "EUR/USD", and "EUR" finds nothing.
            Give one name or a list of spellings to try at once.
        maker_ids: catalogue ids to keep.
        skip, take: paging (take 1-1000).

    Returns {items[{makerSymbolId, makerId, symbol, type, currency, spread, tob,
    leverage, commissionMin, commissionMax, commissionAverage, swapLong, swapShort,
    orderSizeMin, orderSizeMax, orderSizeStep, rejectionRate, decimalPlaces, location,
    ...}], metaData{total, hasMore[, totalCapped]}, refs{makers[]}} — refs.makers
    describes the LPs of the rows. metaData reads as in search_symbols.
    """
    take = max(1, min(take, 1000))
    skip = max(skip, 0)
    refused = _beyond_cap(skip, take)
    if refused:
        return refused
    names = [core_symbol_search] if isinstance(core_symbol_search, str) else list(core_symbol_search)
    body: dict[str, Any] = {"makerSymbols": names, "skip": skip, "take": take}
    if maker_ids is not None:
        body["makers"] = maker_ids
    result = await _post(_FINDER + "/symbols", body)
    return json.dumps(_capped_page(result, skip, take), indent=2)


# ===========================================================================
# Additional Report Tools
# ===========================================================================

@mcp.tool(title="Reports: top of book per symbol from the latest LP ticks", annotations=_READ_ONLY)
async def get_maker_ticks_aggregated(
    liquidity_provider_ids: list[int] | None = None,
    symbols: list[str] | None = None,
    per_lp: bool = False,
    skip: int = 0,
    take: int = 50,
) -> str:
    """Top of book per symbol: the newest LP tick stored within the last hour.

    Not live: the Cloud stores ticks in batches (about every 30 s), so a row can be that
    old - read `bidTimestamp`. There is no time window to choose - the Cloud always reads
    the last hour (the old `minutes_back` argument was never applied and is gone). No row
    for a symbol = no LP asked for has quoted it for an hour, e.g. on a weekend.

    A row whose bestBid is above its bestAsk (spread < 0) is listed in `crossed`. With
    per_lp=True the row is one stored tick, so the LP's own book was crossed at that
    moment - an LP feed that merges two price ladders does this; the report is not at
    fault. get_fix_messages for that LP over that whole second shows the snapshot. With
    per_lp=False the bid and the ask may come from different LPs.

    Args:
        liquidity_provider_ids: LP ids (sent as `makers`). Omitted = every LP of the client.
            An id that is not this client's is dropped without an error: no rows.
        symbols: core symbols (e.g. ["XAUUSD"]). Omitted = every symbol.
        per_lp: False (default) = one row per symbol, the best bid and the best ask across
            the LPs asked for; `bidMakerId` / `askMakerId` say whose they are. True = one
            row per symbol per LP - use it, with one LP id, to check that this LP is quoting.
        skip, take: page (take max 1000).

    Returns {items[{coreSymbol, bestBid, bidMakerId, bidTimestamp, bidQuantity, bestAsk,
    askMakerId, askTimestamp, askQuantity, spread, decimalPlaces}], metaData{total, hasMore},
    refs{makers}, crossed?[{coreSymbol, bidMakerId, askMakerId}], warning?}.
    """
    filt = _report_filter(makers=liquidity_provider_ids or None, symbols=symbols or None,
                          view="MakerCoreSymbol" if per_lp else None)
    body = {"filter": filt, "pagination": {"skip": skip, "take": min(take, 1000)}}
    result = await _post("/api/v1/report/ticks/maker/aggregated", body, timeout=_REPORT_TIMEOUT)
    _report_page(result, skip, _CAP_EXECUTION)
    items = result.get("items") if isinstance(result, dict) else None
    crossed = [{k: r.get(k) for k in ("coreSymbol", "bidMakerId", "askMakerId")}
               for r in items or [] if isinstance(r, dict)
               and isinstance(r.get("bestBid"), (int, float))
               and isinstance(r.get("bestAsk"), (int, float)) and r["bestBid"] > r["bestAsk"]]
    if crossed:
        result["crossed"] = crossed
        result["warning"] = (
            "bestBid is above bestAsk in the rows listed in `crossed`. With per_lp=True that is "
            "the LP's own top of book at bidTimestamp, as stored - not a fault of this report; "
            "check the LP's snapshots with get_fix_messages over that whole second. With "
            "per_lp=False the bid and the ask may be different LPs'.")
    return json.dumps(result, indent=2)


# ===========================================================================
# Access Tools (personal access tokens)
# ===========================================================================

_PAT_PATH = "/api/v1/config/access/pat"


@_permission_test_tool(title="Access: issue a personal access token into a file",
                       annotations=_CLOUD_WRITE)
async def create_personal_access_token(
    name: str,
    role_ids: list[int],
    expires: str,
    save_to: str,
    overwrite: bool = False,
) -> str:
    """Issue a PAT into a local file; the token NEVER APPEARS IN THE RESULT.

    The token is for the PAT's own user, with the given roles (POST access/pat). It needs
    a PAT that still works; how a user issues one on the portal, and where it goes:
    get_faq("new_pat").

    For permission tests: a token whose role lacks a permission proves the Cloud refuses
    it. Install it as YB_CLOUD_PAT_TOKEN_LP / _ME in the client's env block (not through
    the chat), reconnect, and call the tools with as_role="lp" / "me".

    Args:
        name: the token's name, 1-256 characters.
        role_ids: role ids of the PAT's client, e.g. [42]. No API lists or creates
            roles: the id ends the address of the role's page in the Cloud portal,
            /account/role/edit/<id> (login email > Role management, Manage > Modify).
        expires: expiry date, ISO, e.g. "2026-10-14" (a date-time is also accepted).
            Keep it short: there is no revoke tool (DELETE access/pat is not wrapped).
        save_to: local path, required; its folder must exist. Gets {name, roles,
            expires, token}. Do not read the file back into the chat.

    Returns {created, name, roles, expires, tokenSavedTo, exp, patId}: exp and patId
    are read from the new JWT's claims, never the token. A refusal is returned, not
    raised: {httpStatus, body, hint?} - 400 names the field, 403 the permission.
    Nothing is sent when save_to is missing or its folder does not exist.
    """
    save_to = _local_path(save_to)
    if not save_to:
        return json.dumps({"error": "save_to is required: the token goes to a local file, "
                                    "never into the result. Nothing was sent."}, indent=2)
    folder = os.path.dirname(os.path.abspath(save_to))
    if not os.path.isdir(folder):
        return json.dumps({"error": f"The folder of save_to does not exist: {folder}. "
                                    "Nothing was sent."}, indent=2)
    if os.path.isdir(save_to):
        return json.dumps({"error": f"save_to is a folder, not a file: {save_to}. "
                                    "Nothing was sent."}, indent=2)
    _check_target(save_to, overwrite)
    body = {"name": name, "roles": list(role_ids), "expires": expires}
    res = await _post_status(_PAT_PATH, body)
    token = (res.get("body") or {}).get("token") if isinstance(res.get("body"), dict) else None
    if not res["ok"] or not token:
        if token:  # never return a token, even on an odd answer
            res["body"] = {**res["body"], "token": "***"}
        return json.dumps({"created": False, **res}, indent=2)
    try:
        _write_secret_json(save_to, {"name": name, "roles": list(role_ids),
                                     "expires": expires, "token": token}, indent=None)
    except OSError as exc:
        return json.dumps({"created": True, "name": name, "tokenSavedTo": None,
                           "saveError": f"could not write {save_to}: {exc}. The token exists in "
                                        "the Cloud and cannot be shown again: revoke it on the "
                                        "portal (Personal access tokens) and issue another"},
                          indent=2)
    exp = _pat_exp(token)
    pat_id = None
    try:
        payload = token.split(".")[1]
        pat_id = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("PatId")
    except Exception:  # noqa: BLE001 - a non-JWT token still gets saved
        pass
    return json.dumps({"created": True, "name": name, "roles": list(role_ids),
                       "expires": expires, "tokenSavedTo": save_to,
                       "exp": _utc(exp) if exp else None, "patId": pat_id}, indent=2)


# ===========================================================================
# API Discovery Tools
# ===========================================================================

# Where a build serves both, /api/v2.0/*.json and /api/v1.0/*.json are the same document
# (only `info.title` differs) and list the v1 and the v2 paths alike. An older build has no
# v2.0 reporting document, so v1.0 is the fallback.
_SPEC_PATHS = {
    "config": ("/api/v2.0/configuration.json", "/api/v1.0/configuration.json"),
    "report": ("/api/v2.0/reporting.json", "/api/v1.0/reporting.json"),
}
# The API paths each document describes (the snapshots of tests/spec/ cover the same).
_SPEC_PREFIXES = {
    "config": ("/api/v1/config/", "/api/v2/config/"),
    "report": ("/api/v1/report/",),
}
# Routes a tool calls that work although the Cloud's spec does not list them: for these the
# spec's silence says nothing, and the error classifier probes the token instead. Empty: the
# spec lists every route the tools call.
_SPEC_UNLISTED: set[tuple[str, str]] = set()
# A spec is about 2 MB and both tools are called in bursts, so it is kept for five minutes.
_SPEC_TTL = 300.0
_spec_cache: dict[str, tuple[float, dict[str, Any], str]] = {}

# The spec marks an unfinished operation with "(BETA)" in its summary. On builds up to
# 26.10 every such operation is a stub that answers 501 Not Implemented.
_BETA_NOTE = ("an operation marked beta is declared in the spec but not implemented: the Cloud "
              "answers 501 Not Implemented to it. Do not plan on it.")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


async def _get_spec(spec: str) -> tuple[dict[str, Any], str]:
    """(document, path it was read from) for `spec` ("config" / "report"), cached for _SPEC_TTL.

    Read without the PAT: the documents are public. Tries the paths of _SPEC_PATHS in
    order: a 404 or an answer that is not an OpenAPI document (a login or error page) moves
    on to the next. Raises RuntimeError naming every URL tried when none works; any other
    HTTP error comes through as _get_json raises it.
    """
    hit = _spec_cache.get(spec)
    if hit and time.monotonic() - hit[0] < _SPEC_TTL:
        return hit[1], hit[2]
    for path in _SPEC_PATHS[spec]:
        try:
            doc = await _get_json(path, auth=False)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            continue
        except ValueError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("paths"), dict):
            _spec_cache[spec] = (time.monotonic(), doc, path)
            return doc, path
    tried = ", ".join(f"{BASE_URL}{path}" for path in _SPEC_PATHS[spec])
    raise RuntimeError(f"no OpenAPI document at {tried} - check YB_CLOUD_BASE_URL")


def _spec_of(path: str) -> str | None:
    """The document ("config" / "report") that describes an API path, or None."""
    return next((spec for spec, prefixes in _SPEC_PREFIXES.items()
                 if path.lower().startswith(prefixes)), None)


@functools.lru_cache(maxsize=1024)
def _template_re(template: str) -> re.Pattern[str]:
    """A spec path template as a pattern: `{id}` is one segment; case and a trailing slash
    are ignored, as the Cloud's routing ignores them."""
    escaped = re.escape(template.rstrip("/").lower())
    return re.compile(re.sub(r"\\\{[^}]*\\\}", "[^/]+", escaped) + "/?")


async def _route_listed(method: str, path: str) -> bool:
    """Whether this Cloud's own API spec lists `method path` - a path with ids matched
    against the spec's templates, in the document that describes the path. Raises when the
    path is in no document or the spec cannot be read."""
    spec = _spec_of(path)
    if spec is None:
        raise ValueError(f"no API document describes {path}")
    doc, _ = await _get_spec(spec)
    wanted = path.lower()
    return any(isinstance(ops, dict) and method.lower() in ops
               and _template_re(template).fullmatch(wanted)
               for template, ops in doc["paths"].items())


def _op_text(op: dict[str, Any]) -> dict[str, Any]:
    """What an operation's summary and description say, as plain fields.

    The description carries the permission the operation needs and, for a report, its row
    cap, as HTML: "... <br> <b>Permissions:</b> Client.X <b>OR</b> Client.Y <br> <b>Max
    records:</b> 1,000". Returns {summary, description?, permissions?, maxRecords?, beta?}.
    """
    summary = str(op.get("summary") or "")
    plain = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", str(op.get("description") or ""))).strip()
    out: dict[str, Any] = {"summary": summary or plain}
    if plain and plain != summary:
        out["description"] = plain
    match = re.search(r"Permissions:\s*(.+?)\s*(?:Max records:|$)", plain)
    if match:
        out["permissions"] = match.group(1)
    match = re.search(r"Max records:\s*([\d,]+)", plain)
    if match:
        out["maxRecords"] = int(match.group(1).replace(",", ""))
    if "(beta)" in summary.lower() or any("beta" in str(tag).lower() for tag in op.get("tags") or []):
        out["beta"] = True
    return out


def _one_content_type(node: Any) -> Any:
    """Drop the text/json, application/*+json and text/plain copies of a schema: the spec
    repeats each request and response body under three content types."""
    if isinstance(node, dict):
        content = node.get("content")
        if isinstance(content, dict) and "application/json" in content:
            node = {**node, "content": {"application/json": content["application/json"]}}
        return {k: _one_content_type(v) for k, v in node.items()}
    return node


@mcp.tool(title="Cloud API: search the endpoints", annotations=_READ_ONLY)
async def search_api_endpoints(
    query: str = "",
    spec: str = "config",
    limit: int = 60,
) -> str:
    """Search the Cloud's own OpenAPI spec for endpoints matching a keyword.

    The Cloud publishes machine-readable specs listing every operation it exposes.
    Use this to answer "is there an API for X?" from the server's own description
    rather than from memory — and to find endpoints this MCP server does not wrap yet.

    Args:
        query: case-insensitive substring matched against the path, HTTP method,
            summary, description, tags and operationId. Empty string returns everything
            (use `limit`). Space-separated words are AND-ed, so "floating symbol"
            finds paths mentioning both.
        spec: which spec to read — "config" (/api/v2.0/configuration.json, the
            configuration API) or "report" (/api/v2.0/reporting.json). A build without
            the v2.0 document is read from /api/v1.0/...; `specUrl` says which was read.
        limit: max endpoints returned.

    Returns {spec, specUrl, totalEndpoints, matched, returned, truncated, endpoints[],
    betaNote?}; each entry is {method, path, summary, tags, operationId, permissions?,
    maxRecords?, beta?, deprecated?}. truncated = more matched than `limit` returned.

    Gotchas:
    - `beta: true` = the spec marks the operation "(BETA)": it is a stub, the Cloud answers
      501 to it (creating matching engines and pools, POST / DELETE symbol; before Cloud
      26.11.1 the list of matching engines too).
    - A path listed here is documented, not necessarily allowed for the PAT in use - a
      403 at call time is still possible; `permissions` names what it needs.
    - The spec is cached for five minutes.
    """
    if spec not in _SPEC_PATHS:
        return json.dumps(
            {"error": f"unknown spec '{spec}'", "valid": sorted(_SPEC_PATHS)}, indent=2
        )

    doc, spec_path = await _get_spec(spec)
    terms = [t for t in query.lower().split() if t]
    endpoints: list[dict[str, Any]] = []
    total = 0
    for path, methods in doc["paths"].items():
        if not isinstance(methods, dict):
            continue
        for method, op in methods.items():
            if not isinstance(op, dict):
                continue
            total += 1
            text = _op_text(op)
            entry: dict[str, Any] = {
                "method": method.upper(),
                "path": path,
                "summary": text["summary"],
                "tags": op.get("tags", []),
                "operationId": op.get("operationId", ""),
            }
            entry.update({k: text[k] for k in ("permissions", "maxRecords", "beta") if k in text})
            if op.get("deprecated"):
                entry["deprecated"] = True
            haystack = " ".join([
                entry["path"], entry["method"], str(entry["summary"]),
                str(text.get("description", "")), " ".join(map(str, entry["tags"])),
                str(entry["operationId"]),
            ]).lower()
            if all(t in haystack for t in terms):
                endpoints.append(entry)

    endpoints.sort(key=lambda e: (e["path"], e["method"]))
    shown = endpoints[:max(limit, 0)]
    out: dict[str, Any] = {
        "spec": spec,
        "specUrl": f"{BASE_URL}{spec_path}",
        "totalEndpoints": total,
        "matched": len(endpoints),
        "returned": len(shown),
        "truncated": len(shown) < len(endpoints),
        "endpoints": shown,
    }
    if any(e.get("beta") for e in shown):
        out["betaNote"] = _BETA_NOTE
    return json.dumps(out, indent=2)


@mcp.tool(title="Cloud API: read an endpoint's request and response schema", annotations=_READ_ONLY)
async def get_api_endpoint_schema(
    path: str,
    method: str = "post",
    spec: str = "config",
    depth: int = 1,
    request_only: bool = False,
) -> str:
    """Read one endpoint's request/response schema from the Cloud's OpenAPI spec.

    Follow-up to search_api_endpoints: once you know a path exists, this tells you
    what body to send, with the $ref schemas it uses inlined under "schemas".

    Args:
        path: exact path from search_api_endpoints, e.g.
            "/api/v1/config/floating-leverage/import"
        method: HTTP method (get/post/put/delete)
        spec: "config" or "report"
        depth: how many levels of $ref to follow (1-5). A query that wraps another
            (allOf -> "...BaseQuery" -> filter model) needs 2-3 before its field
            names appear; `unresolvedRefs` lists what a deeper call would add.
        request_only: drop `responses` and the schemas only they use — the error
            ProblemDetails blocks repeat on every endpoint.

    Returns {path, method, summary, description?, permissions?, maxRecords?, beta?, betaNote?,
    deprecated?, tags, parameters, requestBody, responses?, schemas, unresolvedRefs?}.

    Gotchas:
    - `beta: true` = a stub: the Cloud answers 501 to it, whatever the schema says.
    - The Cloud ignores a request field the schema does not name - no error. Take every
      field name from here, not from a neighbouring endpoint.
    - `maxRecords` is the most rows the report serves for one window, over all pages.
    """
    if spec not in _SPEC_PATHS:
        return json.dumps(
            {"error": f"unknown spec '{spec}'", "valid": sorted(_SPEC_PATHS)}, indent=2
        )

    doc, _ = await _get_spec(spec)
    at_path = doc["paths"].get(path)
    at_path = at_path if isinstance(at_path, dict) else {}
    op = at_path.get(method.lower())
    if not isinstance(op, dict):
        return json.dumps({
            "error": f"no {method.upper()} operation at {path}",
            "methodsAtThisPath": sorted(k for k, v in at_path.items() if isinstance(v, dict)),
            "hint": "run search_api_endpoints to get the exact path",
        }, indent=2)
    op = _one_content_type(op)

    # Collect $ref names mentioned anywhere in this operation, then inline them.
    refs: set[str] = set()

    def _collect(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "$ref" and isinstance(v, str):
                    refs.add(v.rsplit("/", 1)[-1])
                else:
                    _collect(v)
        elif isinstance(node, list):
            for x in node:
                _collect(x)

    _collect({k: v for k, v in op.items() if not (request_only and k == "responses")})
    components = doc.get("components", {}).get("schemas", {}) or {}
    schemas: dict[str, Any] = {}
    for _ in range(max(1, min(depth, 5))):
        new = sorted(n for n in refs if n in components and n not in schemas)
        if not new:
            break
        for name in new:
            schemas[name] = components[name]
            _collect(components[name])

    text = _op_text(op)
    out: dict[str, Any] = {"path": path, "method": method.upper(), **text}
    if text.get("beta"):
        out["betaNote"] = _BETA_NOTE
    if op.get("deprecated"):
        out["deprecated"] = True
    out.update(tags=op.get("tags", []), parameters=op.get("parameters", []),
               requestBody=op.get("requestBody", {}))
    if not request_only:
        out["responses"] = op.get("responses", {})
    out["schemas"] = schemas
    unresolved = sorted(n for n in refs if n in components and n not in schemas)
    if unresolved:
        out["unresolvedRefs"] = unresolved
    return json.dumps(out, indent=2)


# ===========================================================================
# Entry point
# ===========================================================================

if __name__ == "__main__":
    mcp.run(transport="stdio")
