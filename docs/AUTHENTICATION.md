# Authentication

The server signs every request with a **personal access token (PAT)** of your Your Bourse Cloud
account, sent as `Authorization: Bearer <PAT>`. It can do exactly what the PAT's roles allow — no
more. There is no login or password in the server.

## Issue a personal access token

1. Log in to the Your Bourse Cloud with your regular Your Bourse account.
2. Click your login email address in the top right corner, then **Personal access tokens**
   (or open **User Management** and click **Manage** next to the client).
3. Click **Generate new token** in the top right corner of the section.
4. Fill in:
   - **Name** — anything that tells you later what the token is for, e.g. `Claude`;
   - **Roles** — the roles this token carries, chosen from the roles your user holds
     ([below](#choose-the-roles));
   - **Expiration** — the date the token stops working.
5. Click **Generate** and **copy the token now**: you will not be able to see it again after closing
   the page.

Paste it into the extension's form ([Claude Desktop](CLAUDE_DESKTOP_SETUP.md)) or your client's
configuration ([Claude Code](CLAUDE_CODE_SETUP.md)) — nowhere else, and never into a chat.

## Choose the roles

A role has two halves, both set in the portal (your login email in the top right →
**Role management**):

- **Permissions** — what the role may do: view, edit, start or stop, by area (bridges, liquidity
  providers, symbols, reports…).
- **Components** — what the role reaches: liquidity providers, MT4 bridges and MT5 gateways with
  their symbols (`*` is every symbol), MT4 security groups, liquidity pools, report groups and
  symbols, FIX servers.

A role you create reaches **only the components chosen on its page**. A role with every view
permission and no component chosen reads empty lists — no error says why. Built-in administrator
roles, such as `client-admin`, reach every component of your client.

Practical choices:

- **To let Claude read only:** a role with view permissions only (a copy of the *View only* role
  works), with every component you want Claude to see.
- **To let Claude change configuration:** add the edit permissions for those areas, and no
  others: Claude Desktop does not ask you before a change while the chat is in Auto mode
  ([Tool permissions](CLAUDE_DESKTOP_SETUP.md#tool-permissions)).
- **A gateway profile's symbol rows** are an exception: they follow the roles of the *user* who
  issued the PAT, not the PAT's own roles — see [Troubleshooting](TROUBLESHOOTING.md#a-gateway-profile-shows-no-symbol-rows).

## What reaches a PAT you already issued

| You change… | The PAT in use… |
|---|---|
| The components or permissions **inside a role** the PAT carries | follows within about 10 minutes — no new PAT needed (components are verified; permissions are expected to behave the same) |
| **Which roles your user holds** — a new role given to you | does not get it: a PAT keeps the set of roles chosen when it was issued. Issue a new PAT with that role |

## Expiry

An expired, revoked or mistyped PAT is **not** answered with `401`: the Cloud answers every call
with **`405 Method Not Allowed`**. The server reads the token's expiry date itself, so its error
names the PAT and the date it expired; at start it also notes in its log a PAT that expires within
14 days. Issue a new PAT and put it in the form or the configuration.

## Revoke a token

Click your login email address → **Personal access tokens**, then **Manage** in the token's row →
**Revoke**, and confirm. The token stops working at once. Revoke a token you no longer use, and
any token that may have been seen by someone else.

## Where the PAT is kept

| Client | Where | Protection |
|---|---|---|
| Claude Desktop (`.mcpb`) | Desktop's settings of the extension | Encrypted with a key of your operating system account |
| Claude Code (manual registration) | The client's configuration file (`~/.claude.json`) | Plain text, protected only by your user profile's file permissions |

A local window that stores the PAT in the operating system's password manager — Windows Credential
Manager, macOS Keychain — is planned for Claude Code.

## Where next

- [Troubleshooting](TROUBLESHOOTING.md) — 405 errors, empty lists
- [Security](SECURITY.md) — what the server does and does not do with the PAT
