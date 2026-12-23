"""The PAT article snapshot and what the connector shows of it.

That the files under connector/ are what the generator makes of the snapshot; that the
snapshot keeps the article's sections in the article's order and no address; that the text
customers see carries nothing internal; and that the generator stops when the snapshot no
longer has what it reads.
"""

import html
import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

from test_recipes import INTERNAL

ROOT = pathlib.Path(__file__).resolve().parent.parent
GENERATOR = ROOT / "scripts" / "gen_pat_article.py"
CONNECTOR = ROOT / "connector"
SNAPSHOT = CONNECTOR / "pat-article.md"
GENERATED = ("signin-pat-steps.html", "mcpb-user-config.json")

ARTICLE_ORDER = ["Adding a new personal access token", "Authorizing in Your Bourse API",
                 "Revoking a token"]


def _generator():
    spec = importlib.util.spec_from_file_location("gen_pat_article", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _lines(path: pathlib.Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _snapshot_with(tmp_path, old: str, new: str) -> pathlib.Path:
    """A copy of the snapshot with one change, for the generator to stop on."""
    text = SNAPSHOT.read_text(encoding="utf-8")
    assert old in text
    changed = tmp_path / "pat-article.md"
    changed.write_text(text.replace(old, new), encoding="utf-8")
    return changed


def _render(path: pathlib.Path):
    gen = _generator()
    header, sections = gen.load_snapshot(path)
    return gen.render_signin(header, sections), gen.render_user_config(header, sections)


# --- the generated files ---------------------------------------------------------------

def test_the_generated_files_match_the_snapshot(tmp_path):
    subprocess.run([sys.executable, str(GENERATOR), str(SNAPSHOT), str(tmp_path)],
                   capture_output=True, text=True, check=True)
    for name in GENERATED:
        assert _lines(tmp_path / name) == _lines(CONNECTOR / name), \
            f"connector/{name} is stale: regenerate it (docs/CONTRIBUTING.md, 'The PAT article snapshot')"


def _customer_texts() -> dict[str, str]:
    """What a customer reads: the page's visible text and the install form's fields."""
    page = (CONNECTOR / "signin-pat-steps.html").read_text(encoding="utf-8")
    texts = {"sign-in page": html.unescape(re.sub(r"<[^>]+>", " ", page))}
    form = json.loads((CONNECTOR / "mcpb-user-config.json").read_text(encoding="utf-8"))
    for key, field in form["userConfig"].items():
        texts[f"install form {key}"] = f"{field['title']} {field['description']}"
    return texts


@pytest.mark.parametrize("what", sorted(INTERNAL))
def test_nothing_internal_reaches_a_customer(what):
    found = {where: re.findall(INTERNAL[what], text)
             for where, text in _customer_texts().items()}
    assert {where: hits for where, hits in found.items() if hits} == {}, what


def test_every_link_of_the_page_is_a_path_behind_the_address_setting():
    page = (CONNECTOR / "signin-pat-steps.html").read_text(encoding="utf-8")
    links = re.findall(r'href="([^"]*)"', page)
    assert links and [link for link in links if not link.startswith("{kb_url}/")] == []


def test_no_address_in_the_snapshot_or_the_generated_files():
    for path in (SNAPSHOT, *(CONNECTOR / name for name in GENERATED)):
        assert re.findall(r"https?://[\w-]", path.read_text(encoding="utf-8")) == [], path


def test_the_install_form_carries_the_article_s_fields_and_warning():
    form = json.loads((CONNECTOR / "mcpb-user-config.json").read_text(encoding="utf-8"))
    assert list(form["userConfig"]) == ["YB_CLOUD_BASE_URL", "YB_CLOUD_PAT_TOKEN"]
    pat = form["userConfig"]["YB_CLOUD_PAT_TOKEN"]["description"]
    assert "Fill in Name, Roles and Expiration," in pat
    assert pat.endswith("You will not be able to see the generated token again after "
                        "closing the page.")
    # The form takes the article's warning alone; its other notes stay on the page.
    assert "keeps the roles" not in pat
    # The template's marks are gone from the text a customer reads.
    assert not re.search(r"\[\[|\]\]|\(\(|\)\)|\{\w+\}", json.dumps(form["userConfig"]))


# --- the snapshot ----------------------------------------------------------------------

def test_the_snapshot_keeps_the_article_s_order():
    _, sections = _generator().load_snapshot(SNAPSHOT)
    assert [heading for heading, _ in sections] == ARTICLE_ORDER


def test_the_snapshot_header_says_what_was_taken_and_when():
    header, _ = _generator().load_snapshot(SNAPSHOT)
    assert header["article"] == "kba_5bnnm"
    assert header["path"].startswith("/")
    for key in ("updated", "taken"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", header[key]), key


def test_the_page_lays_the_issuing_section_out_as_steps():
    page, _ = _render(SNAPSHOT)
    issuing = page.split("</section>")[0]
    assert issuing.count("<li>") == 8  # five steps, three fields of the token
    assert issuing.index("<ol>") < issuing.index("<ul>") < issuing.index("</ol>")
    assert '<p class="note"><strong>Warning</strong>:' in issuing
    assert '<p class="note"><strong>Note</strong>: The token keeps the roles' in issuing
    assert "Swagger" not in page


# --- where the generator stops ---------------------------------------------------------

@pytest.mark.parametrize("old, new, says", [
    ("**Generate new token**", "Generate new token", "'Generate new token' is not bold"),
    ("login email address", "email", "'login email address' is not in a shown section"),
    ("> **Warning**: You will not be able to see the generated token again after closing "
     "the page.\n", "", "no warning"),
])
def test_the_install_form_stops_on_an_article_that_changed(tmp_path, old, new, says):
    with pytest.raises(SystemExit, match=re.escape(says)):
        _render(_snapshot_with(tmp_path, old, new))


@pytest.mark.parametrize("old, new, says", [
    ("## Revoking a token", "## Revoking an old token", "neither shown nor left out"),
    ("## Revoking a token", "## Adding a new personal access token", "a heading twice"),
    ("(/en/articles/8427010)", "(https://kb.example.test/en/articles/8427010)",
     "not a path of the knowledge base"),
    ("path: /en/articles/8941954\n", "", "the header lacks path"),
])
def test_the_snapshot_is_refused_when_the_generator_cannot_use_it(tmp_path, old, new, says):
    with pytest.raises(SystemExit, match=re.escape(says)):
        _generator().load_snapshot(_snapshot_with(tmp_path, old, new))
