# Claude Desktop setup

The server comes as a Claude Desktop extension: one `.mcpb` file, one form. No Python, no config
file to edit.

## What you'll need

- [Claude Desktop](https://claude.ai/download), signed in.
- Your Cloud portal's address and a PAT of your own account: [Authentication](AUTHENTICATION.md).
- Network access to GitHub and PyPI for the first install (see step 3).

## Install the extension

1. **Download the file:** [your-bourse-cloud.mcpb](https://github.com/yourbourse/cloud-mcp/releases/latest/download/your-bourse-cloud.mcpb)
   — always the latest version. Older ones are in the
   [releases](https://github.com/yourbourse/cloud-mcp/releases).
2. **Open Claude Desktop → Settings → Desktop app. At the bottom of that page, choose Manage next
   to Extensions, and drag the file onto the page that opens.** Confirm the install when Desktop
   asks. The extension is not signed yet, and Desktop says so.
   - **Extensions** is a row of the **Desktop app** page, not an item of the Settings list.
   - The **Plugins** page is not the place: its **Add → Upload plugin** takes another kind of
     file (a `.zip` or `.plugin` archive), not the `.mcpb`.
   - An older Claude Desktop has the page at **Settings → Extensions**.
   - The menu path **Advanced settings → Install Extension…** may also work. In our tests it twice
     installed nothing until Desktop was restarted, while dragging the file always worked.
3. **Wait for the first install.** Desktop prepares the server's environment: it uses the `uv` it
   finds on your computer, or downloads its own from GitHub, and `uv` downloads a Python and the
   server's dependencies from PyPI — about 50 MB, usually under a minute. Later starts need no
   network for this.
4. **Fill in the form** (Desktop opens it, or choose **Configure** on the extension):

   | Field | What to enter |
   |---|---|
   | **Your Bourse Cloud address** | The portal's address as your browser shows it. A path after the host (such as `/dashboard`), a missing `https://` or quotes around it are fine: the server corrects them each time it starts, and its log says how ([Configuration](CONFIGURATION.md#startup-lines)). The form keeps the address as you typed it — that is expected. |
   | **Personal access token** | Your own PAT. Desktop stores it encrypted; it is never shown again. |
   | **Folder for files** | Where Excel exports go and where a file you name for an import is looked for. Leave it for your Downloads folder. The connector works only with files in this folder and its subfolders: a path elsewhere is refused, and nothing is read, written or sent. |
   | **Read-only mode** | Tick it when you only need to look at reports and settings: Claude is then offered no tool that changes your Cloud. Leave it unticked to make changes through Claude. |

5. **Enable the extension.** It stays disabled until the form is complete — flip its toggle on.

## Check that it works

In a new chat ask _"Which bridges and gateways do I have in Your Bourse Cloud?"_ and allow the
`get_bridges` call. A list means you are connected. Errors and empty lists:
[Troubleshooting](TROUBLESHOOTING.md).

## Tool permissions

**Keep the chat in Manual mode when you change your Cloud.** The mode switch is at the bottom right
of the chat's input box, next to the model. In **Auto** mode Desktop runs the extension's tools
without asking you, the ones that change your Cloud included, whatever the settings below say. Look
at the switch each time you start a chat.

In Manual mode Claude Desktop asks you before Claude uses a tool. How often it asks is yours to set,
on the extension's own page: **Settings → Plugins → Your Bourse Cloud**, under **Tool permissions**, below
the form.

Desktop sorts the extension's tools into two groups and shows how many each holds:

| Group | What its tools do | Our advice |
|---|---|---|
| **Read-only tools** | List and read: bridges, liquidity providers, symbols, settings, reports. Nothing in your Cloud changes. | **Always allow** — Claude reads without asking. |
| **Write/delete tools** | Change your Cloud — a setting, a symbol, a liquidity provider started or stopped — or save a file to your computer, such as an Excel export. | **Needs approval** — Claude shows each call and waits for you. |

- **One setting covers a whole group.** Open a group to see its tools, each by a name that starts
  with its area ("Bridges: …", "Liquidity providers: …"), and to set a single tool on its own.
- **With Read-only tools on Always allow**, a question that only reads — the one above, a report —
  is answered without a prompt.
- **Keep Write/delete tools on Needs approval.** A prompt is your chance to read what Claude is
  about to change. What a call can change at all is still set by your PAT's role.

## Change the address or the PAT

**Settings → Desktop app → Extensions → Your Bourse Cloud → Configure**, change the field, **Save**,
then turn the extension off and on. Do this when your PAT expires or you issue a new one.

## Update to a new version

**Uninstall** the extension first (Settings → Desktop app → Extensions → Your Bourse Cloud →
Uninstall), then [download](#install-the-extension) and install the new file and fill in the form again: have your PAT at hand, or issue a
new one. Desktop does not install a file over one with the same version number.

## Remove it

Settings → Desktop app → Extensions → Your Bourse Cloud → **Uninstall**. Installed again, the
extension starts with an empty form. Revoke the PAT in the portal too if you no longer use it —
that is what makes it unusable everywhere.

## Where next

- [Getting started](GETTING_STARTED.md#first-connection) — the first questions to ask
- [Troubleshooting](TROUBLESHOOTING.md) — install problems, 405 errors, empty lists, where the logs are
- [Security](SECURITY.md) — how Desktop keeps the PAT
