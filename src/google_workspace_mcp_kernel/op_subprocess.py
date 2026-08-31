"""Bounded subprocess execution for the 1Password (`op`) CLI.

Every wrapper in this package resolves its Google OAuth credentials by shelling
out to the `op` CLI. Historically each wrapper carried its own copy of a helper
that called ``subprocess.check_output`` with **no timeout**, so a caller that
could not authenticate non-interactively blocked forever instead of failing:
`op` waits on an interactive unlock a daemon can never provide (see issue #43 —
an 11-minute LaunchAgent stall and two orphaned calls found hung after an hour).

This module is the single place that behaviour lives. Every wrapper's
``op_run`` / ``_op_run`` delegates here, so the timeout cannot drift back out of
one of them.

Environment:
    GWMK_OP_TIMEOUT_SECONDS — override the default 30s bound (matches the
        ``timeout=30`` already passed to every ``urllib.request.urlopen`` call
        in the same modules). A missing, unparseable, or non-positive value
        falls back to the default rather than raising: this sits on the
        credential path, where a misconfigured tunable must not be the thing
        that takes an account offline.
"""

from __future__ import annotations

import math
import os
import subprocess

DEFAULT_OP_TIMEOUT_SECONDS = 30.0
OP_TIMEOUT_ENV_VAR = "GWMK_OP_TIMEOUT_SECONDS"
TOKEN_ENV_VAR = "OP_SERVICE_ACCOUNT_TOKEN"

# How long to wait for a killed child to be reaped before giving up on it.
_REAP_TIMEOUT_SECONDS = 5.0


def op_timeout_seconds() -> float:
    """Return the configured `op` timeout in seconds.

    Falls back to DEFAULT_OP_TIMEOUT_SECONDS when the env var is unset, empty,
    unparseable, or not strictly positive.
    """
    raw = os.environ.get(OP_TIMEOUT_ENV_VAR)
    if raw is None or not raw.strip():
        return DEFAULT_OP_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_OP_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0:
        # NaN and inf both parse cleanly as floats. `inf` in particular would
        # silently restore the unbounded wait this module exists to remove.
        return DEFAULT_OP_TIMEOUT_SECONDS
    return value


def _describe_command(args: list[str]) -> str:
    """Identify the `op` invocation without echoing any argument that could
    carry sensitive material.

    Only the leading subcommand tokens are used (``op item get``, ``op read``).
    Item titles, vault names, and ``op://`` field paths are deliberately
    dropped: they are references rather than secrets, but the stage is what a
    diagnosing reader actually needs and the narrower string cannot regress
    into a leak.
    """
    return " ".join(args[:3]) if args else "op"


def timeout_message(args: list[str], timeout: float) -> str:
    """Build the diagnostic raised when `op` does not respond in time.

    The message names the likely cause and the fix, because misdiagnosis is the
    second cost of this bug — an unbounded hang is indistinguishable from a slow
    call and gets reported as an access or permissions problem.

    It never reads or reproduces the value of OP_SERVICE_ACCOUNT_TOKEN. Whether
    the variable is *set* is reported (a fact about configuration, not secret
    material); its value, length, and any prefix or suffix are not.
    """
    if TOKEN_ENV_VAR in os.environ:
        token_state = (
            f"{TOKEN_ENV_VAR} IS set in this process, so the block is not a missing "
            "token — check that `op` can reach the 1Password service, or raise the timeout."
        )
    else:
        token_state = (
            f"{TOKEN_ENV_VAR} is NOT set in this process. That is the usual cause: a "
            "non-interactive caller (launchd job, cron entry, daemon) inherits a minimal "
            f"environment, so `op` blocks waiting on an interactive unlock that never "
            f"comes. Set {TOKEN_ENV_VAR} in the calling process's environment."
        )
    return (
        f"1Password CLI (`op`) did not respond within {timeout:g}s and was terminated "
        f"(command: `{_describe_command(args)}`). {token_state} "
        f"Set {OP_TIMEOUT_ENV_VAR} to raise the bound if the call is genuinely slow "
        f"rather than blocked."
    )


def run_op(
    args: list[str],
    *,
    merge_stderr: bool = True,
    timeout: float | None = None,
) -> str:
    """Run an `op` command and return its stdout, bounded by a timeout.

    Args:
        args: the full argv, e.g. ``["op", "read", "op://vault/item/field"]``.
        merge_stderr: when True (the default, matching the wrappers) stderr is
            folded into stdout and a non-zero exit raises with the combined
            output. When False (``google_reauth``) stderr is captured
            separately and preferred in the error message.
        timeout: seconds to wait; defaults to :func:`op_timeout_seconds`.

    Raises:
        RuntimeError: if `op` is not installed, exits non-zero, or does not
            respond within the timeout. On timeout the child is killed and
            reaped rather than left orphaned.
    """
    limit = op_timeout_seconds() if timeout is None else timeout
    stderr_target = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    try:
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=stderr_target,
            text=True,
        )
    except FileNotFoundError:
        raise RuntimeError("1Password CLI (`op`) not found.")

    try:
        stdout, stderr = proc.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        # Kill and reap. A hung `op` left running is a leak in its own right —
        # two such processes were found alive over an hour after their callers
        # had given up (issue #43).
        proc.kill()
        try:
            proc.communicate(timeout=_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:  # pragma: no cover - kill(2) ignored
            pass
        raise RuntimeError(timeout_message(args, limit))

    if proc.returncode != 0:
        detail = (stdout or "").strip() if merge_stderr else ((stderr or "").strip() or (stdout or "").strip())
        raise RuntimeError(detail)
    return stdout
