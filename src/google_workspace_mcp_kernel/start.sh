#!/usr/bin/env bash
# Wrapper script for launchd — loads OP_SERVICE_ACCOUNT_TOKEN from Keychain
# before starting the MCP server. Mirrors voltaire/scripts/start-voltaire.sh.
#
# 1Password hang hardening (google-workspace-mcp-kernel, 2026-09-07): a
# launchd-spawned `op` invoked WITHOUT a token does not fail, it BLOCKS
# FOREVER on a desktop-app approval dialog nothing can satisfy here, and BOTH
# a valid token AND OP_LOAD_DESKTOP_APP_SETTINGS=false are required to avoid
# that (host bisection, 2026-08-07) — the flag alone does not prevent the
# hang. Mirrors the same fix in start-mcp.sh (the currently-live launchd
# entrypoint); this file is a legacy single-directory wrapper, patched for
# defense-in-depth in case it is ever the one actually installed.
export OP_LOAD_DESKTOP_APP_SETTINGS=false

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] && command -v security &>/dev/null; then
  export OP_SERVICE_ACCOUNT_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/mcp_server.py" "$@"
