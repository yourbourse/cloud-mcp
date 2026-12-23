"""The first line of every tool description: what a client that defers its tools shows.

Claude Desktop's chat passes the model no server instructions and, until the model loads
a tool, only the tool's name and the first line of its description. That line is what
the model chooses a tool by, so it is one sentence that names the task: at most
FIRST_LINE_LIMIT characters, ending with a full stop, with no endpoint, and the rest of
the description after a blank line. The two guidance tools say in it when to call them,
and the tools a new symbol starts from name their recipe in it.
"""

import re

import pytest

from test_recipes import _descriptions

# Measured in Desktop's chat on 2026-10-27: a longer first line is shown as its first 79
# characters and an ellipsis. Whether a line of exactly 80 survives is not measured.
FIRST_LINE_LIMIT = 79
ENDPOINT = re.compile(r"\b(?:GET|POST|PUT|DELETE|PATCH)\b|/api/")


def _first_lines() -> dict[str, str]:
    return {name: text.split("\n", 1)[0] for name, text in _descriptions().items()}


def test_the_first_line_is_the_whole_first_paragraph():
    assert [name for name, text in _descriptions().items()
            if "\n" in text and not text.split("\n", 1)[1].startswith("\n")] == []


def test_the_first_line_fits_the_limit():
    assert {name: len(line) for name, line in _first_lines().items()
            if len(line) > FIRST_LINE_LIMIT} == {}


def test_the_first_line_is_a_full_sentence():
    assert [name for name, line in _first_lines().items() if not line.endswith(".")] == []


def test_the_first_line_names_no_endpoint():
    assert [name for name, line in _first_lines().items() if ENDPOINT.search(line)] == []


def test_get_recipe_and_get_faq_say_in_their_first_line_when_to_call_them():
    lines = _first_lines()
    assert lines["get_recipe"].startswith("Call first for a task of several steps")
    assert lines["get_faq"].startswith("Call first when a list is empty")


@pytest.mark.parametrize("tool", ["create_symbols", "set_bridge_symbol_liquidity_pool",
                                  "apply_liquidity_pool_symbol_configuration"])
def test_the_tools_a_new_symbol_starts_from_name_its_recipe_in_the_first_line(tool):
    assert 'get_recipe("mt5_symbol_quotes")' in _first_lines()[tool]
