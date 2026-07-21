#!/usr/bin/env bash
# launchd entry point for the google-workspace MCP daemon (deploy clone).
# Loads OP_SERVICE_ACCOUNT_TOKEN from the login Keychain (so `op` can resolve
# Google OAuth creds), then execs the installed console script, which serves
# the FastMCP app over streamable-HTTP on 127.0.0.1:9848.
#
# This deploy clone is pinned to google-workspace-mcp-kernel@main. To ship a
# kernel fix to the live daemon: promote develop->main, then in this dir run
#   git pull --ff-only && ./.venv/bin/pip install -q '.[mcp]'
# and restart the launchd job (com.google-workspace-mcp).

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] && command -v security &>/dev/null; then
  export OP_SERVICE_ACCOUNT_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
fi

DIR="$(cd "$(dirname "$0")" && pwd)"
exec "${DIR}/.venv/bin/google-workspace-mcp" "$@"
