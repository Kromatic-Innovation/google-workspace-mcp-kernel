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
    OP_LOAD_DESKTOP_APP_SETTINGS — every `op` child spawned by `run_op` gets
        this set to "false" unless it is already set in the parent
        environment (see `op_child_env`, issue #52). Turns off `op`'s
        desktop-app integration, which is what triggers the recurring macOS
        TCC "...would like to access data from other apps" prompt.
"""

from __future__ import annotations

import math
import os
import subprocess
from collections.abc import Mapping

DEFAULT_OP_TIMEOUT_SECONDS = 30.0
OP_TIMEOUT_ENV_VAR = "GWMK_OP_TIMEOUT_SECONDS"
TOKEN_ENV_VAR = "OP_SERVICE_ACCOUNT_TOKEN"

# How long to wait for a killed child to be reaped before giving up on it.
_REAP_TIMEOUT_SECONDS = 5.0

# issue #52: the recurring macOS TCC prompt "python3.11 would like to access
# data from other apps" is `op` reading the 1Password desktop app's group
# container to discover desktop-app integration settings. TCC attributes the
# prompt to the *responsible process* — for a short-lived `op` child that is
# the parent that spawned it, i.e. the venv's own python3.11, not `op` itself.
# PR #51 set this in the three shell entrypoints (start-mcp.sh, start.sh,
# install-service.sh), but that only covers `op` calls that happen to be
# spawned through one of those. A wrapper invoked directly — by an operator,
# by a downstream consumer that imports this kernel, or by any other parent —
# still spawns `op` with desktop-app integration on and re-triggers the
# prompt. Setting it here, in the Python that actually calls
# subprocess.Popen(["op", ...]), makes it hold for every consumer regardless
# of entrypoint, and survives a venv rebuild (the entrypoint scripts do not).
DESKTOP_APP_SETTINGS_ENV_VAR = "OP_LOAD_DESKTOP_APP_SETTINGS"


def op_child_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the environment for a spawned `op` child.

    Copies `base` (defaulting to the current process environment) and turns
    off `op`'s desktop-app integration unless the caller already set an
    explicit value. Desktop-app integration is what reads the 1Password
    desktop app's group container and triggers the TCC prompt above; the
    default-off behaviour only applies to the *unset* case so an operator
    debugging desktop-app integration can still turn it back on by setting
    the variable themselves — this function must not clobber that override.
    """
    env = dict(os.environ if base is None else base)
    # An EMPTY value counts as unset, not as an override. This module already
    # learned that lesson one variable over: an empty OP_SERVICE_ACCOUNT_TOKEN
    # is worse than an absent one, because it is exactly the value that makes
    # `op` block on desktop-app approval. A blank
    # OP_LOAD_DESKTOP_APP_SETTINGS is nobody's deliberate override, so treat
    # it as absent rather than letting it silently re-enable the container read.
    if not env.get(DESKTOP_APP_SETTINGS_ENV_VAR, "").strip():
        env[DESKTOP_APP_SETTINGS_ENV_VAR] = "false"
    return env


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
        f"rather than blocked. The other usual cause is a macOS TCC consent dialog "
        f"(\"...would like to access data from other apps\"); {DESKTOP_APP_SETTINGS_ENV_VAR}"
        f"=false, which this module now sets by default, removes the desktop-app "
        f"container read that triggers it."
    )


def run_op(
    args: list[str],
    *,
    merge_stderr: bool = True,
    timeout: float | None = None,
    input_text: str | None = None,
) -> str:
    """Run an `op` command and return its stdout, bounded by a timeout.

    Args:
        args: the full argv, e.g. ``["op", "read", "op://vault/item/field"]``.
        merge_stderr: when True (the default, matching the wrappers) stderr is
            folded into stdout and a non-zero exit raises with the combined
            output. When False (``google_reauth``) stderr is captured
            separately and preferred in the error message.
        timeout: seconds to wait; defaults to :func:`op_timeout_seconds`.
        input_text: optional text piped to the child's stdin. Used to hand `op`
            a JSON item template so a secret never appears in argv (visible to
            other processes via `ps`).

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
            stdin=subprocess.PIPE if input_text is not None else None,
            text=True,
            env=op_child_env(),
        )
    except FileNotFoundError:
        raise RuntimeError("1Password CLI (`op`) not found.")

    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=limit)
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
