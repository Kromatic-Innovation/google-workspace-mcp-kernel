"""Hermetic tests for install-daemon.sh (issue #69).

Only the render-only `--print` mode runs here: it must print the daemon's
launchd plist and touch neither launchd nor ~/Library. HOME is pointed at a
temp dir so even a regression that wrote a file could not reach the real one.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "install-daemon.sh"


def _render(tmp_path: Path, local_deploys: str | None) -> tuple[dict, Path]:
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if local_deploys is not None:
        env["LOCAL_DEPLOYS_DIR"] = local_deploys
    result = subprocess.run(
        ["bash", str(SCRIPT), "--print"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    rendered = tmp_path / "com.google-workspace-mcp.plist"
    rendered.write_text(result.stdout)
    with rendered.open("rb") as fh:
        plist = plistlib.load(fh)
    # Render-only: nothing written under the (fake) HOME.
    assert not (home / "Library").exists()
    return plist, home


def test_print_renders_the_live_daemon_plist(tmp_path):
    deploys = str(tmp_path / "deploys")
    plist, home = _render(tmp_path, deploys)
    deploy_dir = f"{deploys}/google-workspace-mcp-kernel"

    assert plist["Label"] == "com.google-workspace-mcp"
    assert plist["ProgramArguments"] == ["/bin/bash", f"{deploy_dir}/start-mcp.sh"]
    assert plist["EnvironmentVariables"] == {
        "HOME": str(home),
        "LOCAL_DEPLOYS_DIR": deploys,
        "PATH": f"/usr/local/bin:/usr/bin:/bin:{home}/.local/bin",
    }
    assert plist["KeepAlive"] is True
    assert plist["RunAtLoad"] is True
    assert plist["WorkingDirectory"] == deploy_dir
    assert plist["StandardOutPath"] == f"{deploy_dir}/.server.log"
    assert plist["StandardErrorPath"] == f"{deploy_dir}/.server.error.log"


def test_local_deploys_dir_defaults_under_home(tmp_path):
    plist, home = _render(tmp_path, None)
    assert plist["EnvironmentVariables"]["LOCAL_DEPLOYS_DIR"] == f"{home}/local-deploys"
    assert plist["WorkingDirectory"] == f"{home}/local-deploys/google-workspace-mcp-kernel"


def _walk(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)
    else:
        yield node


@pytest.mark.parametrize("forbidden", ["TOKEN", "SECRET", "OP://"])
def test_plist_carries_no_secrets(tmp_path_factory, forbidden):
    # Not `tmp_path`: its directory name embeds the param id ("SECRET"), which
    # would then appear in every rendered path.
    base = tmp_path_factory.mktemp("render")
    plist, _ = _render(base, str(base / "deploys"))
    for item in _walk(plist):
        assert forbidden not in str(item).upper(), f"{forbidden!r} found in {item!r}"


def test_install_writes_the_plist_mode_0644_and_loads_it(tmp_path):
    # Hermetic install: fake HOME, a deploy clone holding start-mcp.sh, and a
    # stub `launchctl` first on PATH that only records its arguments.
    home = tmp_path / "home"
    home.mkdir()
    deploys = tmp_path / "deploys"
    (deploys / "google-workspace-mcp-kernel").mkdir(parents=True)
    (deploys / "google-workspace-mcp-kernel" / "start-mcp.sh").write_text("#!/bin/bash\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "launchctl.calls"
    stub = bindir / "launchctl"
    stub.write_text(f'#!/bin/bash\necho "$*" >> "{calls}"\n')
    stub.chmod(0o755)

    env = {
        "HOME": str(home),
        "LOCAL_DEPLOYS_DIR": str(deploys),
        "PATH": f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
    }
    subprocess.run(["bash", str(SCRIPT)], env=env, check=True, capture_output=True, timeout=30)

    plist_path = home / "Library" / "LaunchAgents" / "com.google-workspace-mcp.plist"
    assert plist_path.stat().st_mode & 0o777 == 0o644
    with plist_path.open("rb") as fh:
        assert plistlib.load(fh)["Label"] == "com.google-workspace-mcp"
    assert calls.read_text().splitlines()[-1] == f"load {plist_path}"


def test_install_refuses_without_the_deploy_clone(tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "HOME": str(tmp_path),
            "LOCAL_DEPLOYS_DIR": str(tmp_path / "nowhere"),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "start-mcp.sh not found" in result.stderr
    assert not (tmp_path / "Library").exists()


def test_unknown_argument_is_refused(tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT), "--bogus"],
        env={"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "Usage" in result.stderr
