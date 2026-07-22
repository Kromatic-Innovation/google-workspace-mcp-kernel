# AGENTS.md — google-workspace-mcp-kernel

LLM-agnostic agent guide for this repo. (Claude Code also reads `CLAUDE.md`.)

## Repo in one line

Shared Google Workspace API kernel — pure-stdlib Drive/Gmail/Docs/Sheets/
Calendar/Contacts/Maps wrappers + an MCP server. A **library + MCP server**,
not a daemon. Consumed by `contact-athenaeum-sync` (and future repos) via
`pip install ...@main`.

## Golden rules

1. **Extraction, not rewrite.** Preserve wrapper behavior and public names.
   The contacts wrapper's `get_access_token`, `people_request`, `PEOPLE_API`,
   and `PERSON_FIELDS` are a downstream API contract — do not rename or change
   their signatures without a coordinated consumer update.
2. **Minimal diffs.** Only touch what the task asks for.
3. **No secrets in the repo.** All Google credentials resolve via the 1Password
   `op` CLI (vault `Agent Tools`). See README.md → Auth model.
4. **Dual-mode imports.** Intra-kernel imports use the `try: from .x / except:
   from x` guard so wrappers work as package imports, standalone CLIs, and MCP
   subprocess shell-outs. Keep the guard when adding cross-wrapper imports.

## Consume + deploy

- Install: `pip install "git+https://github.com/Kromatic-Innovation/google-workspace-mcp-kernel@main"`.
- Promotion: `develop → main`, fast-forward. Consumers pin `@main`.
- Verify installed source == main: compare the PEP 610
  `direct_url.json` commit id against `git ls-remote ... main` (recipe in
  README.md).
- **Daemon drift guard.** The local launchd MCP daemon (deploy clone pinned to
  `main`) is kept in sync with `origin/main` by `deploy-guard.sh` — sourced by
  `start-mcp.sh` on every (re)start and run periodically by the
  `com.google-workspace-mcp-deploy-guard` agent (`install-deploy-guard.sh`). It
  reinstalls on drift or aborts loudly, never runs stale code. See README.md →
  "Daemon deploy (drift guard)". The pip-install library path needs no guard.

## Branch policy

- Feature/fix branches off `develop`; PRs target `--base develop`.
- Never target `main` directly with an agent PR.
- CI (`.github/workflows/ci.yml`) runs `ruff check` + `pytest` on PRs to
  `develop` and pushes to `develop`/`main`. Keep it green offline.

## Dependencies

- Kernel: **none** (stdlib only).
- MCP server: `mcp`, `uvicorn` — in the `[mcp]` optional extra.
- Dev: `pytest`, `ruff` (+ mcp) — in the `[dev]` extra.
