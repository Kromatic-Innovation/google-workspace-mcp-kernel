"""Offline test for the wall-clock bound on deploy-guard.sh's `git fetch`
(google-workspace-mcp-kernel, 2026-09-07).

`deploy-guard.sh` is sourced by start-mcp.sh on every (re)start of a
RunAtLoad=true/KeepAlive=true launchd daemon, and run again every 300s by the
periodic `com.google-workspace-mcp-deploy-guard` agent. Its `git fetch` was
previously unbounded: a network stall (or a stuck credential-helper prompt)
there is a login/interval-time hazard independent of `op` — the exact same
"blocks forever in a context nothing can satisfy" shape the 1Password
hardening targets, one layer over in the drift guard instead of the Keychain.

This uses a `git` shim (real git, wrapped) that sleeps on `fetch` only, so no
real network call is exercised — the origin remains a local bare repo per
test_deploy_guard.py's existing pattern.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD = REPO_ROOT / "deploy-guard.sh"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}

REF = "track"

GIT_SHIM = """#!/usr/bin/env bash
# Real git, except `fetch` sleeps first if STUB_GIT_FETCH_SLEEP is set —
# simulates a hung network/credential-helper call without touching a real
# remote.
for a in "$@"; do
  if [[ "$a" == "fetch" && -n "${{STUB_GIT_FETCH_SLEEP:-}}" ]]; then
    sleep "${{STUB_GIT_FETCH_SLEEP}}"
  fi
done
exec "{real_git}" "$@"
"""


def _git(repo, *args, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV, **(env or {})},
    ).stdout.strip()


@pytest.fixture()
def deploy(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", REF)
    (work / "app.py").write_text("v1\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "add app.py")
    _git(work, "push", "-q", "origin", REF)

    dep = tmp_path / "deploy"
    _git(tmp_path, "clone", "-q", str(origin), str(dep))
    _git(dep, "checkout", "-q", REF)

    real_git = shutil.which("git")
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "git"
    shim.write_text(GIT_SHIM.format(real_git=real_git))
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    return {"origin": origin, "work": work, "deploy": dep, "tmp": tmp_path, "shim_dir": shim_dir}


def _run(deploy, *args, extra_env=None):
    env = {
        **os.environ,
        **GIT_ENV,
        "GWMK_DEPLOY_DIR": str(deploy["deploy"]),
        "GWMK_DEPLOY_REF": REF,
        "GWMK_GUARD_LOG": str(deploy["tmp"] / "guard.log"),
        "PATH": f"{deploy['shim_dir']}:{os.environ['PATH']}",
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(GUARD), *args], capture_output=True, text=True, env=env, timeout=15
    )


def test_hung_fetch_is_bounded_not_a_hang(deploy):
    """A 30s stub hang under a 2s fetch bound must return promptly (as an
    'error' decision, per _dg_check's un-resolvable-ref path), not ride out
    the full stall."""
    import time

    start = time.monotonic()
    r = _run(
        deploy,
        "--check",
        extra_env={"STUB_GIT_FETCH_SLEEP": "30", "GWMK_GUARD_FETCH_TIMEOUT": "2"},
    )
    elapsed = time.monotonic() - start
    # Limiter grace window (TERM, then up to ~5s before KILL) means the bound
    # is timeout+5s, not instant — see start-mcp.sh's identical limiter.
    assert elapsed < 10, f"git fetch was not bounded — took {elapsed:.1f}s"
    assert r.returncode == 20
    assert "error" in r.stdout


def test_fast_fetch_is_unaffected(deploy):
    """The bound must not break the normal, fast path."""
    r = _run(deploy, "--check", extra_env={"GWMK_GUARD_FETCH_TIMEOUT": "2"})
    assert r.returncode == 10  # drift: fresh clone, no marker yet
    assert r.stdout.startswith("drift")
