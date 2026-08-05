"""Startup health assertion for the MCP daemon (#18).

A live daemon whose installed package dir is deleted out from under it (a stray
`pip install -e .` that removes site-packages/google_workspace_mcp_kernel/) keeps
its port bound and reports healthy to launchctl while EVERY tool call ENOENTs on
the vanished wrapper. The server now asserts its wrapper modules resolve on disk
BEFORE serving, turning that silent runtime failure into a loud refuse-to-start.

Requires the `mcp` extra (the server module imports MCPServer at load); skipped
where it isn't installed, run in CI where `.[dev]` provides it.
"""

import pytest

pytest.importorskip("mcp")

from google_workspace_mcp_kernel import mcp_server  # noqa: E402


def test_all_wrappers_resolvable_in_source_tree():
    # In a normal source / non-editable install every wrapper file exists next to
    # mcp_server.py, so the assertion is a no-op.
    mcp_server._assert_wrappers_resolvable()


def test_refuses_to_start_when_wrappers_missing(tmp_path, monkeypatch):
    missing = tuple(tmp_path / f"gone_{i}.py" for i in range(3))
    monkeypatch.setattr(mcp_server, "_ALL_WRAPPERS", missing)

    with pytest.raises(RuntimeError) as excinfo:
        mcp_server._assert_wrappers_resolvable()

    msg = str(excinfo.value)
    assert "refusing to start" in msg.lower()
    # The message names the unresolvable files so a human can see what's wrong.
    assert "gone_0.py" in msg
