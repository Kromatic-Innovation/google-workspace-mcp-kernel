#!/usr/bin/env python3
"""Hermetic tests for drive_list_permissions / drive_share_file (#94)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os

import pytest

from google_workspace_mcp_kernel import google_drive_wrapper as drive


@pytest.fixture
def calls(monkeypatch):
    seen: list[dict] = []

    def _fake(method, url, params=None, payload=None, **kwargs):
        seen.append({"method": method, "url": url, "params": params, "payload": payload})
        if method == "POST":
            return {"id": f"P{len(seen)}", "type": "user", "role": payload["role"],
                    "emailAddress": payload["emailAddress"]}
        return {}

    monkeypatch.setattr(drive, "api_request", _fake)
    return seen


def _share(emails, role="reader", notify=False, message=""):
    return argparse.Namespace(id="FILE", email=emails, role=role, notify=notify, message=message)


# --- permissions list -------------------------------------------------------


def test_permissions_list_projects_five_fields(monkeypatch, capsys):
    seen = []

    def _fake(method, url, params=None, **kw):
        seen.append((method, url, params))
        return {"permissions": [
            {"id": "1", "type": "user", "role": "writer", "emailAddress": "a@x.com", "kind": "drive#permission"},
            {"id": "2", "type": "domain", "role": "reader", "domain": "x.com"},
            {"id": "3", "type": "anyone", "role": "reader"},
        ]}

    monkeypatch.setattr(drive, "api_request", _fake)
    assert drive.cmd_permissions_list(argparse.Namespace(id="FILE")) == 0
    method, url, params = seen[0]
    assert (method, url) == ("GET", f"{drive.DRIVE_API}/files/FILE/permissions")
    assert params["supportsAllDrives"] == "true"
    out = json.loads(capsys.readouterr().out)["permissions"]
    assert out[0] == {"id": "1", "type": "user", "role": "writer", "emailAddress": "a@x.com", "domain": None}
    assert out[1]["domain"] == "x.com" and out[1]["emailAddress"] is None
    assert all(set(p) == {"id", "type", "role", "emailAddress", "domain"} for p in out)


def test_permissions_list_follows_pagination(monkeypatch, capsys):
    pages = [
        {"permissions": [{"id": "1", "type": "user", "role": "reader"}], "nextPageToken": "T2"},
        {"permissions": [{"id": "2", "type": "user", "role": "reader"}]},
    ]
    tokens = []

    def _fake(method, url, params=None, **kw):
        tokens.append(params.get("pageToken"))
        return pages.pop(0)

    monkeypatch.setattr(drive, "api_request", _fake)
    drive.cmd_permissions_list(argparse.Namespace(id="F"))
    assert tokens == [None, "T2"]
    assert [p["id"] for p in json.loads(capsys.readouterr().out)["permissions"]] == ["1", "2"]


# --- share: happy path ------------------------------------------------------


def test_share_creates_one_user_permission_per_email(calls, capsys):
    assert drive.cmd_share(_share(["a@x.com", "b@y.org"], role="writer")) == 0
    assert len(calls) == 2
    for c, email in zip(calls, ["a@x.com", "b@y.org"]):
        assert c["method"] == "POST"
        assert c["url"] == f"{drive.DRIVE_API}/files/FILE/permissions"
        assert c["payload"] == {"type": "user", "role": "writer", "emailAddress": email}
        assert c["params"]["supportsAllDrives"] == "true"
    out = json.loads(capsys.readouterr().out)
    assert [s["emailAddress"] for s in out["shared"]] == ["a@x.com", "b@y.org"]


@pytest.mark.parametrize("role", ["reader", "commenter", "writer"])
def test_share_allowed_roles(calls, role):
    assert drive.cmd_share(_share(["a@x.com"], role=role)) == 0
    assert calls[0]["payload"]["role"] == role


def test_notify_defaults_false_and_message_omitted(calls):
    drive.cmd_share(_share(["a@x.com"], message="hello"))
    assert calls[0]["params"]["sendNotificationEmail"] == "false"
    assert "emailMessage" not in calls[0]["params"]


def test_notify_true_without_message_has_no_email_message(calls):
    drive.cmd_share(_share(["a@x.com"], notify=True))
    assert calls[0]["params"]["sendNotificationEmail"] == "true"
    assert "emailMessage" not in calls[0]["params"]


def test_notify_true_with_message_sends_it(calls):
    drive.cmd_share(_share(["a@x.com"], notify=True, message="Here you go"))
    assert calls[0]["params"]["sendNotificationEmail"] == "true"
    assert calls[0]["params"]["emailMessage"] == "Here you go"


def test_duplicate_emails_shared_once(calls):
    drive.cmd_share(_share(["a@x.com", "A@X.com"]))
    assert len(calls) == 1


# --- share: refusals happen before ANY api call ----------------------------


@pytest.mark.parametrize("role", ["owner", "Owner", "organizer", "fileOrganizer", "anyone", "", "admin"])
def test_bad_role_refused_before_api_call(calls, role, capsys):
    assert drive.cmd_share(_share(["a@x.com"], role=role)) != 0
    assert calls == []
    out = json.loads(capsys.readouterr().out)
    assert "error" in out and "error_code" in out


@pytest.mark.parametrize("grantee", ["anyone", "Anyone", "anyoneWithLink", "domain", "group", "owner"])
def test_anyone_domain_grantee_refused_before_api_call(calls, grantee, capsys):
    assert drive.cmd_share(_share(["a@x.com", grantee])) != 0
    assert calls == []  # not even the valid first email is shared
    assert "Refused" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "plain", "a@b", "@x.com", "a@", "a b@x.com", "a@x.com,b@y.com", "Name <a@x.com>",
     "a@@x.com", "mailto:a@x.com", "a@x.com;b@y.com", "domain:x.com", "type=anyone"],
)
def test_malformed_email_refused_before_api_call(calls, bad, capsys):
    assert drive.cmd_share(_share(["ok@x.com", bad])) != 0
    assert calls == []
    assert "error_code" in json.loads(capsys.readouterr().out)


def test_empty_email_list_refused(calls):
    assert drive.cmd_share(_share([])) != 0
    assert calls == []


def test_cli_has_no_type_flag():
    p = drive.parser()
    with pytest.raises(SystemExit):
        p.parse_args(["share", "--id", "F", "--email", "a@x.com", "--type", "anyone"])
    ns = p.parse_args(["share", "--id", "F", "--email", "a@x.com", "--email", "b@x.com"])
    assert ns.email == ["a@x.com", "b@x.com"] and ns.role == "reader" and ns.notify is False


def test_never_creates_non_user_type(calls):
    drive.cmd_share(_share(["a@x.com", "b@x.com"], role="commenter", notify=True, message="m"))
    assert {c["payload"]["type"] for c in calls} == {"user"}


def test_partial_failure_reports_what_was_shared(monkeypatch, capsys):
    n = {"i": 0}

    def _fake(method, url, params=None, payload=None, **kw):
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("Drive API error 403: forbidden")
        return {"id": "P1", "emailAddress": payload["emailAddress"]}

    monkeypatch.setattr(drive, "api_request", _fake)
    assert drive.cmd_share(_share(["a@x.com", "b@x.com"])) == 1
    out = json.loads(capsys.readouterr().out)
    assert "b@x.com" in out["error"] and [s["emailAddress"] for s in out["shared"]] == ["a@x.com"]



@pytest.mark.parametrize("exc", [TimeoutError("timed out"), ConnectionResetError("reset")])
def test_partial_failure_on_network_error_still_reports_what_was_shared(monkeypatch, capsys, exc):
    """Sentry review on #113: a timeout or reset mid-share is not a RuntimeError,
    and must still report which recipients already have access."""
    n = {"i": 0}

    def _fake(method, url, params=None, payload=None, **kw):
        n["i"] += 1
        if n["i"] == 2:
            raise exc
        return {"id": "P1", "emailAddress": payload["emailAddress"]}

    monkeypatch.setattr(drive, "api_request", _fake)
    assert drive.cmd_share(_share(["a@x.com", "b@x.com"])) == 1
    out = json.loads(capsys.readouterr().out)
    assert [s["emailAddress"] for s in out["shared"]] == ["a@x.com"]


@pytest.mark.parametrize("email,ok", [
    ("o'brien@example.com", True),   # apostrophes are valid in a local part
    ("a@sub.example.co.uk", True),
    ("a@x..com", False),             # empty domain label
    ("a@.com", False),
    ("a@x.com.", False),
])
def test_email_validation_edges(email, ok):
    """Sentry review on #113."""
    _emails, problem = drive.validate_share_request("reader", [email])
    assert (problem is None) is ok


# --- MCP server level -------------------------------------------------------

pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)), "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_94", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list[list[str]] = []

    async def _fake_run_json(wrapper, args, account="1"):
        seen.append(args)
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod.seen = seen
    return mod


def test_tool_list_permissions_args(server):
    asyncio.run(server.drive_list_permissions("F"))
    assert server.seen[-1] == ["permissions-list", "--id=F"]


def test_tool_share_defaults(server):
    asyncio.run(server.drive_share_file("F", ["a@x.com", "b@x.com"]))
    assert server.seen[-1] == ["share", "--id=F", "--role=reader", "--email=a@x.com", "--email=b@x.com"]


def test_tool_share_notify_and_message(server):
    asyncio.run(server.drive_share_file("F", ["a@x.com"], role="writer", notify=True, message="hi"))
    assert server.seen[-1] == ["share", "--id=F", "--role=writer", "--email=a@x.com",
                               "--notify", "--message=hi"]


def test_tool_message_without_notify_not_passed(server):
    asyncio.run(server.drive_share_file("F", ["a@x.com"], message="hi"))
    assert not any(a.startswith("--message") for a in server.seen[-1]) and "--notify" not in server.seen[-1]


def test_tool_signature_has_no_type_parameter(server):
    import inspect

    params = inspect.signature(server.drive_share_file).parameters
    assert list(params) == ["file_id", "emails", "role", "notify", "message", "account"]


def test_tool_docstring_warns_about_visibility(server):
    doc = server.drive_share_file.__doc__.lower()
    assert "visible to the recipient" in doc and "confirm" in doc and "user" in doc


def test_tools_gated_by_tool_enabled():
    src = open(SERVER_PATH).read()
    for name in ("drive_list_permissions", "drive_share_file"):
        assert f'if _tool_enabled("{name}"):' in src


def test_dash_prefixed_message_survives_argparse():
    """A notification note such as "-- see attached" must reach the wrapper as a
    value, not be parsed as a flag (the Sentry finding on PRs #108/#109)."""
    ns = drive.parser().parse_args(["share", "--id=F", "--email=a@x.com", "--notify", "--message=-see attached"])
    assert ns.message == "-see attached"
