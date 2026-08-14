# google-workspace-mcp-kernel

The shared **Google Workspace API kernel** — pure-stdlib wrapper modules for
Drive, Gmail, Docs, Sheets, Calendar, Contacts, and Maps, plus an MCP server
that exposes them to Claude Code and box-claude.

This is a **library + MCP server**, not a daemon. Downstream repos install it
from git and import the wrappers they need; the MCP server is an optional extra.

## What's in the kernel

| Module | Surface |
|--------|---------|
| `google_contacts_wrapper` | People API v1 — `get_access_token`, `people_request`, `PEOPLE_API`, `PERSON_FIELDS`, list/get/search/create/update/delete |
| `gmail_wrapper` | Gmail API — search, get, thread, drafts |
| `google_calendar_wrapper` | Calendar API — list/search/get events |
| `google_drive_wrapper` | Drive API — list/search/read/upload/move |
| `google_docs_wrapper` | Docs API — get/create/append/search |
| `google_sheets_wrapper` | Sheets API — read/write/append/tabs |
| `google_maps_wrapper` | Routes/Distance |
| `google_auth_errors` | Shared `structured_error` helper (imported by the OAuth wrappers) |
| `google_reauth` | Re-auth utility |
| `mcp_server` | MCPServer (mcp 2.x) exposing all of the above over streamable-HTTP (port 9848) |

Each wrapper is also a standalone CLI (`python3 -m google_workspace_mcp_kernel.gmail_wrapper --help`).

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
via `.github/workflows/promote-main.yml`. It verifies FF ancestry, waits for a
successful `ci.yml` (`lint-and-test`) run on `develop` for the promoted SHA,
then fast-forwards `refs/heads/main` via the GitHub refs API (never a
force-push).

Trigger it with the GitHub CLI:

```bash
gh workflow run promote-main.yml \
  --repo Kromatic-Innovation/google-workspace-mcp-kernel \
  -f reason="short reason for the audit trail"
# optionally: -f sha=<specific develop SHA> (defaults to develop tip)
```

There is no deploy-guard checkout for this repo — after a promotion, refresh
any local `main` checkout and reinstall so it stays buildable/importable:

```bash
git fetch origin main && git checkout main && git merge --ff-only origin/main && pip install -e ".[dev]"
```

## Daemon deploy (drift guard)

Two distinct things ship from this repo, and only one needs a deploy guard:

1. **The `pip install` library** (above) — downstream repos install `@main` on
   their own cadence, so there is nothing to keep in sync here. No guard.
2. **The local MCP daemon** — the FastMCP server is also run as a long-running
   macOS launchd KeepAlive service (`com.google-workspace-mcp`, port 9848) from
   a **deploy clone pinned to `main`**, exposing the tools to Claude Code,
   box-claude, and Voltaire. `start-mcp.sh` is its launchd entrypoint.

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

Install / operate the guard on the deploy host:

```bash
./install-deploy-guard.sh                 # install + load the periodic agent
./install-deploy-guard.sh uninstall       # stop + remove it
bash deploy-guard.sh --check              # read-only: pre-activation|in-sync <sha>|drift|error
bash deploy-guard.sh --sync-and-restart   # manual sync + restart (the fallback)
```

If the guard is ever intentionally *not* wired up for a given host, the manual
redeploy contract is still the one documented in `start-mcp.sh` — but the guard
above is the default, so redeploy is a decision, not silence.

## Auth model

The wrappers authenticate against **Google OAuth** credentials stored in
**1Password** (vault `Agent Tools`), read via the `op` CLI. There is one shared
OAuth client and one refresh token per Google account:

| 1Password item (vault `Agent Tools`) | Purpose | Override env |
|--------------------------------------|---------|--------------|
| `Google OAuth Client` | `client_id` + `client_secret` | `GOOGLE_1PASSWORD_CLIENT` |
| `Google OAuth Credentials` | account `1` `refresh_token` | `GOOGLE_1PASSWORD_ITEM` |
| `Google OAuth Credentials 2` | account `2` `refresh_token` | `GOOGLE_1PASSWORD_ITEM_2` |

- The vault name defaults to `Agent Tools` (`GOOGLE_1PASSWORD_VAULT`).
- Every wrapper accepts `--account 1` (primary, default) or `--account 2`
  (secondary). Field lookups are hyphen/underscore tolerant.
- Credentials are read with a single `op item get --format json` per item, then
  exchanged at `https://oauth2.googleapis.com/token` for a short-lived access
  token.
- Access tokens are cached on disk (default under the user cache dir, override
  with `GWORKSPACE_TOKEN_CACHE_DIR`), mode `0600`, with a 60-second expiry-skew
  guard. A cache hit skips the refresh round-trip entirely.
- The calendar/contacts unmapped-API-field tap appends
  `mcp-unmapped-fields.jsonl` to the same default directory, overridable
  independently with `GWORKSPACE_LOG_DIR`. It is a dev-facing coverage report
  (which upstream fields aren't mapped yet), written best-effort — a failed
  write never blocks a request.
- For non-interactive use (the MCP daemon, launchd), `op` authenticates via
  `OP_SERVICE_ACCOUNT_TOKEN`; `start.sh` loads it from the macOS Keychain
  (`op-box-claude`) before exec'ing the server.

No credentials are stored in this repo. `op` is the only credential source.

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
repo. Licensed under Apache-2.0.
