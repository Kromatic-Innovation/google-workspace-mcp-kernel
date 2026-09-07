#!/usr/bin/env python3
"""Hermetic tests for the OP_LOAD_DESKTOP_APP_SETTINGS default (issue #52).

The macOS TCC prompt "python3.11 would like to access data from other apps"
is `op` reading the 1Password desktop app's group container to discover
desktop-app integration settings; TCC attributes the prompt to the parent
that spawned the short-lived `op` child (the venv interpreter), not to `op`
itself. `op_subprocess.run_op()` now sets OP_LOAD_DESKTOP_APP_SETTINGS=false
in every `op` child's environment unless the caller already set it, so the
fix holds regardless of which entrypoint invoked the wrapper.

No test invokes the real 1Password CLI, touches a live vault, needs a token
present, or requires macOS/TCC. `run_op()` is exercised end-to-end against a
real stdlib subprocess (never a mocked Popen) so the environment plumbing is
actually proven, not merely asserted about a call's kwargs.
"""

from __future__ import annotations

import sys

import pytest

from google_workspace_mcp_kernel import op_subprocess


def _print_env_var(name: str) -> list[str]:
    """argv for a stdlib child that prints one env var (or '<unset>')."""
    return [
        sys.executable,
        "-c",
        f"import os; print(os.environ.get({name!r}, '<unset>'))",
    ]


# --------------------------------------------------------------------------
# op_child_env(): unit-level, no subprocess involved
# --------------------------------------------------------------------------


def test_op_child_env_defaults_to_false_when_unset():
    base = {"SOME_OTHER_VAR": "x"}
    env = op_subprocess.op_child_env(base)
    assert env[op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR] == "false"


@pytest.mark.parametrize("inherited", ["true", "false"])
def test_op_child_env_preserves_an_explicit_inherited_value(inherited):
    base = {op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR: inherited}
    env = op_subprocess.op_child_env(base)
    assert env[op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR] == inherited


def test_op_child_env_passes_the_rest_of_the_environment_through():
    base = {
        "GWMK_SENTINEL_KEY": "sentinel-value",
        op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR: "true",
    }
    env = op_subprocess.op_child_env(base)
    assert env["GWMK_SENTINEL_KEY"] == "sentinel-value"


# --------------------------------------------------------------------------
# run_op(): end-to-end — real subprocess, no mocked Popen
# --------------------------------------------------------------------------


def test_run_op_sets_the_flag_in_the_real_child_by_default(monkeypatch):
    monkeypatch.delenv(op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR, raising=False)
    out = op_subprocess.run_op(
        _print_env_var(op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR)
    )
    assert out.strip() == "false"


def test_run_op_preserves_an_explicit_inherited_override_end_to_end(monkeypatch):
    monkeypatch.setenv(op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR, "true")
    out = op_subprocess.run_op(
        _print_env_var(op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR)
    )
    assert out.strip() == "true"


# --------------------------------------------------------------------------
# timeout_message(): TCC named alongside the existing token diagnostic
# --------------------------------------------------------------------------


def test_timeout_message_names_tcc_and_still_names_the_token_variable(monkeypatch):
    monkeypatch.delenv(op_subprocess.TOKEN_ENV_VAR, raising=False)
    message = op_subprocess.timeout_message(["op", "item", "get", "Some Item"], 30.0)
    assert "TCC" in message
    assert "consent" in message.lower()
    assert op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR in message
    # existing token-state coverage must still hold — this is an addition,
    # not a replacement.
    assert op_subprocess.TOKEN_ENV_VAR in message
    assert "OP_SERVICE_ACCOUNT_TOKEN is NOT set" in message


def test_timeout_message_still_leaks_no_secret_material(monkeypatch):
    """The new sentence must not reopen the leak guard the old one closed."""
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


def test_empty_inherited_value_is_treated_as_unset(monkeypatch):
    """A blank OP_LOAD_DESKTOP_APP_SETTINGS is nobody's deliberate override.

    This module already learned the lesson one variable over: an EMPTY
    OP_SERVICE_ACCOUNT_TOKEN is worse than an absent one, because it is exactly
    the value that makes `op` block on desktop-app approval. A blank value here
    must not silently re-enable the container read that issue #52 is about.
    """
    for blank in ("", "   "):
        monkeypatch.setenv(op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR, blank)
        env = op_subprocess.op_child_env()
        assert env[op_subprocess.DESKTOP_APP_SETTINGS_ENV_VAR] == "false"
