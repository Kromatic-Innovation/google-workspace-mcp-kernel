#!/usr/bin/env bash
# =============================================================================
# Install the periodic deterministic-deploy drift guard as a macOS LaunchAgent
# (google-workspace-mcp-kernel#9).
#
# The MCP daemon (com.google-workspace-mcp) is a long-running KeepAlive service,
# so sourcing deploy-guard.sh from start-mcp.sh only refreshes it on RESTART.
# This agent closes the gap: every StartInterval seconds it runs
# `deploy-guard.sh --sync-and-restart`, which fast-forwards this deploy checkout
# to origin/main, reinstalls the console script on drift, and `launchctl
# kickstart`s the daemon so a push to main is reflected within one check cycle —
# no manual `git pull` / reinstall / kickstart. On FF/install failure it aborts
# loudly (guard log) rather than run stale code.
#
# This is intentionally SEPARATE from install-service.sh (which installs the
# daemon itself): the guard agent can be installed, reloaded, or removed
# independently of the daemon.
#
# Usage:
#   ./install-deploy-guard.sh            # install + load (default)
#   ./install-deploy-guard.sh uninstall  # stop + remove
#
# Env:
#   GWMK_GUARD_INTERVAL   check interval in seconds (default 300)
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.google-workspace-mcp-deploy-guard"
PLIST_PATH="$HOME/Library/LaunchAgents/${LABEL}.plist"
GUARD_SCRIPT="${SCRIPT_DIR}/deploy-guard.sh"
INTERVAL="${GWMK_GUARD_INTERVAL:-300}"

install() {
  if [[ ! -f "$GUARD_SCRIPT" ]]; then
    echo "[deploy-guard] ERROR: ${GUARD_SCRIPT} not found — run from the deploy checkout." >&2
    exit 1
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
        <string>/bin/bash</string>
        <string>${GUARD_SCRIPT}</string>
        <string>--sync-and-restart</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${SCRIPT_DIR}</string>
    <key>StartInterval</key>
    <integer>${INTERVAL}</integer>
    <key>RunAtLoad</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin:${HOME}/.local/bin</string>
        <key>HOME</key>
        <string>${HOME}</string>
    </dict>
    <key>StandardOutPath</key>
    <string>${SCRIPT_DIR}/.deploy-guard.log</string>
    <key>StandardErrorPath</key>
    <string>${SCRIPT_DIR}/.deploy-guard.log</string>
</dict>
</plist>
EOF

  # Unload first if already loaded (ignore errors), then load.
  launchctl unload "$PLIST_PATH" 2>/dev/null || true
  launchctl load "$PLIST_PATH"
  echo "[deploy-guard] Installed periodic drift guard"
  echo "  Plist:    $PLIST_PATH"
  echo "  Interval: ${INTERVAL}s"
  echo "  Log:      ${SCRIPT_DIR}/.deploy-guard.log"
  echo "  Check:    bash ${GUARD_SCRIPT} --check   # expect: in-sync <sha>"
}

uninstall() {
  if [[ -f "$PLIST_PATH" ]]; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "[deploy-guard] Uninstalled periodic drift guard"
  else
    echo "[deploy-guard] Not installed"
  fi
}

case "${1:-install}" in
  install)   install ;;
  uninstall) uninstall ;;
  *)
    echo "Usage: $0 {install|uninstall}"
    exit 1
    ;;
esac
