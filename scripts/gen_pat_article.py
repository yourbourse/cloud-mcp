"""Generate what the connector shows of the PAT article from its snapshot.

Usage: python scripts/gen_pat_article.py connector/pat-article.md connector

connector/pat-article.md is a snapshot of the knowledge-base article on issuing a personal
access token (PAT): a header saying what was taken, when and how, then the article's
sections in the article's order. From it this script writes into the output folder:

- signin-pat-steps.html - the sections the sign-in page shows, as an HTML fragment: the
  issuing steps as a numbered list, then revoking. A link keeps the article's path behind
  the placeholder {kb_url}; the page puts the knowledge base's address, a setting of its
  own, in its place.
- mcpb-user-config.json - the title and description of the two fields of the desktop
  extension's install form, keyed by the environment variable each field feeds, and the
  article's path, which the extension links to.

The page shows the article's text as it is. The install form needs it short, so its text
is written here (_USER_CONFIG), and every UI label and phrase it names is looked up in the
snapshot: a label the article no longer has stops the script, so the form cannot name a
button the portal has renamed.

Every section of the snapshot is shown (_SHOWN) or left out on purpose (_LEFT_OUT). A
section that is neither stops the script: a section new in the article gets a decision.

The snapshot is read as text and nothing is imported, as for the other generators.
"""
import html
import json
import pathlib
import re
import sys

# Where the page puts the knowledge base's address. The address itself is a setting of
# whatever shows the text; no host is written into this repository.
KB_URL = "{kb_url}"

HEADER_KEYS = ("article", "title", "path", "updated", "taken", "how")

# The sections the connector shows, by heading, and how each is laid out.
_SHOWN = {
    "Adding a new personal access token": "steps",
    "Revoking a token": "text",
}
# The sections it leaves out, and why.
_LEFT_OUT = {
    "Authorizing in Your Bourse API": "the Swagger UI, which the connector does not use",
}

# The install form's fields. In a description, [[X]] is a UI label that must be bold in a
# shown section and ((X)) a phrase that must be in a shown section's text; {fields} is the
# list of the token's fields and {warning} the article's warning, both read from the
# snapshot.
_USER_CONFIG = {
    "YB_CLOUD_BASE_URL": {
        "title": "Your Bourse Cloud address",
        "description": ("The address of the Your Bourse Cloud portal you log in to with your "
                        "((regular Your Bourse account)), as your browser shows it. A path or "
                        "a missing https:// is corrected for you; a typo is not. Check it "
                        "before you save: Claude Desktop accepts any text here, and a wrong "
                        "address shows up only when Claude first calls your Cloud — Claude "
                        "then tells you what to fix. You can change it at any time in "
                        "Settings → Desktop app → Extensions → Your Bourse Cloud: save, "
                        "then turn the extension off and on."),
    },
    "YB_CLOUD_PAT_TOKEN": {
        "title": "Personal access token",
        "description": ("A personal access token (PAT) of your Your Bourse Cloud account. To "
                        "issue one, log in to the portal, click your ((login email address)) "
                        "in the top right corner, then [[Personal access tokens]] and "
                        "[[Generate new token]]. Fill in {fields}, click [[Generate]] and copy "
                        "the token. {warning}"),
    },
}

_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"\*(.+?)\*")
_UI = re.compile(r"\[\[(.+?)\]\]")
_PHRASE = re.compile(r"\(\((.+?)\)\)")


def load_snapshot(path):
    """(header, sections): the header's fields, and [(heading, blocks)] in the file's order.

    A block is ("p", text), ("ul", [item, ...]) or ("quote", text). Text keeps its inline
    marks: **bold**, *italic*, [text](/path). Stops on a snapshot the generator cannot use.
    """
    lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise SystemExit(f"{path}: no header between two '---' lines at the top")
    end = lines.index("---", 1)
    header = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep:
            raise SystemExit(f"{path}: a header line that is not 'key: value': {line!r}")
        header[key.strip()] = value.strip()
    missing = [key for key in HEADER_KEYS if not header.get(key)]
    if missing:
        raise SystemExit(f"{path}: the header lacks {', '.join(missing)}")
    _check_path(header["path"])

    sections, block = [], []

    def close_block():
        if not block:
            return
        if not sections:
            raise SystemExit(f"{path}: text before the first '## ' heading: {block[0]!r}")
        if all(line.startswith("- ") for line in block):
            sections[-1][1].append(("ul", [line[2:].strip() for line in block]))
        elif all(line.startswith("> ") for line in block):
            sections[-1][1].append(("quote", " ".join(line[2:].strip() for line in block)))
        else:
            sections[-1][1].append(("p", " ".join(line.strip() for line in block)))
        block.clear()

    for line in lines[end + 1:]:
        if line.startswith("## "):
            close_block()
            sections.append((line[3:].strip(), []))
        elif line.strip():
            block.append(line)
        else:
            close_block()
    close_block()

    _check_sections(path, sections)
    for text in _texts(sections):
        for _, target in _LINK.findall(text):
            _check_path(target)
    return header, sections


def _check_path(target):
    if not target.startswith("/"):
        raise SystemExit(f"{target!r} is not a path of the knowledge base: the snapshot keeps "
                         "paths only, the address is a setting")


def _check_sections(path, sections):
    headings = [heading for heading, _ in sections]
    twice = sorted({h for h in headings if headings.count(h) > 1})
    unknown = [h for h in headings if h not in _SHOWN and h not in _LEFT_OUT]
    absent = [h for h in _SHOWN if h not in headings]
    problems = []
    if twice:
        problems.append(f"a heading twice: {twice}")
    if unknown:
        problems.append(f"sections neither shown nor left out: {unknown} - decide in _SHOWN "
                        "or _LEFT_OUT")
    if absent:
        problems.append(f"shown sections missing from the snapshot: {absent}")
    if problems:
        raise SystemExit(f"{path}: " + "; ".join(problems))


def _texts(sections):
    """Every text of the given sections: paragraphs, list items, quotes."""
    for _, blocks in sections:
        for kind, value in blocks:
            yield from (value if kind == "ul" else [value])


def _shown(sections):
    return [(heading, blocks) for heading, blocks in sections if heading in _SHOWN]


def to_html(text):
    out = html.escape(text, quote=True)
    out = _LINK.sub(lambda m: f'<a href="{KB_URL}{m.group(2)}">{m.group(1)}</a>', out)
    out = _BOLD.sub(r"<strong>\1</strong>", out)
    return _ITALIC.sub(r"<em>\1</em>", out)


def to_plain(text):
    return _ITALIC.sub(r"\1", _BOLD.sub(r"\1", _LINK.sub(r"\1", text)))


def steps(heading, blocks):
    """(lead, steps, notes) of a section laid out as steps: the first paragraph leads in,
    each further paragraph is a step, a list belongs to the step before it, and a quote is
    a note shown after the steps. A step is [text, [item, ...]]."""
    if not blocks or blocks[0][0] != "p":
        raise SystemExit(f"{heading!r}: the section does not open with a paragraph")
    lead, found, notes = blocks[0][1], [], []
    for kind, value in blocks[1:]:
        if kind == "p":
            found.append([value, []])
        elif kind == "ul":
            if not found:
                raise SystemExit(f"{heading!r}: a list before the first step")
            found[-1][1].extend(value)
        else:
            notes.append(value)
    if not found:
        raise SystemExit(f"{heading!r}: no step after the lead paragraph")
    return lead, found, notes


def _block_html(kind, value):
    if kind == "ul":
        return "\n".join(["<ul>", *(f"<li>{to_html(item)}</li>" for item in value), "</ul>"])
    if kind == "quote":
        return f'<p class="note">{to_html(value)}</p>'
    return f"<p>{to_html(value)}</p>"


def render_signin(header, sections):
    out = []
    for heading, blocks in _shown(sections):
        out.append("<section>")
        out.append(f"<h2>{to_html(heading)}</h2>")
        if _SHOWN[heading] == "steps":
            lead, found, notes = steps(heading, blocks)
            out.append(f"<p>{to_html(lead)}</p>")
            out.append("<ol>")
            for text, items in found:
                if items:
                    out.append(f"<li>{to_html(text)}")
                    out.append(_block_html("ul", items))
                    out.append("</li>")
                else:
                    out.append(f"<li>{to_html(text)}</li>")
            out.append("</ol>")
            out.extend(_block_html("quote", note) for note in notes)
        else:
            out.extend(_block_html(kind, value) for kind, value in blocks)
        out.append("</section>")
    out.append(f'<p class="source">From the knowledge base article <a href="{KB_URL}'
               f'{html.escape(header["path"], quote=True)}">{html.escape(header["title"])}'
               "</a>.</p>")
    return "\n".join(out) + "\n"


def _and(words):
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]


def render_user_config(header, sections):
    shown = _shown(sections)
    texts = list(_texts(shown))
    plain = " ".join(to_plain(text) for text in texts)
    bold = {label for text in texts for label in _BOLD.findall(text)}

    heading, blocks = next((h, b) for h, b in shown if _SHOWN[h] == "steps")
    _, found, notes = steps(heading, blocks)
    fields = [m.group(1) for _, items in found for item in items
              if (m := _BOLD.match(item))]
    if not fields:
        raise SystemExit(f"{heading!r}: no list of the token's fields (- **Name**. ...)")
    # The form takes the warning alone: the page shows every note, the form stays short.
    warnings = [note for note in notes if note.startswith("**Warning**")]
    if not warnings:
        raise SystemExit(f"{heading!r}: no warning after the steps (> **Warning**: ...)")

    fields_out, missing = {}, []
    for key, field in _USER_CONFIG.items():
        description = field["description"]
        missing += [f"{key}: the UI label {label!r} is not bold in a shown section"
                    for label in _UI.findall(description) if label not in bold]
        missing += [f"{key}: the phrase {phrase!r} is not in a shown section"
                    for phrase in _PHRASE.findall(description) if phrase not in plain]
        description = _PHRASE.sub(r"\1", _UI.sub(r"\1", description))
        description = description.replace("{fields}", _and(fields))
        description = description.replace("{warning}", " ".join(to_plain(n) for n in warnings))
        fields_out[key] = {"title": field["title"], "description": description}
    if missing:
        raise SystemExit("the install form names what the snapshot lacks - change "
                         "_USER_CONFIG to the article's words:\n  " + "\n  ".join(missing))

    result = {
        "generatedBy": ("scripts/gen_pat_article.py, from the PAT article snapshot; do not "
                        "edit by hand"),
        "source": {key: header[key] for key in ("article", "title", "path", "updated",
                                                "taken")},
        "userConfig": fields_out,
    }
    return json.dumps(result, indent=2, ensure_ascii=False) + "\n"


def main(argv):
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    header, sections = load_snapshot(argv[1])
    out = pathlib.Path(argv[2])
    for name, text in (("signin-pat-steps.html", render_signin(header, sections)),
                       ("mcpb-user-config.json", render_user_config(header, sections))):
        (out / name).write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {out / name} ({len(text)} chars)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
