# Troubleshooting

## Symptom index

| Symptom | Section |
|---|---|
| Installing the `.mcpb` leaves nothing installed | [The install does nothing](#the-install-does-nothing) |
| The first install fails or hangs | [The first install needs the network](#the-first-install-needs-the-network) |
| The extension is installed but Claude has no Your Bourse tools | [The extension is disabled](#the-extension-is-disabled) |
| Every call fails: the address "cannot be used" | [The address cannot be used](#the-address-cannot-be-used) |
| A call gets no answer, or a web page answers | [The address used does not answer](#the-address-used-does-not-answer) |
| Every call fails with `405` | [Every call answers 405](#every-call-answers-405) |
| A call fails with `403` | [A call answers 403](#a-call-answers-403) |
| A list is empty, or a component you know is missing | [An empty list](#an-empty-list) |
| A gateway profile has no symbol rows | [A gateway profile shows no symbol rows](#a-gateway-profile-shows-no-symbol-rows) |
| A write runs for minutes, or Claude says it timed out | [A long write](#a-long-write) |
| An export is not where you expected | [Where files go](#where-files-go) |
| A new build will not install over the old one | [Updating](#updating) |

Claude can also answer some of these itself: when a result looks wrong, it asks the server's FAQ
(`get_faq`) — [FAQ](FAQ.md).

## Where to find the logs

Claude Desktop writes a log per MCP server, the extension's included, in its log folder:

- **Windows:** `%LOCALAPPDATA%\Claude\logs` (older installs: `%APPDATA%\Claude\logs`)
- **macOS:** `~/Library/Logs/Claude`

The server's own lines — the startup lines in [Configuration](CONFIGURATION.md#startup-lines), one
line per request — are in its log. No PAT is ever written there.

## The install does nothing

Dragging the `.mcpb` file onto the Extensions page installs it: **Settings → Desktop app**, then
**Manage** next to **Extensions** (**Settings → Extensions** in an older Claude Desktop). The menu's
**Install Extension…** twice installed nothing in our tests until Claude Desktop was restarted.
Restart Desktop and drag the file onto the page.

**Extensions** is a row at the bottom of the **Desktop app** page, not an item of the Settings
list. The **Plugins** page does not install the file: its **Add → Upload plugin** takes a `.zip` or
`.plugin` archive, not a `.mcpb`.

## The first install needs the network

On the first install Claude Desktop prepares the server's environment: a `uv` (from GitHub, unless
your computer has one), a Python and the dependencies (from PyPI) — about 50 MB. A network or proxy
that blocks GitHub or PyPI stops it. Ask for access to both, or install from a network that has it.

## The extension is disabled

The extension stays disabled until its form is complete. Open **Settings → Desktop app →
Extensions → Your Bourse Cloud → Configure**, fill in the address and the PAT, save, and turn the
toggle on.

## The address cannot be used

Every call fails with _The YB Cloud address '…' cannot be used - nothing was sent: …_, and the
server's log has a startup warning with the same reason. The server corrects what a copy brings
along — a missing, misspelt or cut-off `https://` (`ps://`, `://`), `http://`, quotes or a Markdown
link around the address,
spaces, line breaks and backslashes in it, a path, invisible characters — and its startup line says
what it changed. It refuses what it cannot correct without guessing:

| The reason names | What to do |
|---|---|
| A character and its code, such as `'с' (U+0441 CYRILLIC SMALL LETTER ES)` | A letter that looks Latin but is not — Cyrillic, Greek, accented or full-width — or a comma, a bracket, a quote with no pair. Type the address by hand with an English keyboard layout |
| A scheme, such as `ftp://` | The server talks `https://` only: enter the portal's address |
| No domain | Copy the whole address from the browser's address bar, not its first word |
| The port | A port is a number from 1 to 65535, after the host and a colon |
| No host, or two addresses | Enter exactly one address |

1. Copy the portal's address from your browser's address bar into the address field, and save.
2. Restart the server: turn the extension off and on, or restart your MCP client. If the error
   still names an earlier address, quit Claude Desktop completely and open it again.

The error shows the address as the server received it, without a user name and password, query or
fragment.

## The address used does not answer

A call fails with no answer from the Cloud (the host is not found, the connection is refused or
times out), or with an error whose text is a web page. The error names the address the server used,
and — when it corrected what you entered — your value and each change. Compare that address with
the one your browser shows when you are logged in to the portal: a typo in the host, or the address
of another site, reaches nothing or the wrong place, and the server never changes a host's own
letters.

## Every call answers 405

The Cloud answers an **invalid, revoked or expired PAT** with `405 Method Not Allowed`, not `401`.
The tool's error carries a hint: the PAT's expiry date when it is past, otherwise a reminder to check
it.

1. Check the token's expiry date and that it is not revoked: your email in the top right corner →
   **Personal access tokens**.
2. Check that the PAT belongs to the Cloud of the address — a token of one environment does not work
   on another.
3. Issue a new PAT ([Authentication](AUTHENTICATION.md)) and put it into the form (**Configure**) or
   your client's configuration; turn the extension off and on.

## A call answers 403

The PAT works; its role does not cover the call. The text of the answer says which half is missing:

- **It names a permission** (`User doesn't have required permission '…'`) — the role lacks the right
  for that action: to view, edit, start or stop that kind of component. Add it to the role.
- **`No access`** — the role does not reach that component, or the component belongs to another
  client. Choose the component on the role's page. This is also what you get for a component Claude
  has just created with a PAT whose role names its components one by one: the new one is in no list
  and cannot be changed or deleted until the role has it.

The role is edited in the portal (your login email → **Role management**); the PAT in use follows
within about ten minutes.

## An empty list

A list that comes back empty, or without a component you know exists, and with no error — bridges, gateways, LP connectors, FIX servers,
liquidity pools — almost always means **the PAT's role reaches no component of that kind**. A role
you create reaches only the components chosen on its page; permissions alone reach nothing.

1. In the portal, your login email → **Role management** → **Manage** → **Modify** on the PAT's
   role, and choose the components (for
   bridges and gateways, their symbols too; `*` is every symbol). Editing a role takes a user who
   may manage roles.
2. Ask again after a few minutes: the change reaches the PAT already in use within about ten
   minutes.
3. If you gave your **user** a new role instead, issue a **new PAT** with it: a PAT keeps the roles
   chosen when it was issued.

## A gateway profile shows no symbol rows

A bridge or gateway that `get_bridges` lists can come back from `get_bridge_configuration` with 0
symbol rows, or fewer than it has. The symbol rows follow the roles of the **user who issued the
PAT**, not the PAT's own role. Either give that user a role with this bridge and its symbols chosen
(and the liquidity pools of those symbols), or use a PAT issued under a built-in administrator role,
which reads every row — and reaches every component of your client, so weigh that first.

## A long write

A few writes wait for the Cloud to finish — applying or removing a liquidity pool's symbol
configuration, changing LP execution timeouts — up to five minutes. If Claude reports a timeout,
the write may still be running: ask Claude to read the result back before trying again.

## Where files go

An export saved under a bare file name lands in the **folder for files** of the form (Downloads
unless you chose another), and an import given a bare name is read from there. A full path must
point into that folder or one of its subfolders: any other path is refused with "outside the folder
for files", and nothing is read, written or sent. To work with files elsewhere, choose another
**Folder for files** in the extension's settings.

## Updating

Uninstall the extension, install the new file and fill in the form again
([Claude Desktop setup](CLAUDE_DESKTOP_SETUP.md#update-to-a-new-version)). Claude Desktop does not
install a file over one with the same version number.

## Where next

- [Authentication](AUTHENTICATION.md) — roles and what reaches an issued PAT
- [FAQ](FAQ.md) — the answers Claude gets from the server
