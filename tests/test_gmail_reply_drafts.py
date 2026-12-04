#!/usr/bin/env python3
"""Hermetic tests for reply drafts (issue #85).

Covers the wrapper's draft-reply / draft-reply-all POST payloads (threadId,
In-Reply-To, References chain, subject, HTML alternative) and the two MCP
tools that expose them.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from gmail_fakes import (  # noqa: E402
    FakeApi,
    gmail_message,
    load_server,
    load_server_with_disabled,
    load_wrapper,
    parse_raw,
)  # noqa: E402

PARENT_HEADERS = {
    "From": "Alice <alice@example.com>",
    "To": "me@example.com, bob@example.com",
    "Cc": "carol@example.com",
    "Subject": "Quarterly plan",
    "Message-ID": "<parent@x>",
    "References": "<a@x>",
}


def _api(parent_headers=None):
    parent = gmail_message("m-1", "t-42", parent_headers or PARENT_HEADERS)
    return FakeApi({
        ("GET", "/messages/m-1"): parent,
        ("POST", "/drafts"): {"id": "r-1", "message": {"id": "dm-1", "threadId": "t-42"}},
    })


def _draft_post(api):
    posts = api.calls_to("POST", "/drafts")
    assert len(posts) == 1
    return posts[0]["payload"]["message"]


def test_draft_reply_payload_threads_into_parent(monkeypatch):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    result = mod.draft_reply("m-1", "Thanks, sounds good.")

    message = _draft_post(api)
    assert message["threadId"] == "t-42"
    mime = parse_raw(message["raw"])
    assert mime["In-Reply-To"] == "<parent@x>"
    # Counter-example from the issue: the parent's chain is kept, not replaced.
    assert mime["References"] == "<a@x> <parent@x>"
    assert mime["References"] != "<parent@x>"
    assert mime["Subject"] == "Re: Quarterly plan"
    assert mime["To"] == "Alice <alice@example.com>"
    assert result["message"]["threadId"] == "t-42"


def test_references_without_parent_chain_is_just_the_parent():
    mod = load_wrapper()
    from email.message import EmailMessage

    msg = EmailMessage()
    mod.set_reply_threading_headers(msg, {"message-id": "<p@x>"})
    assert msg["In-Reply-To"] == "<p@x>"
    assert msg["References"] == "<p@x>"


def test_references_falls_back_to_parent_in_reply_to():
    mod = load_wrapper()
    from email.message import EmailMessage

    msg = EmailMessage()
    mod.set_reply_threading_headers(msg, {"message-id": "<p@x>", "in-reply-to": "<g@x>"})
    assert msg["References"] == "<g@x> <p@x>"


def test_references_does_not_duplicate_parent_id():
    mod = load_wrapper()
    from email.message import EmailMessage

    msg = EmailMessage()
    mod.set_reply_threading_headers(msg, {"message-id": "<p@x>", "references": "<a@x> <p@x>"})
    assert msg["References"] == "<a@x> <p@x>"


def test_no_message_id_sets_no_threading_headers():
    mod = load_wrapper()
    from email.message import EmailMessage

    msg = EmailMessage()
    mod.set_reply_threading_headers(msg, {"references": "<a@x>"})
    assert msg["In-Reply-To"] is None
    assert msg["References"] is None


def test_draft_reply_keeps_existing_re_subject(monkeypatch):
    mod = load_wrapper()
    api = _api({**PARENT_HEADERS, "Subject": "RE: Quarterly plan"})
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_reply("m-1", "ok")
    assert parse_raw(_draft_post(api)["raw"])["Subject"] == "RE: Quarterly plan"


def test_draft_reply_html_alternative(monkeypatch):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_reply("m-1", "plain text", body_html="<p>html <a href='https://x.test'>x</a></p>")
    mime = parse_raw(_draft_post(api)["raw"])
    assert mime.get_content_type() == "multipart/alternative"
    assert mime.get_body(("plain",)).get_content().strip() == "plain text"
    assert "https://x.test" in mime.get_body(("html",)).get_content()


def test_draft_reply_all_payload(monkeypatch):
    mod = load_wrapper()
    monkeypatch.setattr(mod, "SELF_EMAILS", {"me@example.com"})
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_reply_all("m-1", "reply all", cc="dave@example.com", bcc="eve@example.com")

    message = _draft_post(api)
    assert message["threadId"] == "t-42"
    mime = parse_raw(message["raw"])
    assert mime["In-Reply-To"] == "<parent@x>"
    assert mime["References"] == "<a@x> <parent@x>"
    assert mime["Subject"] == "Re: Quarterly plan"
    assert "alice@example.com" in mime["To"]
    cc = mime["Cc"]
    assert "bob@example.com" in cc and "carol@example.com" in cc and "dave@example.com" in cc
    assert "me@example.com" not in cc
    assert mime["Bcc"] == "eve@example.com"


def test_draft_reply_cli_accepts_body_html(monkeypatch, capsys):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    args = mod.parser().parse_args(["draft-reply", "--id", "m-1", "--body", "b", "--body-html", "<b>h</b>"])
    assert args.body_html == "<b>h</b>"
    assert mod.cmd_draft_reply(args) == 0
    assert parse_raw(_draft_post(api)["raw"]).get_body(("html",)) is not None


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_reply")
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append({"wrapper": wrapper, "args": list(args), "account": account})
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured = calls
    return mod


def test_mcp_draft_reply_args(server):
    asyncio.run(server.gmail_draft_reply(message_id="m-1", body="hi", account="2"))
    call = server._captured[0]
    assert call["wrapper"] == server.GMAIL_WRAPPER
    assert call["args"] == ["draft-reply", "--id", "m-1", "--body", "hi"]
    assert call["account"] == "2"


def test_mcp_draft_reply_passes_body_html(server):
    asyncio.run(server.gmail_draft_reply(message_id="m-1", body="hi", body_html="<p>hi</p>"))
    assert server._captured[0]["args"][-2:] == ["--body-html", "<p>hi</p>"]


def test_mcp_draft_reply_all_passes_cc_bcc_allow_self(server):
    asyncio.run(server.gmail_draft_reply_all(
        message_id="m-1", body="hi", cc="c@x.test", bcc="b@x.test", allow_self=True,
    ))
    args = server._captured[0]["args"]
    assert args[:5] == ["draft-reply-all", "--id", "m-1", "--body", "hi"]
    assert args[args.index("--cc") + 1] == "c@x.test"
    assert args[args.index("--bcc") + 1] == "b@x.test"
    assert "--allow-self" in args


def test_mcp_draft_reply_all_omits_unset_flags(server):
    asyncio.run(server.gmail_draft_reply_all(message_id="m-1", body="hi"))
    assert server._captured[0]["args"] == ["draft-reply-all", "--id", "m-1", "--body", "hi"]


@pytest.mark.parametrize("tool", ["gmail_draft_reply", "gmail_draft_reply_all"])
def test_reply_tools_say_draft_only(server, tool):
    doc = getattr(server, tool).__doc__
    assert "never sends" in doc


@pytest.mark.parametrize("tool", ["gmail_draft_reply", "gmail_draft_reply_all"])
def test_reply_tools_gated_by_tool_enabled(tmp_path_factory, tool):
    pytest.importorskip("mcp")
    enabled = load_server_with_disabled(tmp_path_factory.mktemp("on"), [], f"_gwtest_on_{tool}")
    assert hasattr(enabled, tool)
    disabled = load_server_with_disabled(tmp_path_factory.mktemp("off"), [tool], f"_gwtest_off_{tool}")
    assert not hasattr(disabled, tool)
