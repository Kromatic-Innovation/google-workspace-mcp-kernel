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

# Portable wall-clock limiter (mirrors start-mcp.sh's / deploy-guard.sh's /
# install-service.sh's copies in this repo; kept as its own copy rather than
# shared for the same reason they are — this file is a standalone launchd
# entrypoint that sources nothing). macOS ships neither `timeout` nor
# `gtimeout`, so fall back to perl (always present). TERMs the child's process
# group on expiry, escalates to KILL after a grace, and exits 124 like
# coreutils; a child killed by any OTHER signal exits 128+signal so a caller
# branching on the exit code cannot read a kill as success.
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

# `security` itself can block on a Keychain ACL prompt in a GUI-less context —
# the same failure shape one layer down from `op` — so bound the Keychain read
# (PR #51 review). Only export on a SUCCESSFUL, non-empty read: an EMPTY token
# is worse than none, it is precisely the value that makes `op` block forever,
# and bounding the call makes an empty result MORE likely (a timed-out read
# returns nothing).
if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]] && command -v security &>/dev/null; then
  _gwmk_tok="$(_gwmk_bounded_run "${OP_KEYCHAIN_TIMEOUT:-10}" security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
  [[ -n "${_gwmk_tok}" ]] && export OP_SERVICE_ACCOUNT_TOKEN="${_gwmk_tok}"
  unset _gwmk_tok
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec "${SCRIPT_DIR}/.venv/bin/python" "${SCRIPT_DIR}/mcp_server.py" "$@"
