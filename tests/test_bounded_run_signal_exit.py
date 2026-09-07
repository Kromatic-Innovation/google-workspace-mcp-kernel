"""The portable perl wall-clock limiter must not report a killed child as success.

Every `*_bounded_run` helper in this repo falls back to a perl limiter on a
stock macOS (which ships neither `timeout` nor `gtimeout`). That limiter ended
in::

    exit 124 if $to; exit($st >> 8);

`$?` from `waitpid` packs the signal number in the LOW 7 bits and the exit
status in the high byte. A child killed by a signal that is NOT our own alarm
— an OOM kill, an external SIGKILL, a macOS Launch Constraint kill — therefore
has a high byte of zero, so ``$st >> 8`` is 0 and the limiter **exits 0**. Every
caller that branches on the exit code takes the *success* path on a killed
process: for the Keychain/`op` reads these limiters wrap, a killed credential
read reads back as "the read worked".

The fix exits ``128 + signal`` (the shell convention, and what coreutils
`timeout` already does) so callers written against `timeout` semantics keep
working, with 124 still reserved for our own alarm.

No test invokes `security`, `op`, or a real Keychain item. The child is a
stdlib stand-in that signals itself, matching `test_op_timeout.py`'s
``[sys.executable, "-c", ...]`` convention — deliberately NOT a copy of a
system binary such as `/bin/sleep`, which macOS SIGKILLs for a Launch
Constraint Violation and would make these assertions pass for the wrong reason.
"""

from __future__ import annotations

import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG = REPO_ROOT / "src" / "google_workspace_mcp_kernel"

# Every copy of the limiter in this repo, and the name it defines. Parametrized
# rather than spot-checked so a future copy cannot quietly keep the broken
# shape — the same anti-drift stance test_op_timeout.py takes for the eight
# `op` wrappers.
LIMITERS = [
    pytest.param(REPO_ROOT / "start-mcp.sh", "_gwmk_bounded_run", id="start-mcp"),
    pytest.param(REPO_ROOT / "deploy-guard.sh", "_dg_bounded_run", id="deploy-guard"),
    pytest.param(PKG / "install-service.sh", "_gwmk_bounded_run", id="install-service"),
    pytest.param(PKG / "start.sh", "_gwmk_bounded_run", id="start"),
]

# Children that signal themselves. Self-signalling is race-free and needs no
# sleep, so the assertion is on the limiter's status decoding and nothing else.
SELF_KILL = [
    sys.executable,
    "-c",
    "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
]
SELF_TERM = [
    sys.executable,
    "-c",
    "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
]
SLEEPER = [sys.executable, "-c", "import time; time.sleep(20)"]


def _extract(script: Path, func: str) -> str:
    """Pull one shell function definition out of a script.

    The scripts cannot simply be sourced: deploy-guard.sh runs its guard at
    source time and start-mcp.sh/start.sh end in `exec`.
    """
    text = script.read_text()
    match = re.search(rf"^{re.escape(func)}\(\) \{{\n(?:.*?\n)*?^\}}\n", text, re.MULTILINE)
    assert match, (
        f"could not extract {func}() from {script.name} — the function's shape "
        "changed and this fixture needs updating"
    )
    return match.group(0)


@pytest.fixture()
def harness(tmp_path):
    """Run an extracted limiter on a PATH where the perl fallback is the ONLY
    reachable branch, and prove it was taken.

    `command -v timeout` succeeds on the Ubuntu CI runner, and coreutils
    `timeout` already returns 128+signal — so a test that let that branch win
    would pass identically with and without the fix. PATH is narrowed to a
    single dir containing only a `perl` shim, which makes both `timeout` and
    `gtimeout` unresolvable, and the shim touches a marker file so a test that
    somehow missed the perl branch fails loudly instead of silently passing.
    """
    real_perl = shutil.which("perl")
    assert real_perl, "perl is required for the limiter's fallback branch"
    # Resolved here, not through the narrowed PATH below — that PATH exists to
    # hide `timeout`/`gtimeout` from the limiter, not to hide bash from us.
    real_bash = shutil.which("bash")
    assert real_bash, "bash is required to run the extracted limiter"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "perl-branch-taken"
    shim = bin_dir / "perl"
    shim.write_text(f'#!/bin/sh\n: > "$GWMK_PERL_MARKER"\nexec {real_perl} "$@"\n')
    shim.chmod(0o755)

    def run(script: Path, func: str, secs: str, argv: list[str]):
        runner = tmp_path / "run.sh"
        runner.write_text(f'set -u\n{_extract(script, func)}\n{func} "$@"\n')
        result = subprocess.run(
            [real_bash, str(runner), secs, *argv],
            env={"PATH": str(bin_dir), "GWMK_PERL_MARKER": str(marker)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert marker.exists(), (
            "the perl fallback branch did not execute — `timeout`/`gtimeout` "
            "won the branch, so this run proves nothing about the fix"
        )
        return result

    return run


# --------------------------------------------------------------------------
# The regression: an externally delivered signal must not read as success
# --------------------------------------------------------------------------


@pytest.mark.parametrize("script,func", LIMITERS)
def test_sigkilled_child_does_not_exit_zero(harness, script, func):
    """The defect, stated as the thing that actually hurts: a killed child
    must never hand a caller a success code."""
    result = harness(script, func, "30", SELF_KILL)
    assert result.returncode != 0, (
        "limiter reported SUCCESS for a SIGKILLed child — callers branching on "
        "the exit code take the success path on a failed credential read"
    )
    assert result.returncode == 128 + int(signal.SIGKILL)  # 137


@pytest.mark.parametrize("script,func", LIMITERS)
def test_sigtermed_child_does_not_exit_zero(harness, script, func):
    result = harness(script, func, "30", SELF_TERM)
    assert result.returncode != 0
    assert result.returncode == 128 + int(signal.SIGTERM)  # 143


# --------------------------------------------------------------------------
# The behaviour the fix must not disturb
# --------------------------------------------------------------------------


@pytest.mark.parametrize("script,func", LIMITERS)
def test_clean_exit_status_is_still_passed_through(harness, script, func):
    ok = harness(script, func, "30", [sys.executable, "-c", "raise SystemExit(0)"])
    assert ok.returncode == 0
    failed = harness(script, func, "30", [sys.executable, "-c", "raise SystemExit(3)"])
    assert failed.returncode == 3


@pytest.mark.parametrize("script,func", LIMITERS)
def test_our_own_alarm_still_exits_124(harness, script, func):
    """124 stays reserved for the limiter's own timeout — the alarm path TERMs
    the child, and that self-inflicted signal must not be reported as 143."""
    result = harness(script, func, "1", SLEEPER)
    assert result.returncode == 124


# --------------------------------------------------------------------------
# Structural sweep — survives even if the extraction fixture breaks
# --------------------------------------------------------------------------


@pytest.mark.parametrize("script,func", LIMITERS)
def test_no_copy_keeps_the_broken_one_line_form(script, func):
    text = script.read_text()
    assert "exit 124 if $to; exit($st >> 8);" not in text, (
        f"{script.name} still carries the one-line limiter tail that reports a "
        "signal-killed child as exit 0"
    )
    assert "exit(128 + ($st & 127)) if ($st & 127);" in text
