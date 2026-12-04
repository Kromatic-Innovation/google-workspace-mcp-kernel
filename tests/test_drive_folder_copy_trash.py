#!/usr/bin/env python3
"""Hermetic tests for drive_create_folder / drive_copy_file / drive_trash_file (#92).

No network, no `op`: `api_request` (wrapper) and `_run_json` (server) are
monkeypatched; the 403 test drives the real `api_request` error path with a
patched `urlopen`.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import io
import json
import os
import urllib.error

import pytest

from google_workspace_mcp_kernel import google_drive_wrapper as drive


@pytest.fixture
def calls(monkeypatch):
    seen: list[dict] = []

    def _fake(method, url, params=None, payload=None, **kwargs):
        seen.append({"method": method, "url": url, "params": params, "payload": payload})
        return {"id": "NEW", "name": "n", "webViewLink": "https://x"}

    monkeypatch.setattr(drive, "api_request", _fake)
    return seen


def test_create_folder_requests_return_fields_and_parent(calls, capsys):
    ns = argparse.Namespace(name="Sub", parent_id="PARENT")
    assert drive.cmd_create_folder(ns) == 0
    c = calls[0]
    assert c["method"] == "POST" and c["url"].endswith("/files")
    assert c["payload"] == {
        "name": "Sub",
        "mimeType": "application/vnd.google-apps.folder",
        "parents": ["PARENT"],
    }
    assert {"id", "name", "webViewLink"} <= set(c["params"]["fields"].split(","))
    assert json.loads(capsys.readouterr().out)["id"] == "NEW"


def test_copy_uses_files_copy_with_all_drives(calls, capsys):
    ns = argparse.Namespace(id="SRC", name="Copy name", parent_id="FOLDER")
    assert drive.cmd_copy(ns) == 0
    c = calls[0]
    assert c["method"] == "POST"
    assert c["url"] == f"{drive.DRIVE_API}/files/SRC/copy"
    assert c["params"]["supportsAllDrives"] == "true"
    assert c["params"]["fields"] == "id,name,webViewLink"
    assert c["payload"] == {"name": "Copy name", "parents": ["FOLDER"]}
    assert json.loads(capsys.readouterr().out) == {"id": "NEW", "name": "n", "webViewLink": "https://x"}


def test_copy_without_name_or_parent_sends_empty_body(calls):
    drive.cmd_copy(argparse.Namespace(id="SRC", name=None, parent_id=None))
    assert calls[0]["payload"] == {}


def test_trash_sets_trashed_true_via_files_update(calls):
    assert drive.cmd_trash(argparse.Namespace(id="F1")) == 0
    c = calls[0]
    assert c["method"] == "PATCH"
    assert c["url"] == f"{drive.DRIVE_API}/files/F1"
    assert c["payload"] == {"trashed": True}
    assert c["params"]["supportsAllDrives"] == "true"


def test_trash_never_issues_delete(monkeypatch):
    """No DELETE reaches the transport, even through the real api_request."""
    methods: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"id": "F1", "trashed": true}'

    def _urlopen(req, timeout=None):
        methods.append(req.get_method())
        return _Resp()

    monkeypatch.setattr(drive, "get_access_token", lambda: "tok")
    monkeypatch.setattr(drive.urllib.request, "urlopen", _urlopen)
    assert drive.cmd_trash(argparse.Namespace(id="F1")) == 0
    assert methods == ["PATCH"]
    assert "DELETE" not in methods
    # And the wrapper CLI exposes no delete subcommand at all.
    sub = drive.parser()._subparsers._group_actions[0].choices
    assert "delete" not in sub and "trash" in sub


def test_api_request_still_refuses_delete(monkeypatch):
    monkeypatch.setattr(drive, "get_access_token", lambda: "tok")
    with pytest.raises(RuntimeError, match="DELETE"):
        drive.api_request("DELETE", f"{drive.DRIVE_API}/files/F1")


def test_trash_403_returns_structured_permission_error(monkeypatch, capsys):
    body = json.dumps(
        {"error": {"code": 403, "errors": [{"reason": "insufficientFilePermissions"}]}}
    ).encode()

    def _urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(body))

    monkeypatch.setattr(drive, "get_access_token", lambda: "tok")
    monkeypatch.setattr(drive.urllib.request, "urlopen", _urlopen)
    rc = drive.cmd_trash(argparse.Namespace(id="RO1"))
    assert rc != 0
    out = json.loads(capsys.readouterr().out)
    assert out["error_code"] == "permission_denied"
    assert "RO1" in out["error"] and "cannot trash" in out["error"]
    assert "scope" not in out["suggested_action"].lower()


def test_trash_non_permission_error_propagates(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("Drive API error 404: not found")

    monkeypatch.setattr(drive, "api_request", _boom)
    with pytest.raises(RuntimeError, match="404"):
        drive.cmd_trash(argparse.Namespace(id="X"))


def test_trash_403_via_main_prints_one_json_object(monkeypatch, capsys):
    def _forbidden(*a, **k):
        raise RuntimeError("Drive API error 403: insufficientFilePermissions")

    monkeypatch.setattr(drive, "api_request", _forbidden)
    monkeypatch.setattr("sys.argv", ["drive", "trash", "--id", "RO1"])
    assert drive.main() == 1
    out = capsys.readouterr().out.strip()
    assert json.loads(out)["error_code"] == "permission_denied"


# ---------------------------------------------------------------------------
# MCP server level
# ---------------------------------------------------------------------------

pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)), "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_92", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list[tuple] = []

    async def _fake_run_json(wrapper, args, account="1"):
        seen.append((wrapper, args, account))
        return {"ok": True}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod.seen = seen
    return mod


def test_tool_create_folder_args(server):
    asyncio.run(server.drive_create_folder("Sub", parent_id="P", account="2"))
    assert server.seen[-1] == (server.DRIVE_WRAPPER, ["create-folder", "--name=Sub", "--parent-id=P"], "2")
    asyncio.run(server.drive_create_folder("Sub"))
    assert server.seen[-1][1] == ["create-folder", "--name=Sub"]


def test_tool_copy_args(server):
    asyncio.run(server.drive_copy_file("F", name="N", parent_id="P"))
    assert server.seen[-1][1] == ["copy", "--id=F", "--name=N", "--parent-id=P"]
    asyncio.run(server.drive_copy_file("F"))
    assert server.seen[-1][1] == ["copy", "--id=F"]


def test_tool_trash_args(server):
    asyncio.run(server.drive_trash_file("F"))
    assert server.seen[-1] == (server.DRIVE_WRAPPER, ["trash", "--id=F"], "1")


def test_tools_gated_by_tool_enabled():
    src = open(SERVER_PATH).read()
    for name in ("drive_create_folder", "drive_copy_file", "drive_trash_file"):
        assert f'if _tool_enabled("{name}"):' in src


@pytest.mark.parametrize("reason", ["userRateLimitExceeded", "rateLimitExceeded", "insufficientPermissions"])
def test_trash_other_403_reasons_are_not_permission_denied(monkeypatch, reason):
    """Sentry review on #108: a rate-limit or missing-scope 403 must not be
    reported as "this account cannot edit the file"."""
    def boom(*a, **k):
        raise RuntimeError('Drive API error 403: {"error": {"errors": [{"reason": "%s"}]}}' % reason)

    monkeypatch.setattr(drive, "api_request", boom)
    with pytest.raises(RuntimeError, match=reason):
        drive.cmd_trash(argparse.Namespace(id="F"))


def test_tool_dash_prefixed_name_survives_argparse():
    """Sentry review on #108: a value such as "-Archive" must reach the wrapper
    as a value, not be read as a flag."""
    ns = drive.parser().parse_args(["create-folder", "--name=-Archive"])
    assert ns.name == "-Archive"
