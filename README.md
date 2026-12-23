<div align="center">

# Your Bourse Cloud MCP

**Configure and monitor your Your Bourse Cloud from Claude — just by asking.**

![Version](https://img.shields.io/badge/version-0.2.2-blue)
[![MCP](https://img.shields.io/badge/MCP-Model%20Context%20Protocol-7C3AED)](https://modelcontextprotocol.io/)
![Tools](https://img.shields.io/badge/tools-131-blue)
[![CI](https://github.com/yourbourse/cloud-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/yourbourse/cloud-mcp/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

<br>

A [Model Context Protocol](https://modelcontextprotocol.io/) server that connects Claude to your
Your Bourse Cloud through its REST API. Ask it about your MT4 bridges and MT5 gateways, liquidity
providers and pools, FIX sessions, symbols and floating leverage, or for a trade or FIX report —
no scripts, no copying API responses. It works with a personal access token (PAT) of your own
account and can do exactly what that token's roles allow.

</div>

> **It changes the Cloud you connect it to.** The server does not tell a test Cloud from a
> production one, and some tools act on running trading at once. Start with a PAT that can only view,
> and keep Claude Desktop's chat in **Manual** mode when you change something:
> [Tool permissions](docs/CLAUDE_DESKTOP_SETUP.md#tool-permissions).

---

## ▶ Get started

You need [Claude Desktop](https://claude.ai/download), the address of your Cloud portal and a PAT
of your own account. **First get the PAT:** [Authentication](docs/AUTHENTICATION.md#issue-a-personal-access-token).

<details>
<summary><b>📦 Claude Desktop — one-file <code>.mcpb</code> extension (easiest)</b></summary>

<br>

No Python, no config file. Claude Desktop downloads what the server needs on the first install.

1. **Download the file:** [your-bourse-cloud.mcpb](https://github.com/yourbourse/cloud-mcp/releases/latest/download/your-bourse-cloud.mcpb)
   — always the latest version.
2. In Claude Desktop open **Settings → Desktop app**, choose **Manage** next to **Extensions**, and
   **drag the file onto that page**.
3. Confirm the install.
4. Fill in the form:
   - **Your Bourse Cloud address** — the portal's address as your browser shows it;
   - **Personal access token** — your own PAT;
   - **Folder for files** — where Excel exports go; leave it for Downloads;
   - **Read-only mode** — tick it if Claude should only read, never change, your Cloud.
5. **Enable** the extension: it starts disabled until the form is filled.

Then ask Claude _"Which bridges and gateways do I have in Your Bourse Cloud?"_.
Full guide: **[Claude Desktop setup](docs/CLAUDE_DESKTOP_SETUP.md)**.

</details>

<details>
<summary><b>🖥️ Claude Code — the terminal or the VS Code extension</b></summary>

<br>

Needs [`uv`](https://docs.astral.sh/uv/) and a clone of this repository. One registration serves
the Claude Code CLI, the Claude Code extension for VS Code and Claude Desktop's Code tab.

```powershell
claude mcp add-json -s user your-bourse-cloud '{
  "command": "uv",
  "args": ["run", "--directory", "<path-to>/cloud-mcp", "server.py"],
  "env": { "YB_CLOUD_BASE_URL": "https://<your-cloud-host>", "YB_CLOUD_PAT_TOKEN": "<your-PAT>" }
}'
```

Full guide: **[Claude Code setup](docs/CLAUDE_CODE_SETUP.md)** — including where this keeps the PAT.

</details>

**Once connected**, ask _"What can you do in my Your Bourse Cloud?"_ — the server hands Claude the
recipes it knows, step by step.

---

## What you can do

| Area | Examples |
|---|---|
| **MT4 bridges and MT5 gateways** | Read and change a bridge's parameters, symbol mappings and hedging; save, apply and roll back a profile; export a profile to Excel, edit it, import it back |
| **Liquidity** | Find a provider for a symbol; start, stop and restart an LP; its symbols, FIX session parameters and execution timeouts; a liquidity pool's symbol configuration |
| **FIX sessions** | Taker and maker sessions, their parameters and hedging; FIX session sets and their profiles |
| **Core symbols** | Search, export to Excel, create, change and delete through the Excel round trip |
| **Floating leverage** | MT4 and MT5 plugin configuration and rules: read, build a rules file, import, check, force update; register an MT5 plugin |
| **MT5 Coverage plugin** | Register, link and configure |
| **Reports** | Trade and order blotter, trade execution, FIX messages, maker ticks, markouts, open positions, the MiFIR report |
| **Guidance** | `get_recipe` — the steps of a multi-tool task in order; `get_faq` — why a result looks wrong and what to do |

131 tools in all: [Tools reference](docs/TOOLS.md). Whether Claude asks you before a write is set in
your client: Claude Desktop asks in **Manual** mode and runs every tool without a question in **Auto**
mode ([Tool permissions](docs/CLAUDE_DESKTOP_SETUP.md#tool-permissions)). The PAT's role is the limit
that always holds.

---

## Documentation

### Setup & configuration

| Guide | Description |
|---|---|
| [Getting started](docs/GETTING_STARTED.md) | From nothing to the first answer from your Cloud |
| [Claude Desktop setup](docs/CLAUDE_DESKTOP_SETUP.md) | The `.mcpb` extension: install, the form, updating, removing |
| [Claude Code setup](docs/CLAUDE_CODE_SETUP.md) | The CLI and the VS Code extension |
| [Authentication](docs/AUTHENTICATION.md) | Issuing a PAT, choosing its roles, expiry and revoking |
| [Configuration](docs/CONFIGURATION.md) | Every setting the server reads |

### Using the server

| Document | Description |
|---|---|
| [Tools reference](docs/TOOLS.md) | Every tool, its arguments and what it returns (generated) |
| [Recipes](docs/RECIPES.md) | The multi-tool tasks the server guides Claude through (generated) |
| [FAQ](docs/FAQ.md) | Results that look wrong and what to do — the answers Claude gets from `get_faq` (generated) |

### Help & contributing

| Document | Description |
|---|---|
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Symptom by symptom, from an install that leaves nothing to an empty list |
| [Security](docs/SECURITY.md) | How the PAT is kept, what the server never does, write approval |
| [Changelog](CHANGELOG.md) | What changed in each version |
| [Contributing](docs/CONTRIBUTING.md) | Developer setup, tests, adding a tool, a recipe or an FAQ entry, building the `.mcpb` |

---

## Security

The server talks to your Cloud's PAT REST API and nothing else — no database, no browser, no saved
login. The PAT stays on your computer: Claude Desktop keeps it encrypted with a key of your
operating system and hands it only to this extension. The server never writes it to a file, a log
or a tool result. Details: [Security](docs/SECURITY.md).

---

<details>
<summary><b>For developers</b> — run from a clone, tests, project layout</summary>

<br>

```powershell
cd cloud-mcp
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest      # offline: no address or PAT needed
```

The server reads its settings from the environment only — the MCP client's `env` block or your
shell ([Configuration](docs/CONFIGURATION.md)).

| Path | What it is |
|---|---|
| `server.py` | The whole server: one FastMCP file, stdio transport |
| `connector/` | What customers see before sign-in: the PAT article snapshot, what is generated from it, and the extension's icon |
| `scripts/` | Generators of the docs, the `.mcpb` build, the API spec snapshot |
| `tests/` | Offline tests: the Cloud is a mock transport checked against the Cloud's API spec |
| `docs/` | The guides above |

Everything else: [Contributing](docs/CONTRIBUTING.md).

</details>

---

## License

[Apache License 2.0](LICENSE)
