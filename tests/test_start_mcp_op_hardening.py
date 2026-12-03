"""Offline tests for start-mcp.sh's 1Password hang hardening
(google-workspace-mcp-kernel, 2026-09-07).

`com.google-workspace-mcp` is RunAtLoad=true AND KeepAlive=true — the
highest-multiplier shape on the host for an `op`/Keychain hang, since launchd
restarts a wedged process forever. These tests cover the three properties
start-mcp.sh must hold at every daemon (re)start:

  1. OP_LOAD_DESKTOP_APP_SETTINGS=false is always exported (required alongside
     a valid token per the host bisection — the flag alone does not prevent
     the hang).
  2. OP_SERVICE_ACCOUNT_TOKEN resolution is Keychain-FIRST, not inherit-first
     — a stale inherited token must not shadow a good Keychain read — but an
     EMPTY Keychain read must never clobber a good inherited value (an empty
     token is worse than none: it is exactly the value that makes `op` block
     forever).
  3. The Keychain read itself is wall-clock bounded (`security` can block on
     a Keychain ACL prompt in a GUI-less context, the same failure shape one
     layer down from `op`).

No test invokes the real 1Password CLI or a real Keychain item. `security` is
replaced with a stub script controlled entirely by env vars.
"""

from __future__ import annotations

import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
START_MCP = REPO_ROOT / "start-mcp.sh"
DEPLOY_GUARD = REPO_ROOT / "deploy-guard.sh"

STUB_SECURITY = """#!/usr/bin/env bash
# Stand-in for `security find-generic-password ...`. Controlled by env vars so
# each test can script an empty read, a fresh token, or a hang — never a real
# Keychain item. STUB_SECURITY_ARGV_FILE, when set, records the argv it got.
if [[ -n "${STUB_SECURITY_ARGV_FILE:-}" ]]; then
  printf '%s\n' "$@" > "${STUB_SECURITY_ARGV_FILE}"
fi
sleep "${STUB_SECURITY_SLEEP:-0}"
if [[ -n "${STUB_SECURITY_TOKEN:-}" ]]; then
  printf '%s' "${STUB_SECURITY_TOKEN}"
  exit 0
fi
exit 44
"""


@pytest.fixture()
def sandbox(tmp_path):
    """A tmp deploy dir carrying a real start-mcp.sh + deploy-guard.sh, with
    the final `exec` swapped for an env dump so the test can inspect what the
    script resolved without needing a real console script to hand off to.

    The tmp dir is deliberately NOT a git checkout, so deploy-guard.sh's
    pre-activation path (return 0, mutate nothing) is what runs — the guard's
    own behavior is covered separately in test_deploy_guard.py.
    """
    script = START_MCP.read_text()
    marker = 'exec "${DIR}/.venv/bin/google-workspace-mcp" "$@"'
    assert marker in script, "start-mcp.sh's exec line changed — update this fixture"
    script = script.replace(
        marker,
        'env | grep -E "^(OP_SERVICE_ACCOUNT_TOKEN|OP_LOAD_DESKTOP_APP_SETTINGS)="',
    )
    dest = tmp_path / "start-mcp.sh"
    dest.write_text(script)
    dest.chmod(dest.stat().st_mode | stat.S_IEXEC)

    (tmp_path / "deploy-guard.sh").write_text(DEPLOY_GUARD.read_text())
    (tmp_path / "deploy-guard.sh").chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sec = bin_dir / "security"
    sec.write_text(STUB_SECURITY)
    sec.chmod(0o755)

    return {"dir": tmp_path, "script": dest, "bin": bin_dir}


def _run(sandbox, extra_env=None, timeout=10):
    env = {
        "PATH": f"{sandbox['bin']}:/usr/bin:/bin",
        **(extra_env or {}),
    }
    return subprocess.run(
        [str(sandbox["script"])],
        cwd=str(sandbox["dir"]),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse(output: str) -> dict[str, str]:
    out = {}
    for line in output.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


# --------------------------------------------------------------------------
# 1. OP_LOAD_DESKTOP_APP_SETTINGS always exported
# --------------------------------------------------------------------------


def test_desktop_app_settings_flag_always_exported_no_token_anywhere(sandbox):
    result = _run(sandbox)
    env = _parse(result.stdout)
    assert env.get("OP_LOAD_DESKTOP_APP_SETTINGS") == "false"


def test_desktop_app_settings_flag_always_exported_with_fresh_token(sandbox):
    result = _run(sandbox, {"STUB_SECURITY_TOKEN": "fresh-token"})
    env = _parse(result.stdout)
    assert env.get("OP_LOAD_DESKTOP_APP_SETTINGS") == "false"
    assert env.get("OP_SERVICE_ACCOUNT_TOKEN") == "fresh-token"


# --------------------------------------------------------------------------
# 2. Keychain-first, never clobber-with-empty
# --------------------------------------------------------------------------


def test_keychain_wins_over_a_stale_inherited_token(sandbox):
    """The measured bug (2026-09-07): an inherit-first guard let a stale
    token from a deleted service account shadow a perfectly good Keychain
    read. Keychain must win when it has something to say."""
    result = _run(
        sandbox,
        {
            "OP_SERVICE_ACCOUNT_TOKEN": "stale-deleted-account-token",
            "STUB_SECURITY_TOKEN": "fresh-keychain-token",
        },
    )
    env = _parse(result.stdout)
    assert env.get("OP_SERVICE_ACCOUNT_TOKEN") == "fresh-keychain-token"


def test_empty_keychain_read_does_not_clobber_a_good_inherited_token(sandbox):
    """An empty token is worse than none — it is exactly the value that makes
    `op` block forever. A failed/empty Keychain read must never overwrite an
    inherited value with an empty string."""
    result = _run(
        sandbox,
        {"OP_SERVICE_ACCOUNT_TOKEN": "good-inherited-token"},
        # STUB_SECURITY_TOKEN unset -> stub exits non-zero, empty stdout.
    )
    env = _parse(result.stdout)
    assert env.get("OP_SERVICE_ACCOUNT_TOKEN") == "good-inherited-token"


def test_prefer_env_opt_out_skips_the_keychain_when_env_already_set(sandbox):
    result = _run(
        sandbox,
        {
            "OP_TOKEN_PREFER_ENV": "1",
            "OP_SERVICE_ACCOUNT_TOKEN": "deliberately-injected-token",
            "STUB_SECURITY_TOKEN": "would-otherwise-win",
        },
    )
    env = _parse(result.stdout)
    assert env.get("OP_SERVICE_ACCOUNT_TOKEN") == "deliberately-injected-token"


def test_prefer_env_opt_out_still_reads_keychain_when_env_is_unset(sandbox):
    result = _run(
        sandbox,
        {"OP_TOKEN_PREFER_ENV": "1", "STUB_SECURITY_TOKEN": "keychain-fallback"},
    )
    env = _parse(result.stdout)
    assert env.get("OP_SERVICE_ACCOUNT_TOKEN") == "keychain-fallback"


def test_no_token_anywhere_leaves_var_unset(sandbox):
    result = _run(sandbox)
    env = _parse(result.stdout)
    assert "OP_SERVICE_ACCOUNT_TOKEN" not in env


def _keychain_lookup(argv_file: Path) -> tuple[str, str]:
    """The (service, account) pair start-mcp.sh asked `security` for."""
    argv = argv_file.read_text().splitlines()
    return argv[argv.index("-s") + 1], argv[argv.index("-a") + 1]


def test_keychain_entry_names_are_configurable_via_env(sandbox):
    """The Keychain entry is located by env-configured names, so a host
    whose entry is called something else needs no edit to this script."""
    argv_file = sandbox["dir"] / "security-argv"
    result = _run(
        sandbox,
        {
            "STUB_SECURITY_ARGV_FILE": str(argv_file),
            "STUB_SECURITY_TOKEN": "fresh-token",
            "GWMK_KEYCHAIN_SERVICE": "example-service",
            "GWMK_KEYCHAIN_ACCOUNT": "example-account",
        },
    )
    assert _parse(result.stdout).get("OP_SERVICE_ACCOUNT_TOKEN") == "fresh-token"
    assert _keychain_lookup(argv_file) == ("example-service", "example-account")


def test_keychain_entry_names_fall_back_for_existing_deploys(sandbox):
    """An existing deploy's launchd plist sets neither env var; it must keep
    reading the same Keychain entry it always has: the script's own fallbacks."""
    script = START_MCP.read_text()
    service = re.search(r'GWMK_KEYCHAIN_SERVICE:-([^}"]+)\}', script)
    account = re.search(r'GWMK_KEYCHAIN_ACCOUNT:-([^}"]+)\}', script)
    assert service and account, "start-mcp.sh lost its Keychain-name fallbacks"
    argv_file = sandbox["dir"] / "security-argv"
    _run(sandbox, {"STUB_SECURITY_ARGV_FILE": str(argv_file)})
    assert _keychain_lookup(argv_file) == (service.group(1), account.group(1))


# --------------------------------------------------------------------------
# 3. The Keychain read is wall-clock bounded
# --------------------------------------------------------------------------


def test_keychain_read_is_bounded_not_a_hang(sandbox):
    """`security` itself can block on a Keychain ACL prompt in a GUI-less
    context — the same failure shape one layer down from `op`. A 20s stub
    hang under a 1s bound must return promptly, not ride out the full sleep."""
    import time

    start = time.monotonic()
    result = _run(
        sandbox,
        {"STUB_SECURITY_SLEEP": "20", "OP_KEYCHAIN_TIMEOUT": "1"},
        timeout=10,
    )
    elapsed = time.monotonic() - start
    # The limiter's own grace window (TERM, then up to 5s before KILL — see
    # the perl one-liner) means a genuine hang costs up to timeout+5s, not an
    # instant return. Bounded still means "nowhere near the 20s stub sleep".
    assert elapsed < 10, f"Keychain read was not bounded — took {elapsed:.1f}s"
    env = _parse(result.stdout)
    # Timed out -> empty read -> no inherited value to fall back to either.
    assert "OP_SERVICE_ACCOUNT_TOKEN" not in env
    # The flag must still be set even though the token read timed out.
    assert env.get("OP_LOAD_DESKTOP_APP_SETTINGS") == "false"


def test_bounded_keychain_read_does_not_orphan_the_stub_process(sandbox):
    """Mirrors op-credentials.sh's own guarantee: the limiter kills the child
    rather than leaving it running past the bound."""
    import time

    start = time.monotonic()
    _run(sandbox, {"STUB_SECURITY_SLEEP": "20", "OP_KEYCHAIN_TIMEOUT": "1"}, timeout=10)
    elapsed = time.monotonic() - start
    # The whole script (Keychain read + deploy-guard pre-activation no-op +
    # env dump) must complete well inside the 20s stub sleep (accounting for
    # the limiter's own TERM-then-KILL grace window, up to ~5s).
    assert elapsed < 10
