"""Hermetic tests for calendar RSVP (#96): cmd_respond + calendar_respond_to_event."""

from __future__ import annotations

import argparse
import asyncio
import copy
import importlib.util
import json
import os

import pytest

from google_workspace_mcp_kernel import google_calendar_wrapper as cal

EVENT = {
    "id": "ev1",
    "summary": "Sync",
    "start": {"dateTime": "2026-12-05T10:00:00Z"},
    "end": {"dateTime": "2026-12-05T11:00:00Z"},
    "attendees": [
        {"email": "org@example.com", "organizer": True, "responseStatus": "accepted"},
        {"email": "me@example.com", "self": True, "responseStatus": "needsAction"},
        {"email": "bob@example.com", "responseStatus": "declined", "optional": True},
        {"email": "amy@example.com", "responseStatus": "tentative", "comment": "maybe"},
    ],
}


def _args(**kw):
    d = dict(calendar="primary", id="ev1", response="accepted", comment="", no_notify=False)
    d.update(kw)
    return argparse.Namespace(**d)


@pytest.fixture
def api(monkeypatch):
    calls = []

    def fake(method, path, params=None, payload=None):
        calls.append({"method": method, "path": path, "params": params, "payload": payload})
        return copy.deepcopy(EVENT)

    monkeypatch.setattr(cal, "api_request", fake)
    return calls


def _patches(calls):
    return [c for c in calls if c["method"] == "PATCH"]


def test_respond_patches_only_attendees_with_self_changed(api, capsys):
    assert cal.cmd_respond(_args(response="declined", comment="Out sick")) == 0
    assert [c["method"] for c in api] == ["GET", "PATCH"]
    patch = api[1]
    assert patch["path"] == "/calendars/primary/events/ev1"
    assert set(patch["payload"]) == {"attendees"}
    me = [a for a in patch["payload"]["attendees"] if a.get("self")][0]
    assert me["responseStatus"] == "declined"
    assert me["comment"] == "Out sick"
    assert json.loads(capsys.readouterr().out)


def test_other_attendees_unchanged_counter_example(api):
    cal.cmd_respond(_args(response="accepted"))
    out = api[1]["payload"]["attendees"]
    assert len(out) == len(EVENT["attendees"])
    for new, orig in zip(out, EVENT["attendees"]):
        if orig.get("self"):
            continue
        assert new == orig
        assert new["responseStatus"] == orig["responseStatus"]


def test_no_comment_leaves_comment_absent(api):
    cal.cmd_respond(_args(response="tentative"))
    me = [a for a in api[1]["payload"]["attendees"] if a.get("self")][0]
    assert "comment" not in me


@pytest.mark.parametrize("response", ["accepted", "declined", "tentative"])
def test_valid_responses(api, response):
    assert cal.cmd_respond(_args(response=response)) == 0
    me = [a for a in api[1]["payload"]["attendees"] if a.get("self")][0]
    assert me["responseStatus"] == response


@pytest.mark.parametrize("response", ["maybe", "needsAction", "", "ACCEPTED"])
def test_invalid_response_refused_before_any_api_call(api, capsys, response):
    assert cal.cmd_respond(_args(response=response)) != 0
    assert api == []
    assert "error" in json.loads(capsys.readouterr().out)


def test_not_an_attendee_errors_without_patch(monkeypatch, capsys):
    calls = []
    ev = copy.deepcopy(EVENT)
    ev["attendees"] = [a for a in ev["attendees"] if not a.get("self")]

    def fake(method, path, params=None, payload=None):
        calls.append(method)
        return ev

    monkeypatch.setattr(cal, "api_request", fake)
    assert cal.cmd_respond(_args()) != 0
    assert calls == ["GET"]
    out = json.loads(capsys.readouterr().out)
    assert "error" in out and "error_code" in out


def test_event_without_attendees_errors_without_patch(monkeypatch, capsys):
    calls = []

    def fake(method, path, params=None, payload=None):
        calls.append(method)
        return {"id": "ev1"}

    monkeypatch.setattr(cal, "api_request", fake)
    assert cal.cmd_respond(_args()) != 0
    assert calls == ["GET"]


def test_notify_true_sends_updates_all(api):
    cal.cmd_respond(_args(no_notify=False))
    assert api[1]["params"] == {"sendUpdates": "all"}


def test_notify_false_sends_updates_none(api):
    cal.cmd_respond(_args(no_notify=True))
    assert api[1]["params"] == {"sendUpdates": "none"}


def test_cli_parser_wires_respond():
    ns = cal.parser().parse_args(["respond", "--id", "e", "--response", "accepted", "--no-notify"])
    assert ns.command == "respond" and ns.no_notify and ns.calendar == "primary"


# --- MCP tool ---------------------------------------------------------------

pytest.importorskip("mcp")
import google_workspace_mcp_kernel  # noqa: E402

_SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)), "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_respond", _SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    calls = []

    async def fake(wrapper, args, account="1"):
        calls.append({"args": list(args), "account": account})
        return {}

    monkeypatch.setattr(mod, "_run_json", fake)
    mod._captured = calls
    return mod


def test_mcp_defaults(server):
    asyncio.run(server.calendar_respond_to_event("ev1", "accepted"))
    c = server._captured[0]
    assert c["args"] == ["respond", "--calendar=primary", "--id=ev1", "--response=accepted"]
    assert c["account"] == "1"


def test_mcp_comment_notify_account_calendar(server):
    asyncio.run(
        server.calendar_respond_to_event(
            "ev1", "declined", calendar_id="cal@x", comment="no", notify=False, account="2"
        )
    )
    c = server._captured[0]
    assert c["args"] == [
        "respond", "--calendar=cal@x", "--id=ev1", "--response=declined",
        "--comment=no", "--no-notify",
    ]
    assert c["account"] == "2"


def test_dash_prefixed_comment_survives_argparse():
    """A comment such as "-running-late" must reach the wrapper as a
    value, not be parsed as a flag (same Sentry finding as PRs #108/#109)."""
    ns = cal.parser().parse_args(["respond", "--id=e", "--response=accepted", "--comment=-running-late"])
    assert ns.comment == "-running-late"
