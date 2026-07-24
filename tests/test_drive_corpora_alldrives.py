#!/usr/bin/env python3
"""Hermetic tests for drive_list_files / drive_search_files corpora selection (#13).

Root cause covered (split out of cwc#1510): `cmd_list` / `cmd_search` only set
`corpora`/`driveId` when an explicit `drive_id` was supplied. A folder-only
listing (`folder_id` alone) therefore ran under the Drive API default
`corpora=user`, which does not reliably enumerate a "'<folder_id>' in parents"
query for items living on a shared drive the account reaches via *membership*
(as opposed to an individual share) — returning zero files.

These tests assert the `corpora` query parameter the wrapper sends to the Drive
API:
  - no `drive_id`  -> corpora=allDrives (spans My Drive + all shared drives)
  - explicit `drive_id` -> corpora=drive + driveId (unchanged, more efficient)

and that the MCP server's `query_info` diagnostic reports the same model.

No network, no `op`, no real credentials: `api_request` (wrapper) and
`_run_json` (server) are monkeypatched to capture the outgoing call.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os

import pytest

from google_workspace_mcp_kernel import google_drive_wrapper as drive

# ---------------------------------------------------------------------------
# Wrapper level: cmd_list / cmd_search build the Drive API params dict.
# ---------------------------------------------------------------------------


@pytest.fixture
def captured_params(monkeypatch):
    """Capture the params dict the wrapper would send to the Drive API."""
    holder: dict[str, dict] = {}

    def _fake_api_request(method, url, params=None, **kwargs):
        holder["method"] = method
        holder["url"] = url
        holder["params"] = params
        return {"files": []}

    monkeypatch.setattr(drive, "api_request", _fake_api_request)
    return holder


def _list_ns(*, drive_id=None, folder_id=None, query=None):
    return argparse.Namespace(
        max_results=10,
        folder_id=folder_id,
        query=query,
        drive_id=drive_id,
        page_token=None,
    )


def _search_ns(*, drive_id=None, query="budget", raw_query=False):
    return argparse.Namespace(
        max_results=10,
        query=query,
        raw_query=raw_query,
        drive_id=drive_id,
    )


def test_list_folder_only_uses_alldrives(captured_params):
    drive.cmd_list(_list_ns(folder_id="FOLDER123"))
    params = captured_params["params"]
    assert params["corpora"] == "allDrives"
    assert "driveId" not in params


def test_list_explicit_drive_id_uses_drive(captured_params):
    drive.cmd_list(_list_ns(folder_id="FOLDER123", drive_id="DRIVE456"))
    params = captured_params["params"]
    assert params["corpora"] == "drive"
    assert params["driveId"] == "DRIVE456"


def test_search_no_drive_id_uses_alldrives(captured_params):
    drive.cmd_search(_search_ns(query="report"))
    params = captured_params["params"]
    assert params["corpora"] == "allDrives"
    assert "driveId" not in params


def test_search_explicit_drive_id_uses_drive(captured_params):
    drive.cmd_search(_search_ns(query="report", drive_id="DRIVE456"))
    params = captured_params["params"]
    assert params["corpora"] == "drive"
    assert params["driveId"] == "DRIVE456"


# ---------------------------------------------------------------------------
# MCP server level: query_info.corpora reflects the same model on empty results.
# server.py imports the optional `mcp` package; skip where it is not installed.
# ---------------------------------------------------------------------------

pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402  (import after importorskip guard)

SERVER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))
SERVER_PATH = os.path.join(SERVER_DIR, "mcp_server.py")


def _load_server():
    spec = importlib.util.spec_from_file_location("_gwmcp_server_corpora", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def server(monkeypatch):
    mod = _load_server()

    async def _fake_run_json(wrapper, args, account="1"):
        # Emulate a zero-results response so query_info enrichment fires.
        return {"files": []}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    return mod


def test_query_info_list_no_drive_id_reports_alldrives(server):
    result = asyncio.run(server.drive_list_files(folder_id="FOLDER123"))
    assert result["query_info"]["corpora"] == "allDrives"


def test_query_info_list_explicit_drive_id_reports_drive(server):
    result = asyncio.run(server.drive_list_files(folder_id="FOLDER123", drive_id="DRIVE456"))
    assert result["query_info"]["corpora"] == "drive"


def test_query_info_search_no_drive_id_reports_alldrives(server):
    result = asyncio.run(server.drive_search_files(query="report"))
    assert result["query_info"]["corpora"] == "allDrives"


def test_query_info_search_explicit_drive_id_reports_drive(server):
    result = asyncio.run(server.drive_search_files(query="report", drive_id="DRIVE456"))
    assert result["query_info"]["corpora"] == "drive"
