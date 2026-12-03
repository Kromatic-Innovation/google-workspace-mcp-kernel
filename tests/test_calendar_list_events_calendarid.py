#!/usr/bin/env python3
"""Hermetic tests for calendar tools honoring an explicit calendarId (#948).

Root cause covered: the MCP `calendar_list_events` tool (and its calendar
siblings) exposed the parameter as `calendar`, while every consumer — the
issue repro and `/good-morning`'s enrichment — passes `calendarId` (the
Google Calendar API's canonical field name). FastMCP/pydantic silently drops
the unknown `calendarId` field, so the parameter fell back to its default
`"primary"` and the tool returned the primary calendar regardless of the id
requested.

These tests assert that a provided `calendarId` reaches the underlying
Google Calendar wrapper invocation via `--calendar <id>` (NOT `primary`),
and that an absent `calendarId` defaults to `primary`.

No network, no `op`, no real credentials: the subprocess-shelling
`_run_json` helper is monkeypatched to capture the args the tool would pass.
The server module is loaded by file path via importlib because its directory
name is hyphenated (not an importable package).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os

import pytest

# server.py imports the optional `mcp` package (FastMCP). It is installed in the
# MCP runtime venv but not in the workspace `scripts` CI environment; skip there.
pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402  (import after importorskip guard)

SERVER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))
SERVER_PATH = os.path.join(SERVER_DIR, "mcp_server.py")


def _load_server():
    spec = importlib.util.spec_from_file_location("_gwmcp_server", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def server(monkeypatch):
    mod = _load_server()
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append({"wrapper": wrapper, "args": list(args), "account": account})
        return []

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured_calls = calls
    return mod


def _calendar_arg(args):
    """Return the value passed after the `--calendar` flag, or None."""
    if "--calendar" in args:
        return args[args.index("--calendar") + 1]
    return None


# ---------------------------------------------------------------------------
# calendar_list_events — the acceptance-criteria tool
# ---------------------------------------------------------------------------


def test_list_events_honors_provided_calendar_id(server):
    cal_id = "example-shared-calendar@group.calendar.google.com"
    asyncio.run(server.calendar_list_events(calendarId=cal_id, days=3))
    args = server._captured_calls[0]["args"]
    assert _calendar_arg(args) == cal_id
    assert _calendar_arg(args) != "primary"


def test_list_events_defaults_to_primary_when_absent(server):
    asyncio.run(server.calendar_list_events(days=3))
    args = server._captured_calls[0]["args"]
    assert _calendar_arg(args) == "primary"


def test_list_events_empty_calendar_id_defaults_to_primary(server):
    asyncio.run(server.calendar_list_events(calendarId="", days=3))
    args = server._captured_calls[0]["args"]
    assert _calendar_arg(args) == "primary"


# ---------------------------------------------------------------------------
# Sibling calendar tools share the exact same boundary — verify they too
# thread calendarId through to `--calendar`.
# ---------------------------------------------------------------------------


def test_search_events_honors_provided_calendar_id(server):
    cal_id = "us.holidays@group.v.calendar.google.com"
    asyncio.run(server.calendar_search_events(query="standup", calendarId=cal_id))
    args = server._captured_calls[0]["args"]
    assert _calendar_arg(args) == cal_id


def test_get_event_honors_provided_calendar_id(server):
    cal_id = "team@group.calendar.google.com"
    asyncio.run(server.calendar_get_event(event_id="evt123", calendarId=cal_id))
    args = server._captured_calls[0]["args"]
    assert _calendar_arg(args) == cal_id
