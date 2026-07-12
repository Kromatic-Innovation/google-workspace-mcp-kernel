#!/usr/bin/env bash
# Wrapper script for launchd — loads OP_SERVICE_ACCOUNT_TOKEN from Keychain
# before starting the MCP server. Mirrors voltaire/scripts/start-voltaire.sh.

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] && command -v security &>/dev/null; then
  export OP_SERVICE_ACCOUNT_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/mcp_server.py" "$@"
