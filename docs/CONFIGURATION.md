# Configuration

The server reads every setting from its environment: the MCP client's `env` block, or the form of
the Claude Desktop extension, which fills the same variables. Nothing is hardcoded — there is no
default address and no default token.

## Environment variable reference

| Variable | Required | What it is |
|---|---|---|
| `YB_CLOUD_BASE_URL` | **Yes** | The address of the Cloud the PAT belongs to, as your browser shows it, e.g. `https://<your-cloud-host>`. The server always talks `https://`, to the host and port: what a copy brings along is corrected — a missing, misspelt or cut-off `https://` (`ps://`, `://`), `http://`, quotes, angle brackets or a Markdown link around the address, spaces, line breaks and backslashes in it, a path pasted from the browser (`/dashboard`), invisible characters — with a startup line naming each change |
| `YB_CLOUD_PAT_TOKEN` | **Yes** | Your personal access token ([Authentication](AUTHENTICATION.md)) |
| `YB_CLOUD_FILES_DIR` | No | The folder for files, an absolute path: a relative path given to a file tool (an export's `save_to`, an import's `file_path`, a `backup_to`) is taken inside it, and a path outside it is refused before anything is read, written or sent. Unset, a relative path is taken in the server's working directory and any path is used as given |
| `YB_CLOUD_READ_ONLY` | No | `1` or `true` (also `yes`, `on`): read-only mode — no tool that can change the Cloud is offered to the client. `0`, `false`, `no`, `off` or unset: every tool. Any other value counts as on, with a startup warning |
| `YB_CLOUD_FILES_DIR_DEFAULT` | No | Used when `YB_CLOUD_FILES_DIR` is not an absolute path. The `.mcpb` sets it to Claude Desktop's Downloads folder. Neither usable → a startup warning |
| `YB_CLOUD_PAT_TOKEN_LP` / `_ME` | No | Extra PATs for permission testing: the `as_role` argument of the LP and floating-leverage tools picks one per call |
| `YB_CLOUD_PERMISSION_TESTS` | No | `1` adds the tool `create_personal_access_token`, for permission testing: it writes a working PAT to a file in plain text, and no tool revokes one. Unset, the tool is not offered |

Without `YB_CLOUD_BASE_URL` or `YB_CLOUD_PAT_TOKEN` every API tool fails with a message naming the
missing variable, and nothing is sent. An address the server cannot read without guessing fails the
same way, naming the reason: a character no host name has (a Cyrillic, Greek, accented or
full-width letter, a comma, a bracket, a quote with no pair), a scheme other than `https://` and
`http://` (`ftp://`), a host with no domain (`<your-cloud-host>` cut to its first word), a port that
is not a number from 1 to 65535, or two addresses. The server never changes a host's own letters: a
typo in the host is yours to correct ([Troubleshooting](TROUBLESHOOTING.md#the-address-cannot-be-used)).

**Use the PAT of the same Cloud as the address.** A token of one environment against another fails
authentication in a way that looks like a tool error (`405`).

## The Claude Desktop form

| Form field | Variable |
|---|---|
| Your Bourse Cloud address | `YB_CLOUD_BASE_URL` |
| Personal access token | `YB_CLOUD_PAT_TOKEN` (stored encrypted by Desktop) |
| Folder for files | `YB_CLOUD_FILES_DIR` (Downloads unless you choose another) |
| Read-only mode | `YB_CLOUD_READ_ONLY` (`true` when ticked, `false` when not) |

## Client configuration examples

**Claude Code** (CLI, the VS Code extension and Desktop's Code tab share it) — [Claude Code setup](CLAUDE_CODE_SETUP.md):

```json
{
  "command": "uv",
  "args": ["run", "--directory", "<path-to>/cloud-mcp", "server.py"],
  "env": {
    "YB_CLOUD_BASE_URL": "https://<your-cloud-host>",
    "YB_CLOUD_PAT_TOKEN": "<your-PAT>"
  }
}
```

**From a virtual environment** instead of `uv` (after `pip install -e .` in the folder):

```json
{
  "command": "<path-to>/cloud-mcp/.venv/Scripts/python.exe",
  "args": ["<path-to>/cloud-mcp/server.py"],
  "env": { "YB_CLOUD_BASE_URL": "https://<your-cloud-host>", "YB_CLOUD_PAT_TOKEN": "<your-PAT>" }
}
```

## Startup lines

The server writes a line to its log (stderr) at start when:

- the address cannot be used — a warning naming the reason: every call fails until it is
  corrected;
- the address was corrected — the value entered, each change and the address used. Capital
  letters, a trailing `/` and the port `443` change nothing worth a line. The correction is made
  at each start and not written back: Claude Desktop's form and your `env` block keep the value
  as you entered it;
- a PAT has expired or expires within 14 days — it names the variable and the date;
- neither folder for files is an absolute path;
- read-only mode is on — and, before it, a warning when `YB_CLOUD_READ_ONLY` holds a value that is
  neither on nor off.

A line or an error that shows the address you entered leaves out its user name and password, its
query (`?…`) and its fragment (`#…`): a token or a password pasted with the address is never
repeated.

## Where next

- [Troubleshooting](TROUBLESHOOTING.md)
- [Security](SECURITY.md)
