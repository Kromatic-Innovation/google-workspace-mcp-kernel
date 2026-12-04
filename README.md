# google-workspace-mcp-kernel

The shared **Google Workspace API kernel** — pure-stdlib wrapper modules for
Drive, Gmail, Docs, Sheets, Calendar, Contacts, and Maps, plus an MCP server
that exposes them to Claude Code and box-claude.

This is a **library + MCP server**. Downstream repos install it from git and
import the wrappers they need; the MCP server is an optional extra, and it also
runs locally as a launchd daemon from a `main`-pinned deploy clone (see
"Daemon deploy (drift guard)").

## What's in the kernel

| Module | Surface |
|--------|---------|
| `google_contacts_wrapper` | People API v1 — `get_access_token`, `people_request`, `PEOPLE_API`, `PERSON_FIELDS`, list/get/search/create/update/delete |
| `gmail_wrapper` | Gmail API — list/search, get, thread, labels (list/create/add/remove/modify), drafts (new/reply/reply-all/list/get/update/delete), send (new/reply-all/with attachment), get attachment |
| `google_calendar_wrapper` | Calendar API — list calendars; list/search/get events; create/update/delete events; RSVP to an invitation |
| `google_drive_wrapper` | Drive API — list/search/get/read, upload (optionally converting to native Google formats), move, create folders, copy, trash, list/share permissions |
| `google_docs_wrapper` | Docs API — get/create/append/replace/insert/search/list |
| `google_sheets_wrapper` | Sheets API — create, read/write/append, list/add tabs, insert/delete rows and columns, formatting, column width, freeze, `batch_update` |
| `google_maps_wrapper` | Routes API — directions, distance (Maps API key, or OAuth fallback) |
| `google_auth_errors` | Shared `structured_error` helper: every wrapper reports a failure as one JSON object (`error` + `error_code`) on stdout |
| `_google_oauth` | Private: the single copy of the wrappers' OAuth credential load, token refresh, token cache and 1Password field helpers |
| `op_subprocess` | Bounded `op` CLI runner and 1Password item reads (tells a failed read apart from a missing item) |
| `google_reauth` | Re-auth utility |
| `mcp_server` | MCPServer (mcp 2.x) over streamable-HTTP (port 9848). Tool categories: `drive_*` (list/get/read/search/upload/move/create_folder/copy/trash/list_permissions/share_file), `gmail_*` (search/get/thread/labels, drafts — see the Gmail tool table below), `docs_*` (get/create/append/replace/insert/search/list), `sheets_*` (create/read/write/append/tabs, insert/delete rows and columns, format/size/freeze), `calendar_*` (calendars, list/search/get/create/update/delete events, `calendar_respond_to_event`), `contacts_*` (list/get/search/create/update/delete), `maps_*` (directions/distance). Write tools are enabled; only those in `config.json`'s `disabled_tools` (`contacts_delete`) are off. |

### Drive MCP tools

Folder, copy and trash tools (trash only: no MCP tool or wrapper subcommand permanently deletes).

| Tool | What it does |
|------|--------------|
| `drive_create_folder` | `drive_create_folder(name, parent_id="", account="1")` creates a folder (My Drive root when `parent_id` is empty); returns `id`, `name`, `webViewLink` (plus `mimeType`, `parents`) |
| `drive_copy_file` | `drive_copy_file(file_id, name="", parent_id="", account="1")` calls `files.copy` with `supportsAllDrives=true`; returns the new file's `id`, `name`, `webViewLink` |
| `drive_trash_file` | `drive_trash_file(file_id, account="1")` sets `trashed: true` through `files.update`; recoverable from the Drive trash. `files.delete` is never called. A file the account cannot edit returns a structured `permission_denied` error |

`drive_upload_file` takes `convert: bool = False` (CLI: `upload --convert`). With
`convert=true` Drive converts on upload by setting the metadata `mimeType` to the
Google-native type, and the file name drops its source extension (`Report.xlsx`
becomes `Report`). The extension is matched case-insensitively; any other extension
is an error returned before any API call. `convert=false` is unchanged.

| Source extensions | Becomes |
|-------------------|---------|
| `.xlsx` `.xls` `.csv` `.ods` | Google Sheets (`application/vnd.google-apps.spreadsheet`) |
| `.docx` `.doc` `.odt` `.txt` `.md` | Google Docs (`application/vnd.google-apps.document`) |
| `.pptx` `.ppt` `.odp` | Google Slides (`application/vnd.google-apps.presentation`) |

#### Guarded sharing

Sharing is outward-facing, so `drive_share_file` is narrow by construction: confirm
the file, recipients and role with the user first (recipients can see it is shared).

| Tool | What it does |
|------|--------------|
| `drive_list_permissions` | `drive_list_permissions(file_id, account="1")` returns `id`, `type`, `role`, `emailAddress`, `domain` for each permission (`permissions.list`, `supportsAllDrives=true`, all pages) |
| `drive_share_file` | `drive_share_file(file_id, emails, role="reader", notify=False, message="", account="1")` makes one `type=user` permission per email (`permissions.create`, `supportsAllDrives=true`). `role` is `reader`, `commenter` or `writer`. `notify=False` sends `sendNotificationEmail=false`; `message` is sent as `emailMessage` only when `notify` is true |

Refused before any API call, with nothing shared (CLI: `share --email ... --role ...`, no type flag exists):
`owner` or any other role, `anyone` / `anyoneWithLink` / `domain` / `group` entries in `emails`
(and anything else that is not a plain `name@domain.tld` address), and an empty list. There is
no public-link or domain sharing, ownership transfer, or permission removal.

### Gmail MCP tools

No Gmail MCP tool sends mail. The wrapper's `send-*` subcommands stay CLI-only.
The three draft-creating tools take `attachments` (local paths; content type
guessed; 24 MB total at most). A missing path or an oversize total fails before
any API call.

| Tool | What it does |
|------|--------------|
| `gmail_search_messages` | Search with Gmail operators; returns id, threadId, from, subject, date, snippet |
| `gmail_get_message` | One message by id. `format="full"` (default) returns summary fields plus decoded `body_text` (plain part, or tag-stripped HTML), `truncated` and `attachments` (`filename`, `mimeType`, `size`, `attachmentId`); other formats return the raw payload. `max_body_chars` caps `body_text` (default 20000) |
| `gmail_get_thread` | Every message in the thread of a message id (header summaries). `include_bodies=true` adds decoded `body_text` and `truncated` per message, capped by `max_body_chars` |
| `gmail_list_labels` | All labels for the account |
| `gmail_create_draft` | New draft (plain text plus optional HTML part); URLs stored verbatim. `attachments` = local paths |
| `gmail_draft_reply` | Reply draft inside the parent's thread (`threadId`, `In-Reply-To`, full `References` chain, `Re:` subject); optional HTML part; `attachments` |
| `gmail_draft_reply_all` | Reply-all draft inside the parent's thread; extra `cc`/`bcc`, `allow_self`, `attachments` |
| `gmail_get_attachment` | Save one attachment into `save_dir` under its sanitized original name (never overwrites: `name-1.ext`); returns `path`, `size`, `mimeType`, never bytes |
| `gmail_list_drafts` | List drafts (Gmail search `query`, `limit`); `draft_id`, `message_id`, `threadId`, `to`, `subject`, `snippet` each |
| `gmail_get_draft` | One draft: those fields plus `cc`, `bcc` and decoded `body_text` |
| `gmail_update_draft` | Replace body / subject / recipients in place; `None` keeps a field, the thread, reply headers and attachments are kept. A new `body` without `body_html` drops the old HTML part |
| `gmail_delete_draft` | Delete one draft by draft id (drafts only; never sent or received mail) |
| `gmail_create_label` | Create a label; returns it with its `id` |
| `gmail_modify_labels` | Add and remove labels on one message in one call, by name or id. Archive = `remove=["INBOX"]`, mark read = `remove=["UNREAD"]`. Unknown label → error naming it |

Each wrapper is also a standalone CLI (`python3 -m google_workspace_mcp_kernel.gmail_wrapper --help`).

### Docs MCP tools

In-place editing, added alongside `docs_get_document` / `docs_create_document` / `docs_append_to_document`.

| Tool | What it does |
|------|--------------|
| `docs_replace_text` | `document_id, find, replace, match_case=True, account="1"`. One `replaceAllText` batchUpdate; returns `occurrencesChanged`. Zero matches returns `occurrencesChanged: 0` plus a `warning` field (not an error). Fills template placeholders such as `{{date}}` |
| `docs_insert_text` | `document_id, text, index=None, after_heading=None, account="1"`. Exactly one of `index` / `after_heading` is required. `after_heading` adds the text as its own `NORMAL_TEXT` paragraph at the end index of the first paragraph styled `HEADING_1`..`HEADING_6` whose text matches (a body paragraph with the same text is ignored), so it never merges into the heading or the next paragraph; `index` inserts the text exactly as given. Returns `insertedAt`. An `index` outside the body returns an error that names the document's end index |

Out of scope: text styling, tables, images, suggestions mode, comments.

### Sheets MCP tools

Structure tools use `spreadsheets.batchUpdate` through the wrapper's
`batch_update(spreadsheet_id, requests)` helper (returns `replies`). `sheet`
is a tab name or a numeric sheetId; an unknown tab fails with an error that
lists the available tab names. Indexes are 0-based.

| Tool | What it does |
|------|--------------|
| `sheets_insert_dimension` | Insert `count` (default 1) `ROWS` or `COLUMNS` at `start_index`; `inherit_from_before` (default true) picks which neighbour's formatting is copied |
| `sheets_delete_dimension` | Delete the half-open range `[start_index, end_index)` of `ROWS` or `COLUMNS` (destructive) |
| `sheets_format_range` | One `repeatCell` over an A1 range (tab names may be quoted, e.g. `'Read me'!A1:B2`). Params: `bold`, `italic`, `text_color`, `background_color` (`#RRGGBB`; invalid hex is an error), `number_format` (pattern, sent as type `NUMBER`), `wrap` (true = `WRAP`, false = `OVERFLOW_CELL`), `horizontal_alignment` (`LEFT`/`CENTER`/`RIGHT`). The `fields` mask lists only what you pass, so `bold=true` alone resets nothing else |
| `sheets_set_dimension_size` | Column width or row height in pixels for `[start_index, end_index)` (`updateDimensionProperties`) |
| `sheets_freeze` | Frozen `rows` and/or `columns` (`updateSheetProperties`; only the passed counts are in the mask; `0` unfreezes) |
| `sheets_write` | New `expand_grid` (default false): if the target range ends past the grid, first appends exactly the missing rows/columns, then writes. On a 28-column grid, `AC1` appends 1 column and `AD1` appends 2. Without it, a write past the edge still fails as before |

### Calendar MCP tools

| Tool | What it does |
|------|--------------|
| `calendar_respond_to_event` | `(event_id, response, calendar_id="primary", comment="", notify=True, account="1")` — set this account's RSVP (`accepted`, `declined` or `tentative`; anything else is refused before any API call). Reads the event, edits only the attendee entry with `self: true` (`responseStatus`, plus `comment` when given) and PATCHes `{"attendees": [...]}` with every other attendee unchanged. `notify` maps to `sendUpdates=all` (true) or `none` (false). Not an attendee → structured error, no PATCH. |

## Consume model (downstream repos)

Install directly from git — no PyPI release:

```bash
pip install "git+https://github.com/Kromatic-Innovation/google-workspace-mcp-kernel@main"
```

Then import the wrapper you need. Example (the `contact-athenaeum-sync` consumer):

```python
from google_workspace_mcp_kernel import google_contacts_wrapper as contacts

token = contacts.get_access_token(account="1")
resp = contacts.people_request("GET", f"{contacts.PEOPLE_API}/people/me/connections",
                               params={"personFields": contacts.PERSON_FIELDS})
```

The pure kernel has **no runtime Python dependencies** (stdlib `urllib`/`json`/
`subprocess` only; credentials come from the 1Password `op` CLI). To also run the
MCP server, install the `mcp` extra:

```bash
pip install "git+https://github.com/Kromatic-Innovation/google-workspace-mcp-kernel@main#egg=google-workspace-mcp-kernel[mcp]"
google-workspace-mcp   # console entry point → mcp_server.main()
```

## Deploy / promotion model

Development flows `develop → main`. **Consumers pin `@main`** — `main` is the
released baseline, `develop` is integration. Promotion is fast-forward
`develop → main` (no separate `staging` for this library repo).

### "Did my fix actually deploy?" — verify installed source == `main` tip

Because consumers pin `@main`, a fix only reaches a consumer after the consumer
re-installs. To confirm the installed distribution matches the current `main`:

```bash
# 1. The commit pip recorded for the installed dist (PEP 610 direct_url.json).
python -c "import importlib.metadata, json; \
  d = importlib.metadata.distribution('google-workspace-mcp-kernel'); \
  print(json.loads(d.read_text('direct_url.json'))['vcs_info']['commit_id'])"

# 2. The current main tip on GitHub.
git ls-remote https://github.com/Kromatic-Innovation/google-workspace-mcp-kernel main
```

If the two commit SHAs match, the installed source **is** `main`. If they differ,
the consumer is running stale source — re-run the `pip install ...@main` (add
`--force-reinstall --no-deps` to defeat pip's cache) and re-compare.

`pip show google-workspace-mcp-kernel` shows the package `Version` and install
location but **not** the git commit — always use the `direct_url.json` check
above for the source-identity question.

## Promoting to main

Promotion is a deliberate, human-triggered `develop → main` fast-forward run
via `.github/workflows/promote-main.yml`, which calls code-workspace-config's
shared promote workflow. It verifies FF ancestry, requires the `CI Required`
check (the aggregate over `ci.yml`'s `lint-and-test`) to be green on the
promoted SHA, then fast-forwards `refs/heads/main` via the GitHub refs API
(never a force-push).

Trigger it with the GitHub CLI:

```bash
gh workflow run promote-main.yml \
  --repo Kromatic-Innovation/google-workspace-mcp-kernel \
  -f reason="short reason for the audit trail"
# optionally: -f sha=<specific develop SHA> (defaults to develop tip)
```

The library itself has no deploy guard (the MCP daemon's deploy clone does —
see below). After a promotion, refresh any local `main` development checkout
and reinstall so it stays buildable/importable:

```bash
git fetch origin main && git checkout main && git merge --ff-only origin/main && pip install -e ".[dev]"
```

## Daemon deploy (drift guard)

Two distinct things ship from this repo, and only one needs a deploy guard:

1. **The `pip install` library** (above) — downstream repos install `@main` on
   their own cadence, so there is nothing to keep in sync here. No guard.
2. **The local MCP daemon** — the MCP server is also run as a long-running
   macOS launchd KeepAlive service (`com.google-workspace-mcp`, port 9848) from
   a **deploy clone pinned to `main`**, exposing the tools to Claude Code,
   box-claude, and Voltaire. `start-mcp.sh` is its launchd entrypoint, and
   `install-daemon.sh` installs the job (see below).

Because the daemon runs a **non-editable** console script (`pip install '.[mcp]'`
into `.venv/`), a `git pull` alone does *not* update the running code — a
reinstall + restart is required. Previously that was a manual checklist
(promote `develop→main`, then `git pull` + reinstall + `launchctl kickstart`);
forget it and the daemon silently serves stale code. `deploy-guard.sh` makes it
deterministic (matching the pattern in hestia, voltaire, and apollo-enrich):

- **On every (re)start**, `start-mcp.sh` sources `deploy-guard.sh`: it
  fast-forwards the deploy checkout to `origin/main` and reinstalls the console
  script if `main` advanced, or **aborts loudly** (guard log +
  `.deploy-guard.log`) and refuses to start rather than run stale/split-brain
  code. Transient `git fetch` failures and a not-yet-repointed checkout
  (pre-activation) are safe no-ops. The "synced+built to commit X" marker lives
  at `.venv/.deploy-sha`.
- **Periodically**, the `com.google-workspace-mcp-deploy-guard` LaunchAgent
  (installed by `install-deploy-guard.sh`, default every 300 s) runs
  `deploy-guard.sh --sync-and-restart`, which does the same sync and then
  `launchctl kickstart`s the daemon so a push to `main` is reflected **within
  one check cycle, with no manual step**.

Install the daemon itself on the deploy host with `install-daemon.sh`. It
renders `~/Library/LaunchAgents/com.google-workspace-mcp.plist` (RunAtLoad +
KeepAlive, `/bin/bash $LOCAL_DEPLOYS_DIR/google-workspace-mcp-kernel/start-mcp.sh`,
logs `.server.log` / `.server.error.log` in the deploy dir, mode 0644). The plist
holds no secrets, because `start-mcp.sh` loads `OP_SERVICE_ACCOUNT_TOKEN` from
the login Keychain at start.
`LOCAL_DEPLOYS_DIR` defaults to `~/local-deploys`.

```bash
./install-daemon.sh --print     # render the plist to stdout; touches nothing
./install-daemon.sh             # install + load
./install-daemon.sh uninstall   # stop + remove
```

Install / operate the guard on the deploy host:

```bash
./install-deploy-guard.sh                 # install + load the periodic agent
./install-deploy-guard.sh uninstall       # stop + remove it
bash deploy-guard.sh --check              # read-only: pre-activation|in-sync <sha>|drift|error|editable
bash deploy-guard.sh --sync-and-restart   # manual sync + restart (the fallback)
```

If the guard is ever intentionally *not* wired up for a given host, the manual
redeploy contract is still the one documented in `start-mcp.sh` — but the guard
above is the default, so redeploy is a decision, not silence.

## Auth model

The wrappers authenticate against **Google OAuth** credentials kept in a
**1Password** vault and read via the `op` CLI. There is one shared OAuth client
and one refresh token per Google account. Which vault and which items are read
is set by environment variables; the built-in defaults (in
`src/google_workspace_mcp_kernel/_google_oauth.py`) match the maintainer's own
setup, so set these on any other host:

| Env var | Names the 1Password... | Holds |
|---------|------------------------|-------|
| `GOOGLE_1PASSWORD_VAULT` | vault | the items below |
| `GOOGLE_1PASSWORD_CLIENT` | OAuth client item | `client_id` + `client_secret` |
| `GOOGLE_1PASSWORD_ITEM` | account `1` item | `refresh_token` |
| `GOOGLE_1PASSWORD_ITEM_2` | account `2` item | `refresh_token` |

- Every wrapper accepts `--account 1` (primary, default) or `--account 2`
  (secondary). Field lookups are hyphen/underscore tolerant.
- Credentials are read with a single `op item get --format json` per item, then
  exchanged at `https://oauth2.googleapis.com/token` for a short-lived access
  token.
- Access tokens are cached on disk (default `~/.cache/gworkspace/`, override
  with `GWORKSPACE_TOKEN_CACHE_DIR`), mode `0600`, with a 60-second expiry-skew
  guard. A cache hit skips the refresh round-trip entirely. Maps does not use
  the cache; it refreshes on each call.
- The calendar/contacts unmapped-API-field tap appends
  `mcp-unmapped-fields.jsonl` to the same default directory, overridable
  independently with `GWORKSPACE_LOG_DIR`. It is a dev-facing coverage report
  (which upstream fields aren't mapped yet), written best-effort — a failed
  write never blocks a request.
- For non-interactive use (the MCP daemon, launchd), `op` authenticates via
  `OP_SERVICE_ACCOUNT_TOKEN`; `start-mcp.sh` loads it from a macOS Keychain
  generic-password entry before exec'ing the server. The entry is located by
  `GWMK_KEYCHAIN_SERVICE` (service name) and `GWMK_KEYCHAIN_ACCOUNT` (account
  name); set both on a new host.

No credentials are stored in this repo. `op` is the credential source, with two
exceptions that let a caller skip it:

- **Contacts** uses `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` and
  `GOOGLE_OAUTH_REFRESH_TOKEN` (`GOOGLE_OAUTH_REFRESH_TOKEN_2` for account 2)
  when all three are set, so a caller can resolve credentials once and avoid
  calling `op` on every invocation.
- **Maps** authenticates Routes calls with a Maps API key when one is
  configured. It reads `GOOGLE_MAPS_API_KEY` first, then the `credential` field
  of the 1Password item named by `GOOGLE_MAPS_1PASSWORD_ITEM`. With no key,
  it falls back to the OAuth credentials above.

### macOS TCC consent prompt ("...would like to access data from other apps")

On macOS this server's interpreter can trigger a Transparency, Consent, and
Control (TCC) prompt reading `"python3.11 would like to access data from
other apps"`. What's established (issue #52):

- **The binary named is `.venv/bin/python3.11`, the venv interpreter — not
  `op`.** TCC attributes a prompt to the *responsible process*, which for a
  short-lived `op` child is the parent that spawned it. `op` is what touches
  the protected resource; the venv Python is what macOS names.
- **The protected resource is the 1Password desktop app's group container.**
  `op` reads it to discover desktop-app integration settings, which is on by
  default.
- **The remedy is removing the access need, not granting the consent.**
  Setting `OP_LOAD_DESKTOP_APP_SETTINGS=false` turns off that discovery read
  so `op` never touches the container. `op_subprocess.run_op()` now sets this
  for every `op` child it spawns (unless the parent environment already sets
  it explicitly — an operator debugging desktop-app integration can still
  turn it back on), so the flag holds regardless of which entrypoint invoked
  the wrapper and survives a venv rebuild. The daemon's shell entrypoint
  (`start-mcp.sh`) also exports it directly,
  as defense-in-depth for anything that shells out to `op` before Python is
  running.
- **If you still see the prompt**, it means some code path is invoking `op`
  without going through `run_op()` and without the env var set. Denying the
  dialog is safe once the flag is in effect — nothing in this server's normal
  operation needs the desktop-app container.

**What is NOT verified from a non-macOS environment**, and should not be
treated as established until someone confirms it on the actual host:

- The exact TCC service name, which only Console.app's TCC subsystem log can
  show (correlating the prompt to a specific syscall/path).

**Ruled out on the host (issue #54):** recreating the venv does not change the
binary TCC evaluates. `python -m venv` creates `.venv/bin/python3.11` as a
*symlink* to the pyenv interpreter (`~/.pyenv/versions/3.11.15/bin/python3.11`,
ad-hoc signed). A fresh venv gets a new symlink inode, but the resolved Mach-O
is the same file (same inode) as the deploy venv's, so a rebuild alone cannot
invalidate a prior grant. What *would* present a new binary is a Python
upgrade (a new pyenv version). A fresh venv clean-installed from `develop`,
with `OP_LOAD_DESKTOP_APP_SETTINGS` explicitly unset in the caller's
environment, ran both `gmail_wrapper.py` and `google_calendar_wrapper.py`
directly to completion with no consent dialog.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest -v          # offline — hermetic, no live Google credentials required
```

Tests are mock/cache-based and pass without network or `op`. CI (`.github/
workflows/ci.yml`) runs `ruff check` + `pytest` on PRs to `develop` and pushes
to `develop`/`main`.

## Attribution

Extracted from
[`Kromatic-Innovation/code-workspace-config`](https://github.com/Kromatic-Innovation/code-workspace-config)@`5f63edea75dafabc9d5279f71c938eccd4c29e3e`
(#1105, part of the #1035 monorepo-decompose epic). Prior history lives in that
repo. Proprietary — copyright Kromatic Innovation, all rights reserved (see `LICENSE`).
