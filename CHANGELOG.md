# Changelog

All notable changes to this server are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/). Versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). 0.2.0 is the first version for clients.

## [0.2.2] - 2026-12-23

The first public release.

### Added

- **Read-only mode.** A new checkbox in Claude Desktop's form, **Read-only mode** (elsewhere
  `YB_CLOUD_READ_ONLY=1`): Claude is then offered no tool that changes your Cloud, only the tools
  that read. Use it when you only look at reports and settings.
- **Security guide: text from outside your company.** Liquidity providers' reject reasons and the
  free text of FIX messages reach Claude in report results and can try to steer it; the guide says
  how to read reports safely.

### Changed

- **One file name.** The extension's file is always `your-bourse-cloud.mcpb`, so one link always
  downloads the latest version.
- **Files only in the folder for files.** Exports, backups and imports now work only with files in
  the folder for files and its subfolders. A path elsewhere - `..`, another folder, a link that
  leads out, a home path outside the folder - is refused before anything is read, written or sent.
  Choose another **Folder for files** in the form to work elsewhere. Clients without a folder for
  files (`YB_CLOUD_FILES_DIR` unset) work as before.
- **No download link in the log or the chat once the file is saved.** The server's log still has a
  line per request, now without the link's signature, and an export saved to a file no longer
  returns the link. An export you did not save still returns it, valid for one hour.
- **Token files only you can read.** A file that holds a plugin's connection token or a new personal
  access token is created readable by your user only (macOS and Linux; Windows uses the folder's
  permissions).
- **No file replaced unasked.** An export, a backup or a token file that is already there is no
  longer replaced: the tool stops before anything is sent and says so. Tools that write a file have
  a new `overwrite` option to replace it on purpose.
- **Only Excel workbooks are uploaded.** An import refuses a file that is not an `.xlsx` workbook
  before anything is sent.
- **Text starting with `=` stays text.** In the workbooks the server writes (floating-leverage
  rules, backups), such text is stored exactly as typed instead of as an Excel formula.
- **Safer export downloads.** An export's download link is fetched only over https, never from
  `localhost` or a local or private IP address, and only up to 50 MB.
- **"Current state" is saved and applied in one step, as in the portal.** A change to a bridge's
  or a FIX session set's "Current state" now goes live in one step after your yes, or is dropped
  when you say no. Claude no longer saves "Current state" on its own, which left the portal
  without its Apply button. Custom profiles can still be saved and applied later; the two save
  tools now also take the bridge or session set the profile belongs to.
- **Only what you approved goes live.** An apply now names the revision of the profile you were
  shown. If the profile changed after that - someone staged another edit, say - nothing is saved
  or applied, and Claude shows you the values again and asks again.
- **A "no" drops only Claude's own edits.** Dropping the staged edits of a profile drops every
  one of them, so Claude now stops when the profile also holds edits it did not stage itself - a
  colleague's from the portal - and takes back only its own. It drops the others only when you
  say so.
- **Help for a "Current state" with no Apply button.** Claude can explain why the portal shows
  none and how to clear it.

## [0.2.0] - 2026-12-16

The first version for clients: 131 tools for MT4 bridges and MT5 gateways, liquidity providers and
pools, FIX sessions, core symbols, floating leverage, the MT5 Coverage plugin and the reports, with
nine recipes and fourteen FAQ entries that guide Claude.

Creating an LP connector, renaming one and changing its own symbol list need a Cloud release after
v26.12.3. On an older Cloud these three tools change nothing and say so.
