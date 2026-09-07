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
# NON-EDITABLE CONTRACT (google-workspace-mcp-kernel#18): the deploy venv must
# carry a NON-editable install. A stray `pip install -e .` swaps in an editable
# `.pth` and deletes `site-packages/google_workspace_mcp_kernel/` out from under
# the long-running daemon, which keeps serving (port bound, launchctl "healthy")
# while EVERY tool call ENOENTs on the vanished module dir. The guard now detects
# that violation (editable `.pth` present, or the package dir missing while its
# dist-info remains) and:
#   - `--sync-and-restart` (scheduled path): AUTO-REPAIRS — reinstalls
#     non-editable per the contract, then restarts the daemon. Self-heals
#     overnight instead of staying dead until a human notices.
#   - `--check` (read-only path): FAILS LOUD — exits non-zero naming the editable
#     install, mutating nothing. A checker must never rewrite the venv.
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
#   GWMK_GUARD_FETCH_TIMEOUT  wall-clock bound (seconds) on `git fetch` (default 15)
#   GWMK_GUARD_FF_CMD      fast-forward command (default: git merge --ff-only)
#   GWMK_GUARD_INSTALL_CMD reinstall command (default: .venv/bin/pip install -q '.[mcp]')
#   GWMK_GUARD_REPAIR_CMD  non-editable repair command for a violated venv
#                          (default: .venv/bin/pip install -q --force-reinstall '.[mcp]')
#   GWMK_GUARD_LOG         guard log file (default ~/Library/Logs/google-workspace-mcp-deploy-guard.log)
#   GWMK_GUARD_KICKSTART_CMD  restart command for --sync-and-restart
#                             (default: launchctl kickstart -k gui/<uid>/com.google-workspace-mcp)
#
# STANDALONE:
#   deploy-guard.sh --check              print a decision, mutate nothing
#                                        (pre-activation|in-sync|drift|error|editable
#                                         -> 0|0|10|20|30)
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

# Portable wall-clock limiter (mirrors start-mcp.sh's copy; kept separate
# rather than shared, same call as op-credentials.sh makes for its sibling
# limiter in pre-dawn-sweep.sh — this file is sourced by start-mcp.sh in one
# call path and executed standalone by the periodic guard agent in another, so
# it cannot assume the caller already defined one). Bounds a login/interval-
# time network call that would otherwise be an unbounded hazard independent of
# `op` (google-workspace-mcp-kernel, 2026-09-07): `git fetch` can itself block
# on network or a credential-helper prompt, and this guard runs on every
# KeepAlive daemon (re)start plus every 300s via the periodic agent.
_dg_bounded_run() {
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
    _dg_bounded_run "${GWMK_GUARD_FETCH_TIMEOUT:-15}" git -C "$dir" fetch --quiet origin "$ref" 2>/dev/null || return 3
  fi
  git -C "$dir" rev-parse --verify --quiet "origin/$ref" 2>/dev/null || return 3
}

_dg_build_sha() {
  local marker; marker="$(_dg_marker "$1")"
  if [ -f "$marker" ]; then
    tr -d '[:space:]' < "$marker"
  fi
}

# Resolve the deploy venv's site-packages dir (first python*/site-packages under
# .venv). Echoes the path on success; non-zero when there is no venv to inspect
# (pre-activation, or the venv hasn't been created yet — nothing to assert).
_dg_site_packages() {
  local dir="$1" sp
  for sp in "$dir"/.venv/lib/python*/site-packages; do
    if [ -d "$sp" ]; then
      printf '%s' "$sp"
      return 0
    fi
  done
  return 1
}

# Detect a violation of the NON-editable install contract (#18) in the deploy
# venv. Echoes a short human reason and returns 0 when the venv is VIOLATED
# (an editable `.pth` for this package, OR the importable package dir missing
# while its dist-info remains — the corrupt state the incident left behind).
# Returns 1 when the install is clean/non-editable, or when there is no venv to
# inspect (can't assert -> not a violation here).
_dg_editable_violation() {
  local dir="$1" sp m
  if ! sp="$(_dg_site_packages "$dir")"; then
    return 1
  fi
  # Editable-install markers written for this package by pip/setuptools.
  for m in "$sp"/_editable_impl_google_workspace_mcp_kernel.pth \
           "$sp"/__editable__.google_workspace_mcp_kernel-*.pth \
           "$sp"/__editable___google_workspace_mcp_kernel_*; do
    if [ -e "$m" ]; then
      printf 'editable install present (%s)' "$(basename "$m")"
      return 0
    fi
  done
  # Corrupt state: dist-info present but the importable package dir is gone — a
  # fresh process would resolve fine, but a live daemon ENOENTs on every call.
  if compgen -G "$sp/google_workspace_mcp_kernel-*.dist-info" >/dev/null 2>&1 \
     && [ ! -d "$sp/google_workspace_mcp_kernel" ]; then
    printf 'package dir %s/google_workspace_mcp_kernel missing while dist-info present' "$sp"
    return 0
  fi
  return 1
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
  local dir ref refsha buildsha reason
  dir="$(_dg_deploy_dir)"
  ref="$(_dg_ref)"
  if ! _dg_is_git "$dir"; then
    echo "pre-activation ${dir} (deploy checkout absent)"
    return 0
  fi
  # Non-editable contract (#18): report a violated venv and fail loud. `--check`
  # must never mutate the venv, so we only report here — repair is the scheduled
  # path's job (_dg_sync). Checked before the ref resolution so a broken venv is
  # surfaced even when the network is down.
  if reason="$(_dg_editable_violation "$dir")"; then
    echo "editable ${reason}"
    return 30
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
  local dir ref refsha buildsha reason changed=""
  dir="$(_dg_deploy_dir)"
  ref="$(_dg_ref)"

  # Pre-activation: no deploy checkout yet -> keep running as-is.
  if ! _dg_is_git "$dir"; then
    return 0
  fi

  # Non-editable contract repair (#18) — INDEPENDENT of git-sync state. The
  # observed break had an in-sync sha but an editable `.pth` swapped in under the
  # running daemon, so this must run before the in-sync short-circuit below.
  # Auto-repair by reinstalling non-editable (force, to overwrite the editable
  # dist), then re-check; if it's still violated, abort loudly rather than
  # declare a broken venv healthy.
  if reason="$(_dg_editable_violation "$dir")"; then
    local repair_cmd="${GWMK_GUARD_REPAIR_CMD:-.venv/bin/pip install -q --force-reinstall '.[mcp]'}"
    echo "google-workspace-mcp deploy-guard: non-editable contract violated (${reason}) — reinstalling non-editable" >&2
    if ! ( cd "$dir" && eval "$repair_cmd" >/dev/null 2>&1 ); then
      _dg_alert "editable-install repair (${repair_cmd}) failed in $dir"
      return 1
    fi
    if _dg_editable_violation "$dir" >/dev/null; then
      _dg_alert "editable-install repair ran but venv still violates the non-editable contract in $dir"
      return 1
    fi
    changed="changed"
  fi

  if ! refsha="$(_dg_resolve_ref_sha "$dir" "$ref")"; then
    # Transient fetch/resolve failure: run the current (real-main) build.
    [ -n "$changed" ] && echo "changed"
    return 0
  fi

  buildsha="$(_dg_build_sha "$dir")"
  if [ -n "$buildsha" ] && [ "$buildsha" = "$refsha" ]; then
    [ -n "$changed" ] && echo "changed"
    return 0  # in-sync — no git reinstall (editable repair, if any, already ran)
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
