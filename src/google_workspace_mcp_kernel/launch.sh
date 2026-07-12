#!/usr/bin/env bash
# =============================================================================
# Google Workspace MCP server — start/stop/status
#
# Exposes Google Drive, Docs, Sheets, Calendar, Contacts, and Maps tools
# to Claude Code and box-claude via an HTTP MCP endpoint on port 9848.
#
# Usage:
#   ./launch.sh start   # Start the server (default)
#   ./launch.sh stop    # Stop a running server
#   ./launch.sh status  # Check if running
#   ./launch.sh restart # Stop + start
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"
PIDFILE="${SCRIPT_DIR}/.server.pid"
LOGFILE="${SCRIPT_DIR}/.server.log"
PORT=9848

# ── Helpers ──────────────────────────────────────────────────────────────────

_is_running() {
  if [[ -f "$PIDFILE" ]]; then
    local pid
    pid=$(cat "$PIDFILE")
    if kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
    rm -f "$PIDFILE"
  fi
  return 1
}

_port_in_use() {
  lsof -iTCP:"$PORT" -sTCP:LISTEN -t &>/dev/null
}

_ensure_venv() {
  # Check that python3 is actually usable (not the macOS shim that triggers Xcode install)
  if ! python3 -c "import sys" 2>/dev/null; then
    echo "[google-workspace-mcp] WARNING: python3 not functional. Skipping venv setup."
    return 1
  fi

  if [[ ! -f "${VENV_DIR}/bin/python" ]]; then
    echo "[google-workspace-mcp] Creating venv..."
    python3 -m venv "$VENV_DIR"
  fi

  # Install/upgrade deps if requirements changed
  local req_hash
  req_hash=$(md5 -q "${SCRIPT_DIR}/requirements.txt" 2>/dev/null || md5sum "${SCRIPT_DIR}/requirements.txt" 2>/dev/null | cut -d' ' -f1)
  local marker="${VENV_DIR}/.req-hash"

  if [[ ! -f "$marker" ]] || [[ "$(cat "$marker")" != "$req_hash" ]]; then
    echo "[google-workspace-mcp] Installing dependencies..."
    "${VENV_DIR}/bin/pip" install -q -r "${SCRIPT_DIR}/requirements.txt"
    echo "$req_hash" > "$marker"
  fi
}

# ── Commands ─────────────────────────────────────────────────────────────────

cmd_start() {
  if _is_running; then
    echo "[google-workspace-mcp] Already running (PID $(cat "$PIDFILE"))"
    return 0
  fi

  if _port_in_use; then
    echo "[google-workspace-mcp] ERROR: Port ${PORT} already in use by another process"
    lsof -iTCP:"$PORT" -sTCP:LISTEN
    return 1
  fi

  if ! _ensure_venv; then
    echo "[google-workspace-mcp] Skipping server start — no usable Python on host."
    return 0
  fi

  echo "[google-workspace-mcp] Starting on 127.0.0.1:${PORT}..."
  nohup "${VENV_DIR}/bin/python" "${SCRIPT_DIR}/mcp_server.py" \
    >> "$LOGFILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$PIDFILE"

  # Wait briefly and verify it started
  sleep 1
  if kill -0 "$pid" 2>/dev/null; then
    echo "[google-workspace-mcp] Running (PID ${pid})"
  else
    echo "[google-workspace-mcp] ERROR: Server failed to start. Check ${LOGFILE}"
    rm -f "$PIDFILE"
    tail -20 "$LOGFILE"
    return 1
  fi
}

cmd_stop() {
  if ! _is_running; then
    echo "[google-workspace-mcp] Not running"
    return 0
  fi

  local pid
  pid=$(cat "$PIDFILE")
  echo "[google-workspace-mcp] Stopping (PID ${pid})..."
  kill "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
  echo "[google-workspace-mcp] Stopped"
}

cmd_status() {
  if _is_running; then
    echo "[google-workspace-mcp] Running (PID $(cat "$PIDFILE")) on port ${PORT}"
  else
    echo "[google-workspace-mcp] Not running"
  fi
}

cmd_restart() {
  cmd_stop
  cmd_start
}

# ── Main ─────────────────────────────────────────────────────────────────────

case "${1:-start}" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  status)  cmd_status ;;
  restart) cmd_restart ;;
  *)
    echo "Usage: $0 {start|stop|status|restart}"
    exit 1
    ;;
esac
