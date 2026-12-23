# Getting started

From nothing to the first answer from your Cloud, in about ten minutes.

## Prerequisites

- **An AI app:** [Claude Desktop](https://claude.ai/download) (the easiest), or Claude Code — the
  terminal or its VS Code extension.
- **Your Cloud portal's address** — the one you open in a browser to log in.
- **A personal access token (PAT) of your own account** in that Cloud, with a role that reaches the
  components you want Claude to work with. How: [Authentication](AUTHENTICATION.md).
- **Network access to GitHub and PyPI** on the first install: Claude Desktop downloads a Python
  and the server's dependencies once (about 50 MB).

Windows and macOS are verified.

## Install

| You use | Do this |
|---|---|
| Claude Desktop | Install the `.mcpb` extension: [Claude Desktop setup](CLAUDE_DESKTOP_SETUP.md) |
| Claude Code (terminal or VS Code) | Register the server once: [Claude Code setup](CLAUDE_CODE_SETUP.md) |

## First connection

Start a new chat and ask:

1. _"Which bridges and gateways do I have in Your Bourse Cloud?"_ — Claude asks to use
   `get_bridges`; allow it. A list means the address and the PAT work.
2. _"What can you do in my Your Bourse Cloud?"_ — Claude tells you the areas it covers. For the
   tasks it can walk you through step by step, ask _"Which recipes do you have for my Your Bourse
   Cloud?"_ (`get_recipe`).

If the first answer is an error or an empty list, see [Troubleshooting](TROUBLESHOOTING.md): an
empty list usually means the PAT's role reaches no component of that kind.

## Good habits

- **Allow writes one call at a time.** For a tool that changes your Cloud, choose to allow it once
  rather than always. In Claude Desktop you set this for all tools at once, and the chat has to be in
  **Manual** mode: [Tool permissions](CLAUDE_DESKTOP_SETUP.md#tool-permissions).
- **Read the plan before you say yes.** Before a change that goes live at once or cannot be undone,
  Claude is told to show you what changes and to wait for your yes. If it does not, stop it and ask
  for the plan.
- **Start on a test Cloud if you have one,** or with a PAT that can only view. The server does exactly what your PAT allows, on whichever Cloud its
  address points to.
- **Use your own PAT** and revoke it when you stop using the server.

## Where next

- [Tools reference](TOOLS.md) — every tool and its arguments
- [Recipes](RECIPES.md) — the multi-step tasks Claude is guided through
- [Configuration](CONFIGURATION.md) — every setting
- [Security](SECURITY.md) — how the PAT is kept
