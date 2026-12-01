# CLAUDE.md — google-workspace-mcp-kernel

Guidance for Claude Code / agents working in this repo.

## What this repo is

The shared Google Workspace API kernel: pure-stdlib wrapper modules
(Drive/Gmail/Docs/Sheets/Calendar/Contacts/Maps) + an MCP server. It is a
**library + MCP server**; the MCP server also runs locally as a launchd daemon
from a `main`-pinned deploy clone. Consumers (`google-contact-sync`,
`athenaeum-adapters`) `pip install` this kernel from `@main`.

## Strategy tier

**T1 — referral machinery.** The Google Workspace access layer the referral stack
depends on.

Band rationale: `code-workspace-config/docs/strategy/portfolio.md`. Canonical
strategy: `code-workspace-config/docs/strategy/README.md`. Strategy is stated in
prose there and nowhere else — do not restate or paraphrase it here.

## Layout

```
src/google_workspace_mcp_kernel/   # the package (src-layout, hatchling)
  *_wrapper.py                     # the API wrappers (also standalone CLIs)
  google_auth_errors.py            # shared structured_error helper
  _google_oauth.py                 # shared OAuth / token-cache / 1Password helpers (private)
  op_subprocess.py                 # bounded `op` runner + 1Password item reads
  mcp_server.py                    # MCPServer (mcp 2.x) server; main() = console entry point
  config.json                      # MCP tool enable/disable (shipped in the wheel)
tests/                             # hermetic (mock/cache) tests — no live creds
start-mcp.sh                       # launchd entrypoint for the MCP daemon (deploy clone)
install-daemon.sh                  # renders + loads the daemon's launchd plist
deploy-guard.sh / install-deploy-guard.sh  # drift guard + its periodic agent
```

## Public surface — do not break

Downstream repos depend on **exactly** these contacts-wrapper names:
`get_access_token`, `people_request`, `PEOPLE_API`, `PERSON_FIELDS`. Treat them
as a stable API. The wrappers are an **extraction, not a rewrite** — preserve
existing behavior and names; keep diffs minimal.

## Import discipline

The OAuth wrappers import their sibling `google_auth_errors` with a dual-mode
guard so they work in all three contexts:

```python
try:
    from .google_auth_errors import structured_error   # package import
except ImportError:
    from google_auth_errors import structured_error    # standalone-script run
```

- Package import (`from google_workspace_mcp_kernel import ...`) → relative wins.
- Standalone CLI (`python3 <wrapper>.py`) or the MCP server's subprocess shell-out
  → bare fallback resolves via `sys.path[0]` (the script's own dir).

The MCP server shells out to each wrapper as `python3 <wrapper>.py` (see
`_run_wrapper`). Keep that contract when editing wrapper CLIs.

**Error contract.** A wrapper reports any failure as ONE `structured_error` JSON
object (`error` + `error_code`) on **stdout** and exits non-zero; `log()` lines
go to stderr. On a non-zero exit `_run_wrapper` surfaces that JSON error and
only falls back to stderr (a traceback) when stdout holds no JSON `error`.

## Auth

Google OAuth creds live in 1Password vault `Agent Tools`, read via the `op` CLI.
No secrets in the repo. See README.md → Auth model for item names and the token
cache. Never hardcode client IDs, secrets, or refresh tokens — resolve via `op`.

## Branch / promotion

`develop → main`, fast-forward. Consumers pin `@main`. Agent PRs target
`--base develop`. See README.md → "Did my fix actually deploy?" for the
installed-source-vs-main verification recipe.

## Tests / CI

`pytest -v` must stay green offline (no network, no `op`). The MCP-server test
`importorskip`s `mcp`; CI installs `.[dev]` (which includes `mcp`) so it runs.
Run `ruff check .` + `pytest` before pushing.
