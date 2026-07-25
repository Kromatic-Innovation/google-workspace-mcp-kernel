"""Offline tests for the deterministic-deploy drift guard (deploy-guard.sh, #9).

These exercise the guard's git-sync engine against local throwaway repos — no
network, no launchd, no real `pip install`. The reinstall and daemon-restart
steps are stubbed via the guard's documented test hooks
(GWMK_GUARD_INSTALL_CMD / GWMK_GUARD_KICKSTART_CMD), so the tests assert exactly
*when* the guard reinstalls and restarts, which is the behavior #9 is about.

The macOS launchd wiring (the plists in start-mcp.sh / install-deploy-guard.sh)
cannot run on the Linux CI runner; those are covered by static assertions plus
pattern-parity with the already-shipped daemon plist.
"""

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD = REPO_ROOT / "deploy-guard.sh"

# Deterministic identities so the temp repos need no global git config (CI).
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


def _commit(repo, name, content):
    (Path(repo) / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


# The deploy ref is parametric (GWMK_DEPLOY_REF). Tests track a neutrally-named
# branch instead of `main` so a local "no commits on main" git hook can't refuse
# the fixture's commits — and so the tests double as coverage that the ref is
# configurable. In production the deploy clone tracks `main`.
REF = "track"


@pytest.fixture()
def deploy(tmp_path):
    """A deploy clone whose `origin` is a local bare repo (offline FF works)."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", REF)
    sha = _commit(work, "app.py", "v1\n")
    _git(work, "push", "-q", "origin", REF)

    dep = tmp_path / "deploy"
    _git(tmp_path, "clone", "-q", str(origin), str(dep))
    _git(dep, "checkout", "-q", REF)
    return {"origin": origin, "work": work, "deploy": dep, "sha": sha, "tmp": tmp_path}


def _run(deploy, *args, extra_env=None):
    env = {
        **os.environ,
        **GIT_ENV,
        "GWMK_DEPLOY_DIR": str(deploy["deploy"]),
        "GWMK_DEPLOY_REF": REF,
        "GWMK_GUARD_LOG": str(deploy["tmp"] / "guard.log"),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(GUARD), *args], capture_output=True, text=True, env=env
    )


def _marker(deploy):
    m = deploy["deploy"] / ".venv" / ".deploy-sha"
    return m.read_text().strip() if m.exists() else None


def _advance_origin(deploy, name="app2.py", content="v2\n"):
    sha = _commit(deploy["work"], name, content)
    _git(deploy["work"], "push", "-q", "origin", REF)
    return sha


# --------------------------------------------------------------------------- #


def test_check_pre_activation_when_not_a_checkout(tmp_path):
    env = {
        **os.environ,
        "GWMK_DEPLOY_DIR": str(tmp_path / "nope"),
        "GWMK_GUARD_LOG": str(tmp_path / "g.log"),
    }
    r = subprocess.run(
        ["bash", str(GUARD), "--check"], capture_output=True, text=True, env=env
    )
    assert r.returncode == 0
    assert "pre-activation" in r.stdout


def test_check_reports_drift_without_marker_then_in_sync_after_sync(deploy):
    # Fresh clone, no marker yet -> drift.
    r = _run(deploy, "--check")
    assert r.returncode == 10, r.stdout
    assert r.stdout.startswith("drift")

    # Sourced sync (no args) with a stubbed reinstall that drops a sentinel.
    sentinel = deploy["tmp"] / "installed"
    r = _run(deploy, extra_env={"GWMK_GUARD_INSTALL_CMD": f"touch {sentinel}"})
    assert r.returncode == 0, r.stderr
    assert sentinel.exists(), "reinstall must run on drift"
    assert _marker(deploy) == deploy["sha"], "marker stamped to synced sha"

    # Now in-sync.
    r = _run(deploy, "--check")
    assert r.returncode == 0
    assert r.stdout.strip() == f"in-sync {deploy['sha']}"


def test_sync_fast_forwards_and_reinstalls_on_new_main(deploy):
    # Prime an in-sync state at v1.
    (deploy["deploy"] / ".venv").mkdir()
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")

    new_sha = _advance_origin(deploy)
    assert new_sha != deploy["sha"]

    # Drift is detected, checkout fast-forwards, reinstall runs, marker re-stamps.
    sentinel = deploy["tmp"] / "installed2"
    r = _run(deploy, extra_env={"GWMK_GUARD_INSTALL_CMD": f"touch {sentinel}"})
    assert r.returncode == 0, r.stderr
    assert sentinel.exists()
    assert _git(deploy["deploy"], "rev-parse", "HEAD") == new_sha
    assert _marker(deploy) == new_sha


def test_in_sync_skips_reinstall(deploy):
    (deploy["deploy"] / ".venv").mkdir()
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")

    sentinel = deploy["tmp"] / "should-not-run"
    r = _run(deploy, extra_env={"GWMK_GUARD_INSTALL_CMD": f"touch {sentinel}"})
    assert r.returncode == 0
    assert not sentinel.exists(), "in-sync must not reinstall"


def test_diverged_checkout_aborts_loudly(deploy):
    # Local commit on the deploy checkout that origin never sees...
    _commit(deploy["deploy"], "local.py", "local\n")
    # ...and origin advances elsewhere -> non-fast-forward.
    _advance_origin(deploy)

    r = _run(deploy)
    assert r.returncode == 1, "diverged worktree must abort, not silently run stale"
    log = (deploy["tmp"] / "guard.log").read_text()
    assert "fast-forward" in log and "ABORT" in log


def test_transient_fetch_failure_proceeds_but_check_reports_error(deploy):
    # Point origin at a dead path so `git fetch` fails.
    _git(deploy["deploy"], "remote", "set-url", "origin", str(deploy["tmp"] / "gone.git"))

    # Sourced sync must NOT block the daemon on a network blip.
    r = _run(deploy)
    assert r.returncode == 0, "transient fetch failure proceeds with current build"

    # --check surfaces it as an error decision (no mutation).
    r = _run(deploy, "--check")
    assert r.returncode == 20
    assert "error" in r.stdout


def test_sync_and_restart_kickstarts_only_on_change(deploy):
    kicked = deploy["tmp"] / "kicked"
    install = deploy["tmp"] / "inst"
    env = {
        "GWMK_GUARD_INSTALL_CMD": f"touch {install}",
        "GWMK_GUARD_KICKSTART_CMD": f"touch {kicked}",
    }

    # Drift -> sync changes -> restart fires.
    r = _run(deploy, "--sync-and-restart", extra_env=env)
    assert r.returncode == 0, r.stderr
    assert kicked.exists(), "daemon restart must fire after a real sync"

    # Second pass is in-sync -> no restart.
    kicked.unlink()
    r = _run(deploy, "--sync-and-restart", extra_env=env)
    assert r.returncode == 0
    assert not kicked.exists(), "no restart when nothing changed"


# --------------------------------------------------------------------------- #
# Non-editable install contract (#18)
# --------------------------------------------------------------------------- #

EDITABLE_PTH = "_editable_impl_google_workspace_mcp_kernel.pth"


def _mk_venv(deploy, *, editable=False, pkg_dir=True, distinfo=True, pyver="python3.11"):
    """Build a fake deploy-venv site-packages state under deploy/.venv.

    Mirrors the real layout the guard inspects: an editable `.pth`, the
    importable package dir, and the `*.dist-info` metadata dir — the three
    signals `_dg_editable_violation` keys on.
    """
    sp = deploy["deploy"] / ".venv" / "lib" / pyver / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    if distinfo:
        (sp / "google_workspace_mcp_kernel-0.1.0.dist-info").mkdir(exist_ok=True)
    if pkg_dir:
        pkg = sp / "google_workspace_mcp_kernel"
        pkg.mkdir(exist_ok=True)
        (pkg / "__init__.py").write_text("")
    if editable:
        (sp / EDITABLE_PTH).write_text("import _editable_impl_google_workspace_mcp_kernel\n")
    return sp


def test_check_fails_loud_on_editable_pth_without_mutating(deploy):
    sp = _mk_venv(deploy, editable=True, pkg_dir=True)
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")

    r = _run(deploy, "--check")
    assert r.returncode == 30, (r.stdout, r.stderr)
    assert r.stdout.startswith("editable")
    # `--check` must never rewrite the venv.
    assert (sp / EDITABLE_PTH).exists(), "--check must not repair the editable install"


def test_check_fails_loud_when_pkg_dir_deleted_under_distinfo(deploy):
    # The exact incident: dist-info remains, the importable dir is gone.
    _mk_venv(deploy, editable=False, pkg_dir=False, distinfo=True)
    r = _run(deploy, "--check")
    assert r.returncode == 30, (r.stdout, r.stderr)
    assert r.stdout.startswith("editable")
    assert "missing" in r.stdout


def test_check_clean_noneditable_reports_normally_not_editable(deploy):
    # A clean non-editable install must NOT trip the editable gate — no marker
    # yet, so --check falls through to the ordinary drift decision.
    _mk_venv(deploy, editable=False, pkg_dir=True, distinfo=True)
    r = _run(deploy, "--check")
    assert r.returncode == 10, (r.stdout, r.stderr)
    assert r.stdout.startswith("drift")


def test_sync_and_restart_auto_repairs_editable_then_check_clean(deploy):
    # Editable + package dir deleted, but git sha is in-sync: the ONLY fault is
    # the editable contract violation — exactly the observed break.
    sp = _mk_venv(deploy, editable=True, pkg_dir=False, distinfo=True)
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")

    kicked = deploy["tmp"] / "kicked"
    # Stub a non-editable reinstall: drop the editable marker, restore the dir.
    repair = (
        f"rm -f {sp}/{EDITABLE_PTH} && "
        f"mkdir -p {sp}/google_workspace_mcp_kernel && "
        f"touch {sp}/google_workspace_mcp_kernel/__init__.py"
    )
    r = _run(
        deploy,
        "--sync-and-restart",
        extra_env={
            "GWMK_GUARD_REPAIR_CMD": repair,
            "GWMK_GUARD_KICKSTART_CMD": f"touch {kicked}",
        },
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "non-editable" in r.stderr.lower(), r.stderr
    assert kicked.exists(), "daemon restart must fire after an editable repair"

    # Venv now consistent with the non-editable contract (AC4).
    assert not (sp / EDITABLE_PTH).exists()
    assert (sp / "google_workspace_mcp_kernel").is_dir()

    # A subsequent --check no longer trips the editable gate.
    r2 = _run(deploy, "--check")
    assert r2.returncode != 30, (r2.stdout, r2.stderr)


def test_sync_repair_failure_aborts_loudly(deploy):
    _mk_venv(deploy, editable=True)
    r = _run(deploy, extra_env={"GWMK_GUARD_REPAIR_CMD": "false"})
    assert r.returncode == 1, "a failed non-editable repair must abort, not proceed"
    log = (deploy["tmp"] / "guard.log").read_text()
    assert "repair" in log.lower() and "ABORT" in log


def test_sync_repair_that_leaves_venv_editable_aborts(deploy):
    # A "repair" that exits 0 but leaves the editable marker in place must not be
    # mistaken for success — the guard re-checks and aborts.
    _mk_venv(deploy, editable=True)
    r = _run(deploy, extra_env={"GWMK_GUARD_REPAIR_CMD": "true"})
    assert r.returncode == 1, r.stderr
    log = (deploy["tmp"] / "guard.log").read_text()
    assert "still violates" in log.lower()


def test_sourced_start_path_repairs_editable_before_exec(deploy):
    # start-mcp.sh sources the guard (no args) -> _dg_sync runs. An editable venv
    # must be repaired at boot so the daemon never exec's against a broken venv.
    sp = _mk_venv(deploy, editable=True, pkg_dir=False, distinfo=True)
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")
    repair = (
        f"rm -f {sp}/{EDITABLE_PTH} && "
        f"mkdir -p {sp}/google_workspace_mcp_kernel"
    )
    r = _run(deploy, extra_env={"GWMK_GUARD_REPAIR_CMD": repair})
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert not (sp / EDITABLE_PTH).exists()


def test_editable_and_drift_together_repairs_then_ff_reinstalls_once(deploy):
    # Both faults at once: an editable venv AND origin has advanced. The guard
    # repairs the editable install, then still fast-forwards + reinstalls the
    # drift — and must restart exactly once (a single "changed").
    sp = _mk_venv(deploy, editable=True, pkg_dir=False, distinfo=True)
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")
    new_sha = _advance_origin(deploy)

    kicked = deploy["tmp"] / "kicked"
    install = deploy["tmp"] / "installed"
    repair = (
        f"rm -f {sp}/{EDITABLE_PTH} && "
        f"mkdir -p {sp}/google_workspace_mcp_kernel"
    )
    r = _run(
        deploy,
        "--sync-and-restart",
        extra_env={
            "GWMK_GUARD_REPAIR_CMD": repair,
            "GWMK_GUARD_INSTALL_CMD": f"touch {install}",
            "GWMK_GUARD_KICKSTART_CMD": f"echo x >> {kicked}",
        },
    )
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert not (sp / EDITABLE_PTH).exists(), "editable install repaired"
    assert install.exists(), "drift still fast-forwards + reinstalls"
    assert _git(deploy["deploy"], "rev-parse", "HEAD") == new_sha
    assert _marker(deploy) == new_sha
    assert kicked.read_text().count("x") == 1, "restart fires exactly once"


def test_clean_venv_never_triggers_repair(deploy):
    # A clean non-editable venv must not invoke the repair command at all.
    _mk_venv(deploy, editable=False, pkg_dir=True, distinfo=True)
    (deploy["deploy"] / ".venv" / ".deploy-sha").write_text(deploy["sha"] + "\n")
    tripwire = deploy["tmp"] / "repaired"
    r = _run(deploy, extra_env={"GWMK_GUARD_REPAIR_CMD": f"touch {tripwire}"})
    assert r.returncode == 0, r.stderr
    assert not tripwire.exists(), "clean non-editable venv must not be repaired"


def test_bad_flag_is_usage_error(deploy):
    r = _run(deploy, "--wat")
    assert r.returncode == 64
    assert "usage" in r.stderr.lower()


def test_start_mcp_sources_the_guard():
    body = (REPO_ROOT / "start-mcp.sh").read_text()
    assert 'source "${DIR}/deploy-guard.sh"' in body
    # An abort must refuse to start the daemon, not fall through to exec.
    assert "refusing to start daemon" in body


def test_periodic_installer_wires_sync_and_restart():
    body = (REPO_ROOT / "install-deploy-guard.sh").read_text()
    assert "--sync-and-restart" in body
    assert "com.google-workspace-mcp-deploy-guard" in body
    assert "StartInterval" in body
