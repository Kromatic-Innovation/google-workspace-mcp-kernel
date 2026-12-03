#!/usr/bin/env bash
# launchd entry point for the google-workspace MCP daemon (deploy clone).
# Loads OP_SERVICE_ACCOUNT_TOKEN from the login Keychain (so `op` can resolve
# Google OAuth creds), runs the deterministic-deploy drift guard, then execs the
# installed console script, which serves the FastMCP app over streamable-HTTP on
# 127.0.0.1:9848.
#
# This deploy clone is pinned to google-workspace-mcp-kernel@main. The drift
# guard (deploy-guard.sh, sourced below) makes the manual "promote develop->main,
# then git pull + reinstall + launchctl kickstart" contract AUTOMATIC: on every
# (re)start it fast-forwards this checkout to origin/main and reinstalls the
# console script if main advanced (or aborts loudly rather than run stale/broken
# code). The periodic com.google-workspace-mcp-deploy-guard agent (installed by
# install-deploy-guard.sh) does the same on an interval and restarts this daemon,
# so a push to main is picked up without any manual step. See README.md ->
# "Daemon deploy (drift guard)".
#
# 1Password hang hardening (google-workspace-mcp-kernel, 2026-09-07): this
# daemon's launchd job (com.google-workspace-mcp) is RunAtLoad=true AND
# KeepAlive=true — the highest-multiplier shape on the host for a hang, since
# launchd restarts a wedged process forever. Host bisection (2026-08-07)
# established that `op` invoked WITHOUT a service-account token does NOT fail —
# it BLOCKS FOREVER on a desktop-app approval dialog a launchd job can never
# satisfy — and that BOTH a valid token AND OP_LOAD_DESKTOP_APP_SETTINGS=false
# are required; either alone still hangs. An EMPTY token is worse than none: it
# is exactly the value that triggers the hang. This mirrors
# local-deploys/cron-fleet/scripts/lib/op-credentials.sh's bisection table and
# portable limiter (that file is outside this repo and not itself a dependency
# here — the pattern is mirrored, not imported).

DIR="$(cd "$(dirname "$0")" && pwd)"

# --- portable wall-clock limiter --------------------------------------------
# Prefer coreutils `timeout`/`gtimeout`; a stock macOS ships neither, so fall
# back to a perl limiter (perl is always present). TERMs the child's process
# group on expiry, escalates to KILL after a grace, and exits 124 like
# coreutils. `security` itself can block on a Keychain ACL prompt in a
# GUI-less context — the same failure shape one layer down from `op` itself —
# so the Keychain read below is bounded through this too.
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

# OP_LOAD_DESKTOP_APP_SETTINGS: always off for this daemon, exported before any
# op/Keychain touch and before exec so the whole process tree (deploy-guard.sh,
# the console script, and every `op` call it makes) inherits it. Required
# alongside a valid token per the bisection above — the flag alone does not
# prevent the hang.
export OP_LOAD_DESKTOP_APP_SETTINGS=false

# OP_SERVICE_ACCOUNT_TOKEN resolution: Keychain-FIRST, not inherit-first.
# MEASURED bug (2026-09-07): an inherit-first guard (`if [[ -z "$TOKEN" ]]; then
# <read keychain>; fi`) let a process inherit a STALE token from a deleted
# service account, skipping a perfectly good Keychain read while every `op`
# call 403'd with a valid token sitting in the Keychain the whole time. Read
# the Keychain first and let it win; fall back to an inherited value only when
# the Keychain read comes back empty. Set OP_TOKEN_PREFER_ENV=1 to deliberately
# prefer an inherited value instead (e.g. a caller intentionally injecting a
# token for a one-off run).
#
# CRITICAL: only ever overwrite OP_SERVICE_ACCOUNT_TOKEN on a SUCCESSFUL,
# non-empty read. An EMPTY token is worse than none — it is precisely the value
# that makes `op` block forever (bisection above), so a failed/empty Keychain
# read must never clobber a good inherited value with an empty string.
#
# The Keychain entry is located by service + account name, both configurable:
# GWMK_KEYCHAIN_SERVICE / GWMK_KEYCHAIN_ACCOUNT. The fallbacks below only keep
# an existing deploy (whose launchd plist sets neither) working unchanged; a
# new host should set both to whatever its own Keychain entry is called.
_gwmk_kc_service="${GWMK_KEYCHAIN_SERVICE:-op-box-claude}"
_gwmk_kc_account="${GWMK_KEYCHAIN_ACCOUNT:-service-account-token}"
if command -v security &>/dev/null; then
  if [[ "${OP_TOKEN_PREFER_ENV:-}" == "1" ]]; then
    if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]]; then
      _gwmk_tok="$(_gwmk_bounded_run "${OP_KEYCHAIN_TIMEOUT:-10}" security find-generic-password -s "${_gwmk_kc_service}" -a "${_gwmk_kc_account}" -w 2>/dev/null)" || true
      [[ -n "${_gwmk_tok}" ]] && export OP_SERVICE_ACCOUNT_TOKEN="${_gwmk_tok}"
    fi
  else
    _gwmk_tok="$(_gwmk_bounded_run "${OP_KEYCHAIN_TIMEOUT:-10}" security find-generic-password -s "${_gwmk_kc_service}" -a "${_gwmk_kc_account}" -w 2>/dev/null)" || true
    # Keychain wins on a successful, non-empty read. An empty read (item
    # missing, ACL prompt bounded out, `security` failure) is NOT written —
    # any inherited value already in the environment is left untouched.
    [[ -n "${_gwmk_tok}" ]] && export OP_SERVICE_ACCOUNT_TOKEN="${_gwmk_tok}"
  fi
  unset _gwmk_tok
fi
unset _gwmk_kc_service _gwmk_kc_account

# Deterministic-deploy drift guard: sync this main-pinned checkout to origin/main
# and reinstall on drift before we exec, or abort loudly on FF/install failure so
# the daemon never runs stale/split-brain code. Pre-activation (not a git
# checkout) and transient fetch failures are no-ops — see deploy-guard.sh.
if ! source "${DIR}/deploy-guard.sh"; then
  echo "start-mcp.sh: deploy-guard aborted (stale/broken deploy checkout) — refusing to start daemon" >&2
  exit 1
fi

exec "${DIR}/.venv/bin/google-workspace-mcp" "$@"
