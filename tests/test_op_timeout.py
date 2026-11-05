#!/usr/bin/env python3
"""Hermetic tests for the bounded `op` runner (issue #43).

`op_run()` used to call ``subprocess.check_output`` with no ``timeout=``, so a
non-interactive caller with no OP_SERVICE_ACCOUNT_TOKEN blocked forever waiting
on an interactive unlock. These tests pin the bound, the diagnostic, the child
kill, and — via a parametrized sweep — the fact that *every* wrapper carries the
behaviour rather than a subset that can drift apart again.

No test invokes the real 1Password CLI, touches a live vault, or needs a token
present. The "hang" is simulated with a stdlib sleeper subprocess
(``sys.executable -c "time.sleep(...)"``), never by calling `op`.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

import pytest

from google_workspace_mcp_kernel import (
    gmail_wrapper,
    google_calendar_wrapper,
    google_contacts_wrapper,
    google_docs_wrapper,
    google_drive_wrapper,
    google_maps_wrapper,
    google_reauth,
    google_sheets_wrapper,
    op_subprocess,
)

# Every wrapper helper that shells out to `op`, and the attribute it exposes.
# The issue named four; the repo carried eight. All eight are covered here so a
# future copy cannot quietly go unbounded again.
OP_HELPERS = [
    pytest.param(gmail_wrapper, "op_run", id="gmail"),
    pytest.param(google_calendar_wrapper, "op_run", id="calendar"),
    pytest.param(google_contacts_wrapper, "_op_run", id="contacts"),
    pytest.param(google_drive_wrapper, "op_run", id="drive"),
    pytest.param(google_docs_wrapper, "op_run", id="docs"),
    pytest.param(google_maps_wrapper, "op_run", id="maps"),
    pytest.param(google_sheets_wrapper, "_op_run", id="sheets"),
    pytest.param(google_reauth, "_op_run", id="reauth"),
]

# A stand-in for `op` that outlives every timeout these tests set. Kept short
# (10x the 0.5s bounds below, not 60x) so a regression in the timeout wiring
# fails fast and legibly instead of stalling the suite for minutes.
SLEEPER = [sys.executable, "-c", "import time; time.sleep(5)"]


def _echo(text: str, *, code: int = 0, stream: str = "stdout") -> list[str]:
    """argv for a stdlib stand-in that writes `text` and exits with `code`."""
    target = "sys.stdout" if stream == "stdout" else "sys.stderr"
    return [
        sys.executable,
        "-c",
        f"import sys; {target}.write({text!r}); sys.exit({code})",
    ]


# --------------------------------------------------------------------------
# Timeout resolution
# --------------------------------------------------------------------------


def test_default_timeout_is_thirty_seconds(monkeypatch):
    """Unset env → the 30s default, matching the urlopen(timeout=30) calls."""
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    assert op_subprocess.op_timeout_seconds() == 30.0
    assert op_subprocess.DEFAULT_OP_TIMEOUT_SECONDS == 30.0


def test_env_var_overrides_the_default(monkeypatch):
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, "5.5")
    assert op_subprocess.op_timeout_seconds() == 5.5


@pytest.mark.parametrize(
    "raw", ["", "   ", "not-a-number", "0", "-1", "nan", "inf", "-inf", "Infinity"]
)
def test_unusable_env_values_fall_back_to_the_default(monkeypatch, raw):
    """A misconfigured tunable must not be what takes an account offline."""
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raw)
    assert op_subprocess.op_timeout_seconds() == 30.0


# --------------------------------------------------------------------------
# run_op: existing behaviour preserved
# --------------------------------------------------------------------------


def test_fast_success_returns_stdout():
    assert op_subprocess.run_op(_echo("secret-ish-payload\n")) == "secret-ish-payload\n"


def test_non_zero_exit_raises_runtime_error_with_the_output():
    """Pre-existing behaviour: combined output becomes the RuntimeError text."""
    with pytest.raises(RuntimeError) as excinfo:
        op_subprocess.run_op(_echo("[ERROR] item not found\n", code=1))
    assert "item not found" in str(excinfo.value)


def test_non_zero_exit_prefers_stderr_when_streams_are_split():
    """google_reauth's semantics: stderr wins over stdout in the message."""
    argv = [
        sys.executable,
        "-c",
        "import sys; sys.stdout.write('noise'); sys.stderr.write('real cause'); sys.exit(1)",
    ]
    with pytest.raises(RuntimeError) as excinfo:
        op_subprocess.run_op(argv, merge_stderr=False)
    assert str(excinfo.value) == "real cause"


def test_missing_binary_raises_the_original_message():
    with pytest.raises(RuntimeError) as excinfo:
        op_subprocess.run_op(["definitely-not-a-real-binary-43", "item", "get"])
    assert str(excinfo.value) == "1Password CLI (`op`) not found."


# --------------------------------------------------------------------------
# run_op: the new timeout behaviour
# --------------------------------------------------------------------------


def test_hang_raises_instead_of_blocking_forever():
    with pytest.raises(RuntimeError) as excinfo:
        op_subprocess.run_op(SLEEPER, timeout=0.5)
    message = str(excinfo.value)
    assert "did not respond within 0.5s" in message
    assert "OP_SERVICE_ACCOUNT_TOKEN" in message


def test_timeout_message_names_cause_and_fix_when_token_is_absent(monkeypatch):
    monkeypatch.delenv(op_subprocess.TOKEN_ENV_VAR, raising=False)
    message = op_subprocess.timeout_message(["op", "item", "get", "Some Item"], 30.0)
    assert "OP_SERVICE_ACCOUNT_TOKEN is NOT set" in message
    assert "interactive unlock" in message
    assert "op item get" in message
    assert op_subprocess.OP_TIMEOUT_ENV_VAR in message


def test_timeout_message_says_so_when_the_token_is_present(monkeypatch):
    """A set token redirects the reader away from the usual cause."""
    monkeypatch.setenv(op_subprocess.TOKEN_ENV_VAR, "ops_" + "A" * 40)
    message = op_subprocess.timeout_message(["op", "read", "op://v/i/f"], 30.0)
    assert "IS set in this process" in message


def test_timeout_message_leaks_no_secret_material(monkeypatch):
    """No token value, no prefix, no suffix, no length — AC3."""
    token = "ops_" + "S3CR3T" * 8
    monkeypatch.setenv(op_subprocess.TOKEN_ENV_VAR, token)
    message = op_subprocess.timeout_message(
        ["op", "item", "get", "Google OAuth Client", "--vault", "Agent Tools"], 30.0
    )
    assert token not in message
    for size in range(4, 13):
        assert token[:size] not in message
        assert token[-size:] not in message
    assert str(len(token)) not in message
    # Arguments past the subcommand are dropped, so no item or vault name rides
    # along either.
    assert "Google OAuth Client" not in message
    assert "Agent Tools" not in message


def test_timed_out_child_is_killed_not_orphaned(monkeypatch):
    """AC4 — the observed leak was two `op` processes alive an hour later."""
    started = subprocess.Popen(
        SLEEPER, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    captured = []

    def fake_popen(*args, **kwargs):
        captured.append(started)
        return started

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    with pytest.raises(RuntimeError):
        op_subprocess.run_op(SLEEPER, timeout=0.5)

    assert captured, "run_op did not spawn through subprocess.Popen"
    # The child has been reaped: a returncode is set and the pid is gone.
    assert started.poll() is not None
    with pytest.raises(OSError):
        os.kill(started.pid, 0)


# --------------------------------------------------------------------------
# Every wrapper carries the behaviour (AC5, anti-drift)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("module,attr", OP_HELPERS)
def test_every_wrapper_helper_is_bounded(module, attr, monkeypatch):
    """Behavioural sweep: each helper raises the timeout error, so none of the
    eight copies can quietly go back to blocking forever."""
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, "0.5")
    helper = getattr(module, attr)
    with pytest.raises(RuntimeError) as excinfo:
        helper(SLEEPER + ["--gwmk-test-marker"])
    assert "did not respond within" in str(excinfo.value)


@pytest.mark.parametrize("module,attr", OP_HELPERS)
def test_every_wrapper_helper_routes_through_the_shared_runner(module, attr, monkeypatch):
    """Structural sweep: the helper delegates rather than re-implementing."""
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, "0.5")
    helper = getattr(module, attr)
    if helper is op_subprocess.run_op:
        return  # a direct alias — delegation is definitional
    # google_reauth keeps a thin delegate for its split-stream error text. It
    # binds `run_op` as its own module-level name, so patch it there.
    calls = []
    monkeypatch.setattr(
        module, "run_op", lambda *a, **kw: calls.append((a, kw)) or "ok"
    )
    assert helper(["op", "read", "op://v/i/f"]) == "ok"
    assert calls and calls[0][1].get("merge_stderr") is False


@pytest.mark.parametrize("module,attr", OP_HELPERS)
def test_no_wrapper_calls_check_output_directly(module, attr):
    """The unbounded call must not survive anywhere in the package source."""
    source = open(module.__file__, encoding="utf-8").read()
    assert "subprocess.check_output" not in source


def test_wrapper_helpers_are_bounded_by_the_env_var(monkeypatch):
    """The override reaches the wrappers, not just the shared module."""
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, "0.4")
    with pytest.raises(RuntimeError) as excinfo:
        gmail_wrapper.op_run(SLEEPER)
    assert "did not respond within 0.4s" in str(excinfo.value)


# --------------------------------------------------------------------------
# Standalone-script import mode (mcp_server.py shells out as `python3 <f>.py`)
# --------------------------------------------------------------------------


def _load_outside_package(filename: str):
    """Load a wrapper by file path, with no parent package.

    This forces the `except ImportError` leg of the dual-mode guard — the same
    resolution path a standalone `python3 <wrapper>.py` run takes, which
    `mcp_server.py` depends on. `test_token_cache.py` covers six wrappers this
    way incidentally; google_maps_wrapper and google_reauth are covered only
    here.
    """
    wrapper_dir = os.path.dirname(os.path.abspath(op_subprocess.__file__))
    if wrapper_dir not in sys.path:
        sys.path.insert(0, wrapper_dir)
    spec = importlib.util.spec_from_file_location(
        f"_gwtest_standalone_{filename[:-3]}", os.path.join(wrapper_dir, filename)
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("module,attr", OP_HELPERS)
def test_bare_fallback_import_resolves_the_shared_runner(module, attr):
    """The bare `from op_subprocess import run_op` fallback must resolve, or the
    wrapper dies at import time when run as a standalone script."""
    standalone = _load_outside_package(os.path.basename(module.__file__))
    assert standalone.__package__ in (None, "")
    assert callable(getattr(standalone, attr))


# --- run_op(input_text=...) stdin plumbing (issue #63) -----------------------
class _FakeProc:
    returncode = 0

    def communicate(self, input=None, timeout=None):
        _FakeProc.seen_input = input
        return "", ""


def test_run_op_pipes_stdin_only_when_input_given(monkeypatch):
    from google_workspace_mcp_kernel import op_subprocess

    kwargs_seen = []

    def fake_popen(args, **kw):
        kwargs_seen.append(kw)
        return _FakeProc()

    monkeypatch.setattr(op_subprocess.subprocess, "Popen", fake_popen)
    op_subprocess.run_op(["op", "item", "edit", "x"], input_text="{}")
    assert kwargs_seen[-1]["stdin"] == subprocess.PIPE
    assert _FakeProc.seen_input == "{}"
    op_subprocess.run_op(["op", "read", "x"])
    assert kwargs_seen[-1]["stdin"] is None
    assert _FakeProc.seen_input is None
