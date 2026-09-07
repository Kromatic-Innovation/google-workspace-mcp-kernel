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

# Portable wall-clock limiter (mirrors start-mcp.sh's / deploy-guard.sh's
# copies in this repo; kept as its own copy rather than shared — this is a
# standalone one-shot installer script, not sourced by either). macOS ships
# neither `timeout` nor `gtimeout`, so fall back to perl (always present).
_gwmk_bounded_run() {
    local secs="$1"; shift
    if command -v timeout >/dev/null 2>&1; then timeout "${secs}" "$@"; return $?; fi
    if command -v gtimeout >/dev/null 2>&1; then gtimeout "${secs}" "$@"; return $?; fi
    perl -e '
        use POSIX qw(setsid);
        my $secs = shift @ARGV;
        my $pid = fork(); die "fork: $!" unless defined $pid;
        if ($pid == 0) { setsid(); exec @ARGV or exit 127; }
        my $to = 0;
        local $SIG{ALRM} = sub { $to = 1; kill("TERM", -$pid); sleep 5; kill("KILL", -$pid); };
        alarm $secs; waitpid($pid, 0); my $st = $?; alarm 0;
        exit 124 if $to;
        exit(128 + ($st & 127)) if ($st & 127);
        exit($st >> 8);
    ' "${secs}" "$@"
}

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

  # Resolve 1Password service account token. Keychain-FIRST, not inherit-first
  # (google-workspace-mcp-kernel, 2026-09-07 — mirrors the start-mcp.sh fix): a
  # stale inherited token must not shadow a good Keychain read. Bounded, since
  # `security` can itself block on a Keychain ACL prompt.
  OP_TOKEN=""
  if command -v security &>/dev/null; then
    OP_TOKEN="$(_gwmk_bounded_run "${OP_KEYCHAIN_TIMEOUT:-10}" security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
  fi
  if [[ -z "$OP_TOKEN" ]]; then
    OP_TOKEN="${OP_SERVICE_ACCOUNT_TOKEN:-}"
  fi
  if [[ -z "$OP_TOKEN" ]]; then
    echo "[google-workspace-mcp] WARNING: OP_SERVICE_ACCOUNT_TOKEN not resolved."
    echo "  1Password credential lookup will not work. Local creds files will be used as fallback."
    echo "  Set OP_SERVICE_ACCOUNT_TOKEN in your environment or store it in Keychain:"
    echo "    security add-generic-password -s op-box-claude -a service-account-token -w '<token>'"
  fi

  # NEVER write an empty token into the plist: an empty
  # OP_SERVICE_ACCOUNT_TOKEN is worse than an absent one — with
  # OP_LOAD_DESKTOP_APP_SETTINGS=false it is precisely the value that makes
  # `op` block forever on desktop-app approval (host bisection, 2026-08-07).
  # Omit the whole <key>/<string> pair rather than emit a blank <string/>.
  OP_TOKEN_PLIST_XML=""
  if [[ -n "$OP_TOKEN" ]]; then
    OP_TOKEN_PLIST_XML="        <key>OP_SERVICE_ACCOUNT_TOKEN</key>
        <string>${OP_TOKEN}</string>"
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
${OP_TOKEN_PLIST_XML}
        <!-- Defense in depth against the 1Password desktop-app-approval hang
             (google-workspace-mcp-kernel, 2026-09-07): a token WITHOUT this
             flag still blocks `op` forever on a GUI dialog a KeepAlive launchd
             job can never satisfy (host bisection, 2026-08-07). start-mcp.sh
             (the deploy-clone entrypoint) sets this in-process; it is set here
             too so it still holds if this plist is ever the one that's live. -->
        <key>OP_LOAD_DESKTOP_APP_SETTINGS</key>
        <string>false</string>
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
