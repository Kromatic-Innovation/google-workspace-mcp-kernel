#!/usr/bin/env bash
# =============================================================================
# Install the google-workspace MCP daemon as a macOS LaunchAgent
# (google-workspace-mcp-kernel#69).
#
# Renders ~/Library/LaunchAgents/com.google-workspace-mcp.plist: a RunAtLoad +
# KeepAlive job that runs `start-mcp.sh` from the deploy clone
# ($LOCAL_DEPLOYS_DIR/google-workspace-mcp-kernel). start-mcp.sh fetches
# OP_SERVICE_ACCOUNT_TOKEN from the Keychain at start, so the plist holds NO
# secrets and is written mode 0644.
#
# The periodic drift guard is a separate agent with its own installer
# (install-deploy-guard.sh), so either can be reloaded or removed on its own.
#
# Usage:
#   ./install-daemon.sh             # install + load (default)
#   ./install-daemon.sh --print     # render the plist to stdout; touches nothing
#   ./install-daemon.sh uninstall   # stop + remove
#
# Env:
#   LOCAL_DEPLOYS_DIR   parent of the deploy clone (default: $HOME/local-deploys)
# =============================================================================

set -euo pipefail

LABEL="com.google-workspace-mcp"
PLIST_PATH="$HOME/Library/LaunchAgents/${LABEL}.plist"
LOCAL_DEPLOYS_DIR="${LOCAL_DEPLOYS_DIR:-$HOME/local-deploys}"
DEPLOY_DIR="${LOCAL_DEPLOYS_DIR}/google-workspace-mcp-kernel"
ENTRYPOINT="${DEPLOY_DIR}/start-mcp.sh"

render() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>${ENTRYPOINT}</string>
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>${HOME}</string>
        <key>LOCAL_DEPLOYS_DIR</key>
        <string>${LOCAL_DEPLOYS_DIR}</string>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:${HOME}/.local/bin</string>
    </dict>
    <key>KeepAlive</key>
    <true/>
    <key>RunAtLoad</key>
    <true/>
    <key>WorkingDirectory</key>
    <string>${DEPLOY_DIR}</string>
    <key>StandardOutPath</key>
    <string>${DEPLOY_DIR}/.server.log</string>
    <key>StandardErrorPath</key>
    <string>${DEPLOY_DIR}/.server.error.log</string>
</dict>
</plist>
EOF
}

install() {
  if [[ ! -f "$ENTRYPOINT" ]]; then
    echo "[mcp-daemon] ERROR: ${ENTRYPOINT} not found — set LOCAL_DEPLOYS_DIR to the parent of the deploy clone." >&2
    exit 1
  fi

  mkdir -p "$(dirname "$PLIST_PATH")"
  local tmp
  tmp="$(mktemp "${PLIST_PATH}.XXXXXX")"
  render > "$tmp"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$PLIST_PATH"

  # Unload first if already loaded (ignore errors), then load.
  launchctl unload "$PLIST_PATH" 2>/dev/null || true
  launchctl load "$PLIST_PATH"
  echo "[mcp-daemon] Installed MCP daemon"
  echo "  Plist: $PLIST_PATH"
  echo "  Entry: $ENTRYPOINT"
  echo "  Logs:  ${DEPLOY_DIR}/.server.log, ${DEPLOY_DIR}/.server.error.log"
}

uninstall() {
  if [[ -f "$PLIST_PATH" ]]; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "[mcp-daemon] Uninstalled MCP daemon"
  else
    echo "[mcp-daemon] Not installed"
  fi
}

case "${1:-install}" in
  install)   install ;;
  --print)   render ;;
  uninstall) uninstall ;;
  *)
    echo "Usage: $0 {install|--print|uninstall}" >&2
    exit 1
    ;;
esac
