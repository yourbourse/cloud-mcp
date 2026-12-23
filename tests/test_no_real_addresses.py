"""No real address and no internal reference in a tracked file: the repository is public.

The Cloud's address and a stand's address are settings - the MCP client's `env` block or
`.env` - never literals. A doc writes a placeholder such as `https://<your-cloud-host>`.
"""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# A host of ours: one or more labels in front of the domain. A placeholder in angle
# brackets (`<stand>.yourbourse.com`) is not one.
HOST = re.compile(r"(?<![<\w.-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.yourbourse\.(?:com|cloud|tech)\b",
                  re.IGNORECASE)
IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# Dotted numbers that are not a stand's address.
NOT_ADDRESSES = {
    "10.0.0.1",    # the neutral address tests use
    "127.0.0.1",   # loopback
    "0.0.0.0",     # any interface
    "5.26.8.112",  # an MT5 build number
    "10.0.0.999",  # no address at all (999 > 255): test_address.py checks it is refused
}


# What only the team can follow: a ticket, a gap or backlog number, a pull request of another
# repository, a commit, an internal document.
INTERNAL = re.compile(r"\b(?:BDV|GAP|BL)-\d+|\bTEST-\d{3}\b|\bPR #\d+|\bcommit [0-9a-f]{7,40}\b|"
                      r"\bHANDOFF\b|\bAGENT-(?:PLAYBOOK|LOG)\b|\bTOOL-FAILURES\b|docs/internal|"
                      r"\bQA[1-9]\b|\bper the PR\b")
# Tests that hold the patterns and samples of what may not reach a customer.
GUARDS = {"tests/test_gate.py", "tests/test_recipes.py", "tests/test_no_real_addresses.py"}


def _tracked_text_files() -> list[Path]:
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True,
                                check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout")
    files = []
    for name in listed.decode().split("\0"):
        path = ROOT / name
        if name and path.is_file() and b"\0" not in path.read_bytes()[:8192]:
            files.append(path)
    return files


def _hits(pattern: re.Pattern[str], allowed: set[str] = frozenset()) -> list[str]:
    found = []
    for path in _tracked_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for number, line in enumerate(text.splitlines(), 1):
            found += [f"{path.relative_to(ROOT).as_posix()}:{number}: {m}"
                      for m in pattern.findall(line) if m not in allowed]
    return found


def test_no_host_of_ours_in_a_tracked_file():
    assert _hits(HOST) == [], "a host is a setting - write a placeholder such as <your-cloud-host>"


def test_no_ip_address_in_a_tracked_file():
    assert _hits(IPV4, NOT_ADDRESSES) == [], "an address is a setting - write a placeholder"


def test_no_internal_reference_in_a_tracked_file():
    assert [hit for hit in _hits(INTERNAL) if hit.split(":")[0] not in GUARDS] == []


@pytest.mark.parametrize("sample", ["BDV-1234", "see GAP-1", "TEST-123", "cloud PR #12",
                                    "commit 0123abc", "per the PR it stays", "HANDOFF section 1",
                                    "seen on QA4"])
def test_the_internal_pattern_catches_a_reference(sample):
    assert INTERNAL.search(sample)


# Built from parts, so that this file holds no host itself.
_OURS = "yourbourse" + "."


@pytest.mark.parametrize("sample", [f"qa9.cloud.{_OURS}com", f"`https://web.{_OURS}com/x`",
                                    f"api.{_OURS}tech"])
def test_the_host_pattern_catches_a_host(sample):
    assert HOST.search(sample)


@pytest.mark.parametrize("sample", ["https://<your-cloud-host>", "<stand>.cloud.yourbourse.com",
                                    r"yourbourse\.(?:com|cloud|tech)", "someone@yourbourse.com"])
def test_the_host_pattern_leaves_placeholders_alone(sample):
    assert not HOST.search(sample)
