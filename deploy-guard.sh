#!/usr/bin/env bash
# Deterministic-deploy drift guard for the google-workspace MCP daemon
# (google-workspace-mcp-kernel#9; mirrors hestia#258 / voltaire cwc#1102 /
# apollo-enrich cwc#1103a, adapted for this repo's Python-venv daemon shape).
#
# WHAT: This repo runs a long-running launchd KeepAlive MCP daemon
# (`com.google-workspace-mcp`, port 9848) from a deploy clone pinned to
# `origin/main` — SEPARATE from the pip-install library that downstream repos
# consume. `start-mcp.sh` (the daemon's launchd entrypoint) SOURCES this before
# it exec's the server so the daemon never runs stale/split-brain code, and the
# periodic `com.google-workspace-mcp-deploy-guard` agent (see
# install-deploy-guard.sh) calls `--sync-and-restart` so a push to `main` is
# picked up within one check cycle without a human running `git pull` +
# reinstall + `launchctl kickstart`.
#
# Unlike hestia/voltaire (tsc -> dist/ + a postbuild `.build-sha` stamp), this
# repo installs a NON-EDITABLE console script (`.venv/bin/google-workspace-mcp`,
# from `pip install '.[mcp]'`), so a `git pull` alone does NOT update the running
# code — the guard must reinstall on drift. There is no build stamp to read, so
# the guard writes its own "synced+built to commit X" marker at
# `.venv/.deploy-sha` (gitignored) after each successful reinstall.
#
# FLOW (default / sourced mode — used by start-mcp.sh):
#   1. Resolve deploy dir (GWMK_DEPLOY_DIR, default: this script's own dir — the
#      deploy checkout root). Not a git checkout -> PRE-ACTIVATION no-op: return
#      0 without mutating anything (the entrypoint keeps running as-is). Safe to
#      merge and wire in before the deploy clone is repointed at it.
#   2. Resolve deploy-ref SHA (git fetch origin + rev-parse origin/main).
#      Transient fetch/resolve failure -> proceed with the current checkout (a
#      real main build, just maybe not the very latest); never block the daemon
#      on a network blip.
#   3. Compare to .venv/.deploy-sha. Equal -> in-sync, proceed. Differ or missing
#      -> fast-forward to origin/main, `pip install '.[mcp]'`, stamp the marker,
#      then proceed. start-mcp.sh then exec's the freshly-installed console
#      script.
#   4. FF / INSTALL FAILURE -> abort: write a loud alert to the guard log and
#      return non-zero so the sourcing entrypoint aborts. Never run on
#      stale/broken code.
#
# TEST/CI HOOKS (offline determinism — never set in production):
#   GWMK_DEPLOY_REF_SHA    inject resolved ref sha (skip fetch+rev-parse)
#   GWMK_GUARD_FETCH=0     skip `git fetch`
#   GWMK_GUARD_FF_CMD      fast-forward command (default: git merge --ff-only)
#   GWMK_GUARD_INSTALL_CMD reinstall command (default: .venv/bin/pip install -q '.[mcp]')
#   GWMK_GUARD_LOG         guard log file (default ~/Library/Logs/google-workspace-mcp-deploy-guard.log)
#   GWMK_GUARD_KICKSTART_CMD  restart command for --sync-and-restart
#                             (default: launchctl kickstart -k gui/<uid>/com.google-workspace-mcp)
#
# STANDALONE:
#   deploy-guard.sh --check              print a decision, mutate nothing
#                                        (pre-activation|in-sync|drift|error -> 0|0|10|20)
#   deploy-guard.sh --sync-and-restart   sync; if the checkout changed, restart
#                                        the daemon so it re-exec's fresh code
#                                        (the periodic agent's entrypoint)

# NOTE: this script is SOURCED by start-mcp.sh, so it must NOT `set -e`/`set -u`
# (that would leak into the caller's shell). It uses explicit `if ! cmd` checks
# and returns instead.

# --- config ----------------------------------------------------------------
_dg_self_dir() { cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd; }
_dg_deploy_dir() { printf '%s' "${GWMK_DEPLOY_DIR:-$(_dg_self_dir)}"; }
_dg_ref() { printf '%s' "${GWMK_DEPLOY_REF:-main}"; }
_dg_label() { printf '%s' "${GWMK_DAEMON_LABEL:-com.google-workspace-mcp}"; }
_dg_marker() { printf '%s' "$1/.venv/.deploy-sha"; }

# Is $1 a git checkout (dir has .git as a dir or a gitdir-file worktree)?
_dg_is_git() { [ -d "$1/.git" ] || [ -f "$1/.git" ]; }

# Resolve the deploy-ref SHA. Echoes the sha on success; non-zero on an
# unresolvable ref (transient fetch/network failure or missing ref).
_dg_resolve_ref_sha() {
  local dir="$1" ref="$2"
  if [ -n "${GWMK_DEPLOY_REF_SHA:-}" ]; then
    printf '%s' "$GWMK_DEPLOY_REF_SHA"
    return 0
  fi
  if [ "${GWMK_GUARD_FETCH:-1}" != "0" ]; then
    git -C "$dir" fetch --quiet origin "$ref" 2>/dev/null || return 3
  fi
  git -C "$dir" rev-parse --verify --quiet "origin/$ref" 2>/dev/null || return 3
}

_dg_build_sha() {
  local marker; marker="$(_dg_marker "$1")"
  if [ -f "$marker" ]; then
    tr -d '[:space:]' < "$marker"
  fi
}

_dg_alert() {
  local summary="$1"
  local log="${GWMK_GUARD_LOG:-$HOME/Library/Logs/google-workspace-mcp-deploy-guard.log}"
  mkdir -p "$(dirname "$log")" 2>/dev/null || true
  printf '[%s] deploy-guard ABORT: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$summary" >> "$log" 2>/dev/null || true
  echo "google-workspace-mcp deploy-guard: ABORT — $summary" >&2
}

# --check: print a decision, mutate nothing.
_dg_check() {
  local dir ref refsha buildsha
  dir="$(_dg_deploy_dir)"
  ref="$(_dg_ref)"
  if ! _dg_is_git "$dir"; then
    echo "pre-activation ${dir} (deploy checkout absent)"
    return 0
  fi
  if ! refsha="$(_dg_resolve_ref_sha "$dir" "$ref")"; then
    echo "error could not resolve origin/${ref}"
    return 20
  fi
  buildsha="$(_dg_build_sha "$dir")"
  if [ -n "$buildsha" ] && [ "$buildsha" = "$refsha" ]; then
    echo "in-sync ${refsha}"
    return 0
  fi
  echo "drift ref=${refsha} build=${buildsha:-<none>}"
  return 10
}

# Sync the deploy checkout to origin/<ref>, reinstalling on drift.
# Echoes "changed" on stdout iff it fast-forwarded+reinstalled.
# Returns 0 (proceed / in-sync) or 1 (abort — FF or install failed).
_dg_sync() {
  local dir ref refsha buildsha
  dir="$(_dg_deploy_dir)"
  ref="$(_dg_ref)"

  # Pre-activation: no deploy checkout yet -> keep running as-is.
  if ! _dg_is_git "$dir"; then
    return 0
  fi

  if ! refsha="$(_dg_resolve_ref_sha "$dir" "$ref")"; then
    # Transient fetch/resolve failure: run the current (real-main) build.
    return 0
  fi

  buildsha="$(_dg_build_sha "$dir")"
  if [ -n "$buildsha" ] && [ "$buildsha" = "$refsha" ]; then
    return 0  # in-sync — no reinstall
  fi

  # Drift (or missing marker): fast-forward, reinstall, stamp.
  local ff_cmd="${GWMK_GUARD_FF_CMD:-git merge --ff-only}"
  if ! git -C "$dir" checkout --quiet "$ref" 2>/dev/null; then
    _dg_alert "could not checkout $ref in $dir"
    return 1
  fi
  if ! ( cd "$dir" && $ff_cmd "origin/$ref" >/dev/null 2>&1 ); then
    _dg_alert "fast-forward to origin/$ref failed (diverged or dirty worktree) in $dir"
    return 1
  fi
  local install_cmd="${GWMK_GUARD_INSTALL_CMD:-.venv/bin/pip install -q '.[mcp]'}"
  if ! ( cd "$dir" && eval "$install_cmd" >/dev/null 2>&1 ); then
    _dg_alert "reinstall (${install_cmd}) failed on origin/$ref in $dir"
    return 1
  fi
  # Stamp the "synced+built to commit X" marker only after a successful install.
  local marker; marker="$(_dg_marker "$dir")"
  mkdir -p "$(dirname "$marker")" 2>/dev/null || true
  printf '%s\n' "$refsha" > "$marker" 2>/dev/null || true
  echo "changed"
  return 0
}

# --sync-and-restart: sync, and if the checkout changed, restart the daemon so
# it re-exec's the freshly-installed console script (the periodic agent's job).
# A long-running KeepAlive daemon does not re-source this guard on its own, so
# the restart is what makes a `main` push visible within one check cycle.
_dg_sync_and_restart() {
  local out rc label
  out="$(_dg_sync)"; rc=$?
  if [ "$rc" -ne 0 ]; then
    return "$rc"
  fi
  if [ "$out" = "changed" ]; then
    label="$(_dg_label)"
    local kick_cmd="${GWMK_GUARD_KICKSTART_CMD:-launchctl kickstart -k gui/$(id -u)/${label}}"
    if ! eval "$kick_cmd" >/dev/null 2>&1; then
      # Non-fatal: the code IS synced+installed; the next natural restart picks
      # it up. Surface it rather than fail silently.
      echo "google-workspace-mcp deploy-guard: synced to origin/$(_dg_ref) but restart (${kick_cmd}) failed — daemon picks it up on next restart" >&2
    fi
  fi
  return 0
}

# --- dispatch --------------------------------------------------------------
if [ "${BASH_SOURCE[0]}" != "${0}" ]; then
  # SOURCED (start-mcp.sh): sync only, ignoring the CALLER's positional args
  # (they belong to the daemon, not to us). The entrypoint exec's the fresh
  # console script itself, so we must NOT restart here. A non-zero return aborts
  # the caller (`if ! source deploy-guard.sh; then ...`).
  _dg_sync >/dev/null
  return $?
fi

# EXECUTED DIRECTLY (standalone CLI / the periodic agent):
case "${1:-}" in
  --check)
    _dg_check
    exit $?
    ;;
  --sync-and-restart)
    _dg_sync_and_restart
    exit $?
    ;;
  "")
    _dg_sync >/dev/null
    exit $?
    ;;
  *)
    echo "usage: deploy-guard.sh [--check | --sync-and-restart]" >&2
    exit 64
    ;;
esac
