# Claude Code setup

Claude Code — the terminal app and the Claude Code extension for VS Code — runs the server from a
clone of this repository. Both read the same configuration, so one registration serves the CLI,
the VS Code extension and Claude Desktop's Code tab.

> **Coming:** a Claude Code plugin — two commands to install, the address asked once, the PAT kept
> in the operating system's password manager. Until then, register the server by hand as below.

## What you'll need

- [Claude Code](https://code.claude.com/docs) (`claude --version` answers).
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/) (`uv --version` answers). Unlike
  Claude Desktop, Claude Code does not bring it.
- git.
- Your Cloud portal's address and a PAT of your own account: [Authentication](AUTHENTICATION.md).

## Register the server

1. Clone the repository wherever you keep code:
   ```powershell
   git clone https://github.com/yourbourse/cloud-mcp.git
   ```
2. Register the server for your user (every project), with the full path of your clone:
   ```powershell
   claude mcp add-json -s user your-bourse-cloud '{
     "command": "uv",
     "args": ["run", "--directory", "<path-to>/cloud-mcp", "server.py"],
     "env": {
       "YB_CLOUD_BASE_URL": "https://<your-cloud-host>",
       "YB_CLOUD_PAT_TOKEN": "<your-PAT>",
       "YB_CLOUD_FILES_DIR": "<a folder for Excel files>"
     }
   }'
   ```
   `uv` creates the server's environment on the first start (a Python and the dependencies, from
   PyPI). `YB_CLOUD_FILES_DIR` is optional; every setting: [Configuration](CONFIGURATION.md).
3. Start a new Claude Code session (or run `/mcp` and reconnect) and check: `claude mcp get
   your-bourse-cloud` says **Connected**.

**The PAT sits in plain text** in `~/.claude.json` with this registration. Give it a near expiry
date and revoke it when you stop: [Security](SECURITY.md).

## Check that it works

Ask _"Which bridges and gateways do I have in Your Bourse Cloud?"_ and allow `get_bridges`. In Claude
Code the server's instructions reach the model too, so it knows to ask `get_recipe` for a
multi-step task.

## Update

```powershell
git -C <path-to>/cloud-mcp pull
```
then `/mcp` → reconnect in each open session. `uv` updates the environment by itself when the
dependencies changed.

## Copilot in VS Code

GitHub Copilot reads its own `mcp.json`, not Claude Code's configuration. The same `command`,
`args` and `env` work there, under `servers` (VS Code's MCP documentation has the file's format).

## Where next

- [Getting started](GETTING_STARTED.md#first-connection)
- [Troubleshooting](TROUBLESHOOTING.md)
