#!/usr/bin/env bash
# launchd entry point for the google-workspace MCP daemon (deploy clone).
# Loads OP_SERVICE_ACCOUNT_TOKEN from the login Keychain (so `op` can resolve
# Google OAuth creds), runs the deterministic-deploy drift guard, then execs the
# installed console script, which serves the FastMCP app over streamable-HTTP on
# 127.0.0.1:9848.
#
# This deploy clone is pinned to google-workspace-mcp-kernel@main. The drift
# guard (deploy-guard.sh, sourced below) makes the manual "promote develop->main,
# then git pull + reinstall + launchctl kickstart" contract AUTOMATIC: on every
# (re)start it fast-forwards this checkout to origin/main and reinstalls the
# console script if main advanced (or aborts loudly rather than run stale/broken
# code). The periodic com.google-workspace-mcp-deploy-guard agent (installed by
# install-deploy-guard.sh) does the same on an interval and restarts this daemon,
# so a push to main is picked up without any manual step. See README.md ->
# "Daemon deploy (drift guard)".

DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] && command -v security &>/dev/null; then
  export OP_SERVICE_ACCOUNT_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
fi

# Deterministic-deploy drift guard: sync this main-pinned checkout to origin/main
# and reinstall on drift before we exec, or abort loudly on FF/install failure so
# the daemon never runs stale/split-brain code. Pre-activation (not a git
# checkout) and transient fetch failures are no-ops — see deploy-guard.sh.
if ! source "${DIR}/deploy-guard.sh"; then
  echo "start-mcp.sh: deploy-guard aborted (stale/broken deploy checkout) — refusing to start daemon" >&2
  exit 1
fi

exec "${DIR}/.venv/bin/google-workspace-mcp" "$@"
