#!/usr/bin/env bash
# =============================================================================
# Install Google Workspace MCP server as a macOS LaunchAgent.
#
# Creates ~/Library/LaunchAgents/com.google-workspace-mcp.plist so the server
# starts on login and auto-restarts if it crashes. Exposes Drive, Docs, Sheets,
# Calendar, Contacts, and Maps tools on port 9848. Available to host Claude Code,
# box-claude, and Voltaire. Tool availability controlled by config.json.
#
# Usage:
#   ./install-service.sh          # Install and start
#   ./install-service.sh uninstall # Stop and remove
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.google-workspace-mcp"
PLIST_PATH="$HOME/Library/LaunchAgents/${LABEL}.plist"
VENV_DIR="${SCRIPT_DIR}/.venv"

# ── Ensure venv exists ──────────────────────────────────────────────────────

ensure_venv() {
  if [[ ! -f "${VENV_DIR}/bin/python" ]]; then
    echo "[google-workspace-mcp] Creating venv..."
    python3 -m venv "$VENV_DIR"
  fi

  local req_hash
  req_hash=$(md5 -q "${SCRIPT_DIR}/requirements.txt" 2>/dev/null || md5sum "${SCRIPT_DIR}/requirements.txt" 2>/dev/null | cut -d' ' -f1)
  local marker="${VENV_DIR}/.req-hash"

  if [[ ! -f "$marker" ]] || [[ "$(cat "$marker")" != "$req_hash" ]]; then
    echo "[google-workspace-mcp] Installing dependencies..."
    "${VENV_DIR}/bin/pip" install -q -r "${SCRIPT_DIR}/requirements.txt"
    echo "$req_hash" > "$marker"
  fi
}

# ── Install ─────────────────────────────────────────────────────────────────

install() {
  ensure_venv

  PYTHON_PATH="${VENV_DIR}/bin/python"
  SERVER_PATH="${SCRIPT_DIR}/server.py"
  LOG_DIR="${SCRIPT_DIR}"

  # Resolve 1Password service account token.
  # Priority: env var > macOS Keychain (legacy, will be removed)
  OP_TOKEN="${OP_SERVICE_ACCOUNT_TOKEN:-}"
  if [[ -z "$OP_TOKEN" ]] && command -v security &>/dev/null; then
    OP_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
  fi
  if [[ -z "$OP_TOKEN" ]]; then
    echo "[google-workspace-mcp] WARNING: OP_SERVICE_ACCOUNT_TOKEN not resolved."
    echo "  1Password credential lookup will not work. Local creds files will be used as fallback."
    echo "  Set OP_SERVICE_ACCOUNT_TOKEN in your environment or store it in Keychain:"
    echo "    security add-generic-password -s op-box-claude -a service-account-token -w '<token>'"
  fi

  mkdir -p "$(dirname "$PLIST_PATH")"

  cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON_PATH}</string>
        <string>${SERVER_PATH}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${SCRIPT_DIR}</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:${HOME}/.local/bin</string>
        <key>HOME</key>
        <string>${HOME}</string>
        <key>OP_SERVICE_ACCOUNT_TOKEN</key>
        <string>${OP_TOKEN}</string>
    </dict>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/.server.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/.server.error.log</string>
</dict>
</plist>
EOF

  # Unload first if already loaded (ignore errors)
  launchctl unload "$PLIST_PATH" 2>/dev/null || true

  launchctl load "$PLIST_PATH"
  echo "[google-workspace-mcp] Installed and started LaunchAgent"
  echo "  Plist: $PLIST_PATH"
  echo "  Port:  9848"
  echo "  Logs:  ${LOG_DIR}/.server.log"
}

# ── Uninstall ───────────────────────────────────────────────────────────────

uninstall() {
  if [[ -f "$PLIST_PATH" ]]; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "[google-workspace-mcp] Uninstalled LaunchAgent"
  else
    echo "[google-workspace-mcp] Not installed"
  fi
}

# ── Main ────────────────────────────────────────────────────────────────────

case "${1:-install}" in
  install)   install ;;
  uninstall) uninstall ;;
  *)
    echo "Usage: $0 {install|uninstall}"
    exit 1
    ;;
esac
