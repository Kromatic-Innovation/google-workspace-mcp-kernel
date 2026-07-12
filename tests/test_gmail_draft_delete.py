#!/usr/bin/env python3
"""Hermetic tests for the gmail_wrapper `draft-delete` subcommand.

No network, no `op`, no real credentials. `api_request` is monkeypatched so we
assert only the HTTP method/path contract and the CLI dispatch wiring.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys

import google_workspace_mcp_kernel

WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))


def _load_wrapper():
    path = os.path.join(WRAPPER_DIR, "gmail_wrapper.py")
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location("_gwtest_gmail_draft_delete", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_draft_delete_calls_delete_endpoint(monkeypatch):
    mod = _load_wrapper()
    calls = []

    def _fake_api_request(method, path, params=None, payload=None):
        calls.append((method, path))
        # Gmail users.drafts.delete returns an empty 200 body -> {} here.
        return {}

    monkeypatch.setattr(mod, "api_request", _fake_api_request)
    result = mod.draft_delete("r123")
    assert calls == [("DELETE", "/drafts/r123")]
    assert result == {"id": "r123", "deleted": True}


def test_cmd_draft_delete_dispatch(monkeypatch, capsys):
    mod = _load_wrapper()
    monkeypatch.setattr(mod, "api_request", lambda *a, **k: {})
    rc = mod.cmd_draft_delete(argparse.Namespace(id="r-99"))
    assert rc == 0
    out = capsys.readouterr().out
    assert '"id": "r-99"' in out
    assert '"deleted": true' in out


def test_draft_delete_subparser_registered():
    mod = _load_wrapper()
    args = mod.parser().parse_args(["draft-delete", "--id", "r-7"])
    assert args.command == "draft-delete"
    assert args.id == "r-7"
