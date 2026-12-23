# Contributing

How the server is built, tested and changed.

## 1. Architecture — one transport

| Transport | Used for | Auth |
|---|---|---|
| **PAT REST API** (`_get`/`_post`/`_put`/`_delete`) | Everything | `YB_CLOUD_PAT_TOKEN` (Bearer), base = `YB_CLOUD_BASE_URL` |

**This server talks to the Cloud PAT REST API and nothing else.** All it needs to run is a PAT —
no browser, no database, no saved login. Something the API has no call for has no tool: a change that
needs another transport is not taken.

## 2. Requirements and install

- Python **3.11+**
- The address of the target YourBourse Cloud and a **PAT** for it

```powershell
cd cloud-mcp
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

The server reads its settings from the environment only — the MCP client's `env` block or your
shell; a `.env` in this folder is read by `scripts/build_mcpb.py` alone. Every setting:
[Configuration](CONFIGURATION.md). Registering the server in a client:
[Claude Code setup](CLAUDE_CODE_SETUP.md).

Standalone smoke test:
```powershell
$env:YB_CLOUD_BASE_URL="https://<your-cloud-host>"; $env:YB_CLOUD_PAT_TOKEN="<token>"; .\.venv\Scripts\python.exe server.py
```

## 3. Development & test workflow

1. **Edit `server.py`** — add or fix a tool (section 4).
2. **Check that it loads:**
   ```powershell
   .\.venv\Scripts\python.exe -c "import asyncio, server; t=asyncio.run(server.mcp.list_tools()); long=[x.name for x in t if len(x.description or '')>2048]; print('OK', len(t), 'tools | over 2048:', long or 'none')"
   ```
   Expected: `OK 131 tools | over 2048: none` (or the new count). A tool description over 2 048
   characters is cut by the client, so its end is never read.
3. **Regenerate the docs** so `docs/TOOLS.md`, `docs/RECIPES.md` and `docs/FAQ.md` match the code:
   ```powershell
   .\.venv\Scripts\python.exe scripts\extract_tools.py server.py > tools.tmp.json
   .\.venv\Scripts\python.exe scripts\gen_tools_md.py tools.tmp.json docs\TOOLS.md
   .\.venv\Scripts\python.exe scripts\gen_recipes_md.py server.py docs\RECIPES.md
   .\.venv\Scripts\python.exe scripts\gen_faq_md.py server.py docs\FAQ.md
   ```
4. **Run the tests.** They need no PAT and no network — the Cloud is replaced by a mock
   transport:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest
   ```
   They repeat the gate (tool count, description limit, `docs/TOOLS.md`, `docs/RECIPES.md` and
   `docs/FAQ.md` in sync) and check what a tool sends to the Cloud and how it reads the answer. CI
   runs the same, plus the linter, on every push to `main` and every pull request
   (`.github/workflows/ci.yml`). A new or changed tool comes with a test in
   [`tests/`](../tests/).
   **Contract check:** every request a test sends to the mock Cloud is checked against the
   Cloud's OpenAPI spec (`tests/contract.py`) — a path or method the spec does not have, a
   field the endpoint does not have, a missing required one, a wrong type or enum value, or an
   operation the spec marks "(BETA)" (a stub that answers 501) is an error of that test. The
   form of an Excel upload (multipart) is checked against the form the spec gives the path: a
   field it does not take, a missing required one, a file where it takes a value or the other
   way round, a value of the wrong type. The
   Cloud itself ignores an unknown field without a word, so a field named after a sibling
   contract is otherwise found only live. The Cloud serves its API as two documents, and each
   has a snapshot in `tests/spec/`: `configuration.json` (`/api/v1/config`, `/api/v2/config`)
   and `reporting.json` (`/api/v1/report`); a snapshot covers the paths listed in its
   `x-snapshot.prefixes`. After the Cloud changes a contract, take both again; the documents are
   public, no PAT is needed:
   ```powershell
   .\.venv\Scripts\python.exe scripts\snapshot_spec.py https://<your-cloud-host> tests\spec\configuration.json /api/v1/config /api/v2/config
   .\.venv\Scripts\python.exe scripts\snapshot_spec.py --document reporting https://<your-cloud-host> tests\spec\reporting.json /api/v1/report
   ```
   A Cloud without a v2.0 document is read at v1.0 (the same document where both exist). In Git
   Bash put `MSYS_NO_PATHCONV=1` in front, or it rewrites `/api/...` into a Windows path (the
   script refuses such a prefix). A test that sends a malformed body on purpose is marked
   `@pytest.mark.contract_exempt`; an operation a tool calls before any Cloud's spec has it
   is listed in `NOT_IN_SPEC` in `tests/contract.py`
   with the reason, and a test fails once a snapshot has it.
   **Route map:** the same run records every Cloud API route a tool sends and which tools send
   it, and compares that with `tests/route_map.json` (`tests/route_map.py`). A route or a tool
   the file lacks fails any run; after a whole run, any difference fails it. A new tool, or a
   tool that changes its route, rewrites the file with the whole suite and commits it with the
   tool: `$env:YB_UPDATE_ROUTE_MAP=1; .\.venv\Scripts\python.exe -m pytest; Remove-Item
   Env:YB_UPDATE_ROUTE_MAP`.
5. **Try it in a client:** reload the MCP connection — that is the step that loads the new code — and
   call the new or changed tool.

**Conventions & safety:**
- **Reload, don't assume.** A client already running keeps executing the code it loaded at launch. Claude Code CLI: `/mcp` reconnect. VS Code: reload the server in the MCP panel. Claude Desktop: restart the app.
- **Docstring = documentation.** Each tool's docstring is what the MCP client shows the model, and it's the source for `docs/TOOLS.md`. Write it as the contract (purpose, args, return shape, gotchas) and regenerate.

## 4. Adding a tool (pattern)

```python
@mcp.tool(title="Bridges: read the thing", annotations=_READ_ONLY)
async def my_new_tool(some_id: int, flag: bool = False) -> str:
    """One sentence that names the task, ending with a full stop.

    Endpoint: POST .... Longer explanation + any gotchas (id quirks, 202-empty, etc.).

    Args:
        some_id: what it is / where to get it.
        flag: what it toggles.

    Returns:
        Shape of the returned JSON string.
    """
    result = await _post("/api/v1/config/...", {"SomeId": some_id})
    return json.dumps(result, indent=2)
```

**The first line is all some clients show.** Claude Desktop's chat drops the server's
instructions and, until the model loads a tool, shows it only the tool's name and the first line
of its description, cut to 79 characters and an ellipsis — the model picks a tool by them. So the
first line is one sentence of at most 79 characters, ending with a full stop, with no endpoint and
any `get_recipe` / `get_faq` pointer in it whole; the endpoint and the rest follow after a blank
line. `tests/test_first_lines.py` checks it.

**The title and the annotation are what a person approves by.** A client shows the title in its
list of tools and in its approval prompt, and groups the tools by the annotation, with one
permission for a group. The title is `"<Area>: <what the tool does>"`: at most 70 characters, no
full stop, the area one of `AREAS` in `tests/test_tool_annotations.py`. The annotation is one of
three constants of `server.py`, chosen by the most the tool can do:

| Constant | The tool |
|---|---|
| `_READ_ONLY` | Changes nothing, in the Cloud or on the person's disk. Its name starts with `get_`, `search_` or `find_`, and it takes no file argument |
| `_CLOUD_WRITE` | Can change something in the Cloud. A staged edit counts, and so does a tool whose default is a dry run |
| `_FILE_WRITE` | Leaves the Cloud as it is and writes a file on the person's disk |

A read that gains a `save_to` becomes `_FILE_WRITE`. `tests/test_tool_annotations.py` checks the
title, the constant and that a read-only tool reaches no helper that writes.

**A write that goes live at once or cannot be undone asks for the user's yes.** A client can run
every tool without a prompt (Claude Desktop's Auto mode does), so the description says it above
`Args`: "ASK FIRST: show the user … and call only after their explicit yes". A tool whose default is
a dry run says the same about `confirm=True`, and an answer that stands right before such a step
repeats it (`next` of a profile save, `toDelete` of a delete's plan). Add the tool to `ASK_FIRST` in
`tests/test_ask_first.py`.

Place it under the matching `# ==== Section ====` header so it groups correctly in the docs.
Return `json.dumps(...)` (tools return strings). For write endpoints that return `202 empty`,
use the `_post_status` / `_put` / `_delete_status` helpers that tolerate an empty body.

### Adding a recipe

A recipe is the order of the steps of a task that takes several tools: which tool at each step, how
to see that the step worked, and what the server cannot do. An agent at a customer's reads no file
of this repository, so the server returns recipes itself (`get_recipe`). **`_RECIPES` in
`server.py` is the one home of a recipe's text.**

1. Add an entry to `_RECIPES` (section `Recipes` of `server.py`; the fields are described there).
   It is a pure literal, plain ASCII, and it goes to customers: no name or id of a real environment, no
   ticket number, no name of a document of this repository.
2. Add its lines under `Recipes:` in the docstring of `get_recipe`.
3. Put a pointer `get_recipe("<name>")` into the first line of the docstring of the tool an agent
   would reach for first — some clients show the model the tools' names and first lines and
   nothing else.
4. Regenerate `docs/RECIPES.md` and `docs/TOOLS.md` (step 3 above) and run the tests:
   `tests/test_recipes.py` checks every recipe — that each tool it names exists, that each step
   says how success looks, that nothing internal is in it.

### Adding an FAQ entry

An FAQ entry explains a result that looks wrong when the cause lies outside every tool — an empty
list because of the PAT's role, say — and says what the user does about it. A recipe is the order of
a task's steps; an FAQ entry is the reason behind a result. **`_FAQ` in `server.py` is the one home
of an entry's text**, and `get_faq` returns it.

1. Add an entry to `_FAQ` (section `FAQ` of `server.py`): `question` (the symptom, as the agent
   meets it in a tool's result), `answer` (why), `whatToDo` (what the agent tells the user and does
   next). A pure literal, plain ASCII, and nothing internal — the rules of a recipe.
2. Add its lines under `Questions:` in the docstring of `get_faq`.
3. Put a pointer `get_faq("<name>")` into the docstring of each tool whose result shows the
   symptom, and into the server's instructions if the symptom is common. When the tool can see
   the symptom in its own answer — an empty list under no filter of the user's — add the entry's
   hint to `_FAQ_HINTS` and call `_hint_if_empty` there: a result reaches the model in every
   client, the instructions and a description's later lines do not.
4. Regenerate `docs/FAQ.md` and `docs/TOOLS.md` (step 3 above) and run the tests:
   `tests/test_faq.py` checks every entry — its fields, the tools it names, nothing internal — and
   that some tool points to it.

### The PAT article snapshot

`connector/` holds the text the connector shows a customer before sign-in, and the extension's
icon (section 5).
`connector/pat-article.md` is a snapshot of the knowledge-base article on issuing a personal access
token: a header (what was taken, when, how), then the article's sections in the article's order,
UI labels in bold, links as paths only. `scripts/gen_pat_article.py` writes the two files beside it,
which are never edited by hand:

- `signin-pat-steps.html` — the sign-in page's steps, as an HTML fragment. Its links carry
  `{kb_url}` in place of the knowledge base's address; whatever serves the page puts the address in,
  from a setting of its own.
- `mcpb-user-config.json` — the title and description of the `.mcpb` install form's two fields,
  keyed by the environment variable each one feeds, and the article's path, which the `.mcpb`
  links to (section 5).

`tests/test_pat_article.py` fails when the two files differ from what the generator makes of the
snapshot, and when a customer-facing text carries anything internal.

To refresh the snapshot after the article changed:

1. Compare each section with the article and change only what changed. Set `updated` and `taken`.
   A quote other than the warning (`> **Note**: …`) is shown on the sign-in page; the install form
   takes the warning alone.
2. Regenerate:
   ```powershell
   .\.venv\Scripts\python.exe scripts\gen_pat_article.py connector\pat-article.md connector
   ```
   It stops when a section is new — decide it in `_SHOWN` or `_LEFT_OUT` — and when the install
   form names a label or phrase the article no longer has: change `_USER_CONFIG` to the article's
   words.
3. Run the tests and open a pull request; its diff of the two generated files is what customers
   will see change.

## 5. Building the `.mcpb`

Brokers install the server in Claude Desktop as a desktop extension, a `.mcpb` file
([Claude Desktop setup](CLAUDE_DESKTOP_SETUP.md)). `scripts/build_mcpb.py` builds it from this
folder; its docstring says what the bundle holds and why. Build:

```powershell
$env:YB_MCPB_PRIVACY_POLICY_URL="https://<privacy-policy-page>"   # or the same line in .env
$env:YB_MCPB_KB_URL="https://<knowledge-base-host>"                # no path; or the same line in .env
.\.venv\Scripts\python.exe scripts\build_mcpb.py                     # -> dist\your-bourse-cloud.mcpb
.\.venv\Scripts\python.exe scripts\build_mcpb.py --print-manifest    # the manifest only
```

The extension's page in Claude Desktop links to the PAT article for anyone the install form's
short text leaves stuck. Its long description ends with *Need help issuing a PAT? More details in
the knowledge base*, a link, and `documentation` points to the same article, under a label Desktop
sets itself. The address is `YB_MCPB_KB_URL` and the snapshot's `path`, so the link follows the
article the form's text is taken from.

The extension's icon is `connector/icon.png`: the Your Bourse "b" mark that the Cloud portal shows
as its own icon, as a 512 × 512 PNG with a transparent background — the size Claude Desktop
recommends. The build copies it into the bundle as it is, and the manifest's `icon` names it. To
change the icon, replace the file with another 512 × 512 PNG; `tests/test_mcpb_manifest.py` checks
the format and the size.

It needs `uv` on PATH, which writes the bundle's lock. The bundle is the `uv` server type: at install
Claude Desktop runs `uv sync` in the extension's folder — with the `uv` it finds on PATH, or one it
downloads itself — and uv brings a Python and the dependencies, so the person's computer needs no
Python but needs access to GitHub and PyPI once. `tests/test_mcpb_manifest.py` checks the manifest
and the bundle's files offline.

**Releases.** The version is `pyproject.toml`'s: the manifest and what the server tells a client
(`serverInfo.version`) take it from there. Every published file gets a version of its own and its
entry in [`CHANGELOG.md`](../CHANGELOG.md); it is published as a release of this repository,
`v<version>`, with the `.mcpb` as its asset. **The asset is always named `your-bourse-cloud.mcpb`, and
the release is not marked as a pre-release:** the download links in the guides and on the Cloud portal
are `releases/latest/download/your-bourse-cloud.mcpb`, which finds the newest full release's file by
that name.

**Publish the file that was tested, never a rebuild of it.** `uv lock` resolves the dependencies at
build time, so the same commit built on another day can hold other versions. Compare the SHA-256.

## 6. Environments

Point `YB_CLOUD_BASE_URL` at the target Cloud and give a PAT of that same environment: a token of one
environment against another fails in a way that looks like a tool bug. The addresses are settings:
each client's `env` block holds its own, and no file of this repository names one
(`tests/test_no_real_addresses.py` checks it). The same test keeps ticket numbers and other internal
references out.
