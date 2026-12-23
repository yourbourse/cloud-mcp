# Security

## What the server does and does not do

- **One transport.** The server talks to the Your Bourse Cloud's PAT REST API at the address you
  give it, and nowhere else — no database, no browser, no saved login, no other host. Of the
  address it keeps only the scheme and host.
- **Exactly the PAT's rights.** It can read and change what the PAT's roles allow and nothing more:
  the Cloud checks every call.
- **The PAT stays out of everything Claude sees.** It is never a tool argument, never in a tool
  result, never in a log line. Tool errors name the PAT's expiry date, not the token.
- **Files only in the folder for files.** In Claude Desktop, exports and imports work only with files
  in the folder for files (Downloads unless you chose another) and its subfolders. Any other path is
  refused before anything is read, written or sent, so no other file on your computer can be
  uploaded to the Cloud. Other clients set the folder with `YB_CLOUD_FILES_DIR`; without it, any
  path is used ([Configuration](CONFIGURATION.md)).
- **No file replaced unasked.** An export, a backup or a token file never replaces a file that is
  already there: the tool stops before anything is sent. Name a new file, or ask Claude to replace
  the old one (`overwrite`).
- **Only Excel workbooks are uploaded.** An import sends a file only when it is an `.xlsx`
  workbook; any other file is refused before anything is sent.
- **Workbooks hold values, not formulas.** In a workbook the server writes, text that starts with
  `=` is stored as text, exactly as typed, so opening the file in Excel runs nothing.
- **Export downloads: https, 50 MB.** An export's download link is fetched only over https and only
  up to 50 MB. A link to `localhost` or to a local or private IP address is refused. A host name is
  not looked up first, so a name that leads to a private address is not caught by this check.
- **Read-only mode, on request.** With **Read-only mode** ticked in the form (or
  `YB_CLOUD_READ_ONLY=1`), Claude is offered no tool that changes your Cloud, whatever a chat or a
  report asks of it.

## How the PAT is kept

| Client | Where | Protection |
|---|---|---|
| Claude Desktop (`.mcpb`) | Desktop's settings of the extension | Encrypted with a key of your operating system account. If your system offers no encryption, Desktop stores it in plain text and says so in its log |
| Claude Code (manual registration) | `~/.claude.json` | Plain text, protected by your user profile's file permissions |

For Claude Code a local window that keeps the PAT in the operating system's password manager —
Windows Credential Manager, macOS Keychain — is planned.

## Recommendations

- **Your own PAT, never someone else's,** issued for this use alone, with a near expiry date.
- **Only the roles the work needs:** a view-only role when Claude only reads
  ([Authentication](AUTHENTICATION.md#choose-the-roles)).
- **Allow writes one call at a time.** For a tool that changes your Cloud, allow it once, not always.
  In Claude Desktop keep the chat in **Manual** mode: in **Auto** mode every tool runs without a
  question ([Tool permissions](CLAUDE_DESKTOP_SETUP.md#tool-permissions)).
- **Use read-only mode when you only read.** Tick **Read-only mode**, or use a PAT with a view-only
  role: then nothing that Claude reads can lead to a change.
- **Start on a test Cloud if you have one.** The server does not tell a test Cloud from a production
  one.
- **Revoke the PAT** when you stop, and at once if it may have been seen.

## Text from outside your company reaches Claude

Some report fields hold text written by others, not by your staff or by Your Bourse: the reject
reasons of a liquidity provider in the Trade and Order Blotters, and the free text of FIX messages
(tag 58, `Text`). Claude reads that text as part of a result, and text written to look like an
instruction can steer it — towards a tool that changes your Cloud, for instance. So, when Claude
reads reports:

- tick **Read-only mode**, or use a PAT with a view-only role;
- keep the chat in **Manual** mode, so every change waits for your yes in Desktop's own window;
- read what a change will do before you allow it, even when the chat asked for it.

## Known limits

- The extension is not signed yet; Claude Desktop says so at install.

## Reporting a security issue

Tell the maintainers through your Your Bourse contact rather than in a public place, with what you
saw and how to repeat it.
