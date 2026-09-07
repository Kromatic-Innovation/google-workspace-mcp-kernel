"""Hermetic tests for the MCP server's outer per-wrapper timeout (issue #49).

`_run_wrapper`'s outer `asyncio.wait_for` used to fire at the exact same bound
as the inner `op` timeout (both were 30s), so the outer one always won the
race and `op_subprocess.timeout_message()`'s cause-naming diagnostic (missing
OP_SERVICE_ACCOUNT_TOKEN, the usual non-interactive-caller failure) never
reached an MCP caller. `wrapper_timeout_seconds()` now derives the outer bound
from the inner one plus a fixed slack, so the inner bound always expires
first. Separately, a timed-out wrapper subprocess used to be left running
(same orphan-leak shape as issue #43) — `_run_wrapper` now kills and reaps it.

No test invokes the real 1Password CLI or a live wrapper. The "hang" is
simulated with a stdlib sleeper subprocess, exactly as tests/test_op_timeout.py
does.

Requires the `mcp` extra (mcp_server.py imports MCPServer at load); skipped
where it isn't installed, run in CI where `.[dev]` provides it.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("mcp")

from google_workspace_mcp_kernel import mcp_server, op_subprocess  # noqa: E402

# --------------------------------------------------------------------------
# wrapper_timeout_seconds(): the outer-exceeds-inner invariant
# --------------------------------------------------------------------------


def test_default_exceeds_the_op_bound(monkeypatch):
    """AC: the whole issue is that outer must NOT equal (or undercut) inner."""
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.delenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, raising=False)
    assert mcp_server.wrapper_timeout_seconds() > op_subprocess.op_timeout_seconds()


def test_invariant_holds_when_the_op_bound_is_raised(monkeypatch):
    """The outer bound must track a raised inner bound, not just the default."""
    monkeypatch.setenv(op_subprocess.OP_TIMEOUT_ENV_VAR, "120")
    monkeypatch.delenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, raising=False)
    assert mcp_server.wrapper_timeout_seconds() > op_subprocess.op_timeout_seconds()
    assert mcp_server.wrapper_timeout_seconds() == 120 + mcp_server.WRAPPER_TIMEOUT_SLACK_SECONDS


def test_env_override_honoured_when_comfortably_above_the_op_bound(monkeypatch):
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.setenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, "90")
    assert mcp_server.wrapper_timeout_seconds() == 90.0


@pytest.mark.parametrize("raw", ["30", "10", "0.5"])
def test_env_override_at_or_below_op_bound_is_clamped_up(monkeypatch, raw, capsys):
    """An override that would recreate the race is clamped, not honoured, and
    a warning is written to stderr rather than failing silently."""
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.setenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, raw)
    floor = op_subprocess.op_timeout_seconds() + mcp_server.WRAPPER_TIMEOUT_SLACK_SECONDS

    result = mcp_server.wrapper_timeout_seconds()

    assert result == floor
    assert result > op_subprocess.op_timeout_seconds()
    err = capsys.readouterr().err
    assert mcp_server.WRAPPER_TIMEOUT_ENV_VAR in err
    assert raw in err or f"{float(raw):g}" in err


@pytest.mark.parametrize(
    "raw", ["", "   ", "not-a-number", "0", "-1", "nan", "inf", "-inf", "Infinity"]
)
def test_garbage_env_values_fall_back_to_the_floor(monkeypatch, raw):
    """Mirrors op_timeout_seconds()'s tolerant parsing: a bad tunable on the
    serving path must not take the daemon offline."""
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.setenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, raw)
    floor = op_subprocess.op_timeout_seconds() + mcp_server.WRAPPER_TIMEOUT_SLACK_SECONDS
    assert mcp_server.wrapper_timeout_seconds() == floor


def test_unset_env_var_falls_back_to_the_floor(monkeypatch):
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.delenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, raising=False)
    floor = op_subprocess.op_timeout_seconds() + mcp_server.WRAPPER_TIMEOUT_SLACK_SECONDS
    assert mcp_server.wrapper_timeout_seconds() == floor


# --------------------------------------------------------------------------
# _run_wrapper: timeout raises RuntimeError and leaves no surviving child
# --------------------------------------------------------------------------


def test_run_wrapper_timeout_raises_runtime_error_and_kills_the_child(monkeypatch, tmp_path):
    # _run_wrapper always shells out via `sys.executable <wrapper> --account
    # <account> *args`, so the "wrapper" under test has to be a real script —
    # give it one that just hangs, mirroring test_op_timeout.py's sleeper idiom.
    sleeper_script = tmp_path / "hangs_forever.py"
    sleeper_script.write_text("import time\ntime.sleep(5)\n")

    monkeypatch.setattr(mcp_server, "wrapper_timeout_seconds", lambda: 0.2)

    captured: list[asyncio.subprocess.Process] = []
    real_create_subprocess_exec = asyncio.create_subprocess_exec

    async def spying_create_subprocess_exec(*args, **kwargs):
        proc = await real_create_subprocess_exec(*args, **kwargs)
        captured.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spying_create_subprocess_exec)

    async def run():
        with pytest.raises(RuntimeError) as excinfo:
            await mcp_server._run_wrapper(sleeper_script, [])
        return excinfo

    excinfo = asyncio.run(run())
    message = str(excinfo.value)
    assert sleeper_script.name in message
    assert "0.2" in message

    assert captured, "_run_wrapper did not spawn through create_subprocess_exec"
    proc = captured[0]
    assert proc.returncode is not None


def test_override_between_op_bound_and_default_floor_is_honoured(monkeypatch, capsys):
    """An override with LESS than the default slack is still honoured.

    The invariant #49 turns on is `outer > inner`, strictly — not any
    particular margin. WRAPPER_TIMEOUT_SLACK_SECONDS is the default margin,
    so an operator who deliberately names a tighter one (35s against a 30s
    `op` bound) gets it: the inner exception only has to propagate up one
    process boundary. Clamping here would override a legitimate call for no
    safety gain, and the strict inequality still holds.
    """
    monkeypatch.delenv(op_subprocess.OP_TIMEOUT_ENV_VAR, raising=False)
    monkeypatch.setenv(mcp_server.WRAPPER_TIMEOUT_ENV_VAR, "35")

    value = mcp_server.wrapper_timeout_seconds()

    assert value == 35.0
    assert value > op_subprocess.op_timeout_seconds()
    # Honoured, not clamped — so nothing is warned about.
    assert capsys.readouterr().err == ""
