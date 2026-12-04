#!/usr/bin/env python3
"""Hermetic tests for listing, reading and updating drafts (issue #88)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from email.message import EmailMessage

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from gmail_fakes import (  # noqa: E402
    FakeApi,
    gmail_message,
    load_server,
    load_server_with_disabled,
    load_wrapper,
    parse_raw,
)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _reply_draft_mime(html: bool = False, attachment: bool = False) -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = "alice@example.com"
    msg["Cc"] = "bob@example.com"
    msg["Subject"] = "Re: Quarterly plan"
    msg["In-Reply-To"] = "<p@x>"
    msg["References"] = "<a@x> <p@x>"
    msg.set_content("Old body.\n")
    if html:
        msg.add_alternative("<p>Old body.</p>", subtype="html")
    if attachment:
        msg.add_attachment(b"%PDF-1.4 data", maintype="application", subtype="pdf", filename="plan.pdf")
    return msg


def _raw_draft(mime: EmailMessage, draft_id="r-1", thread_id="t-42") -> dict:
    return {"id": draft_id, "message": {"id": "dm-1", "threadId": thread_id, "raw": _b64(mime.as_bytes())}}


def _update_api(mime: EmailMessage):
    return FakeApi({
        ("GET", "/drafts/r-1"): _raw_draft(mime),
        ("PUT", "/drafts/r-1"): lambda _p, payload: {"id": "r-1", "message": {"id": "dm-2", "threadId": "t-42"}},
    })


def _put_message(api):
    puts = api.calls_to("PUT", "/drafts/r-1")
    assert len(puts) == 1
    payload = puts[0]["payload"]
    assert payload["id"] == "r-1"
    return payload["message"]


# ---------------------------------------------------------------------------
# draft_update
# ---------------------------------------------------------------------------


def test_update_body_only_keeps_thread_and_reply_headers(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body="New body.")

    assert api.calls_to("GET", "/drafts/r-1")[0]["params"] == {"format": "raw"}
    message = _put_message(api)
    # Counter-example from the issue: body-only update keeps In-Reply-To + threadId.
    assert message["threadId"] == "t-42"
    mime = parse_raw(message["raw"])
    assert mime["In-Reply-To"] == "<p@x>"
    assert mime["References"] == "<a@x> <p@x>"
    assert mime["To"] == "alice@example.com"
    assert mime["Cc"] == "bob@example.com"
    assert mime["Subject"] == "Re: Quarterly plan"
    assert mime.get_body(("plain",)).get_content().strip() == "New body."


def test_update_raw_mime_text_contains_in_reply_to(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body="New body.")
    raw = _put_message(api)["raw"]
    text = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    assert "In-Reply-To: <p@x>" in text


def test_update_overrides_only_passed_fields(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", subject="Re: New plan", to="carol@example.com", bcc="eve@example.com")
    mime = parse_raw(_put_message(api)["raw"])
    assert mime["Subject"] == "Re: New plan"
    assert mime["To"] == "carol@example.com"
    assert mime["Bcc"] == "eve@example.com"
    assert mime["Cc"] == "bob@example.com"
    assert len(mime.get_all("To")) == 1
    assert mime.get_body(("plain",)).get_content().strip() == "Old body."


def test_update_empty_string_clears_cc(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", cc="")
    assert parse_raw(_put_message(api)["raw"])["Cc"] is None


def test_update_with_nothing_passed_keeps_both_parts(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime(html=True))
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", subject="Re: Quarterly plan v2")
    mime = parse_raw(_put_message(api)["raw"])
    assert mime.get_body(("plain",)).get_content().strip() == "Old body."
    assert "<p>Old body.</p>" in mime.get_body(("html",)).get_content()


def test_update_body_without_html_drops_stale_html(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime(html=True))
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body="New body.")
    mime = parse_raw(_put_message(api)["raw"])
    assert mime.get_body(("html",)) is None
    assert mime.get_body(("plain",)).get_content().strip() == "New body."


def test_update_html_only_keeps_plain(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime(html=True))
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body_html="<p>New</p>")
    mime = parse_raw(_put_message(api)["raw"])
    assert mime.get_body(("plain",)).get_content().strip() == "Old body."
    assert "<p>New</p>" in mime.get_body(("html",)).get_content()


def test_update_keeps_attachments(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_reply_draft_mime(attachment=True))
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body="New body.")
    mime = parse_raw(_put_message(api)["raw"])
    atts = list(mime.iter_attachments())
    assert [a.get_filename() for a in atts] == ["plan.pdf"]
    assert atts[0].get_content() == b"%PDF-1.4 data"
    assert mime["In-Reply-To"] == "<p@x>"


def _inline_image_draft() -> EmailMessage:
    msg = EmailMessage()
    msg["To"] = "alice@example.com"
    msg["Subject"] = "Logo"
    msg["In-Reply-To"] = "<p@x>"
    msg.set_content("See logo.\n")
    msg.add_alternative('<p>See <img src="cid:logo@x"></p>', subtype="html")
    msg.get_body(("html",)).add_related(
        b"\x89PNG fake", maintype="image", subtype="png", cid="<logo@x>", filename="logo.png",
        disposition="inline",
    )
    msg.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="plan.pdf")
    return msg


def _parts_by_name(mime):
    return {p.get_filename(): p for p in mime.walk() if p.get_filename()}


def test_update_keeps_inline_image_cid_beside_html(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_inline_image_draft())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", subject="Logo v2")
    mime = parse_raw(_put_message(api)["raw"])
    parts = _parts_by_name(mime)
    logo = parts["logo.png"]
    assert logo["Content-ID"] == "<logo@x>"
    assert logo.get_content_disposition() == "inline"
    assert logo.get_content() == b"\x89PNG fake"
    related = [p for p in mime.walk() if p.get_content_type() == "multipart/related"]
    assert len(related) == 1
    assert {p.get_content_type() for p in related[0].iter_parts()} == {"text/html", "image/png"}
    assert parts["plan.pdf"].get_content_disposition() == "attachment"
    assert "cid:logo@x" in mime.get_body(("html",)).get_content()


def test_update_body_only_keeps_inline_image_part(monkeypatch):
    mod = load_wrapper()
    api = _update_api(_inline_image_draft())
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_update("r-1", body="New body.")
    mime = parse_raw(_put_message(api)["raw"])
    # HTML is dropped (body-only update); the image is kept, cid intact.
    assert mime.get_body(("html",)) is None
    assert _parts_by_name(mime)["logo.png"]["Content-ID"] == "<logo@x>"


def test_update_unknown_draft_is_not_found(monkeypatch, capsys):
    mod = load_wrapper()

    def missing(_p, _payload):
        raise RuntimeError('Gmail API error 404: {"error": {"code": 404, "message": "Requested entity was not found."}}')

    monkeypatch.setattr(mod, "api_request", FakeApi({("GET", "/drafts/nope"): missing}))
    monkeypatch.setattr(sys, "argv", ["gmail_wrapper.py", "draft-update", "--id", "nope", "--body", "x"])
    rc = mod.main()
    out = json.loads(capsys.readouterr().out)
    assert rc != 0
    assert out["error"] == "Draft not found: nope"
    assert out["error_code"] == "not_found"


def test_other_api_errors_are_not_masked_as_not_found(monkeypatch):
    mod = load_wrapper()

    def boom(_p, _payload):
        raise RuntimeError("Gmail API error 500: backend")

    monkeypatch.setattr(mod, "api_request", FakeApi({("GET", "/drafts/r-1"): boom}))
    with pytest.raises(RuntimeError, match="500"):
        mod.draft_get("r-1")


# ---------------------------------------------------------------------------
# draft_list / draft_get
# ---------------------------------------------------------------------------

HEADERS = {"To": "alice@example.com", "Cc": "bob@example.com", "Bcc": "eve@example.com", "Subject": "Re: Plan"}


def _draft_resource(draft_id, msg_id, payload_extra=None):
    message = gmail_message(msg_id, "t-" + msg_id, HEADERS, snippet="Old body", payload=payload_extra or {})
    return {"id": draft_id, "message": message}


def test_draft_list_fields_and_query(monkeypatch):
    mod = load_wrapper()
    api = FakeApi({
        ("GET", "/drafts"): {"drafts": [{"id": "r-1", "message": {"id": "dm-1"}}, {"id": "r-2", "message": {"id": "dm-2"}}]},
        ("GET", "/drafts/r-1"): _draft_resource("r-1", "dm-1"),
        ("GET", "/drafts/r-2"): _draft_resource("r-2", "dm-2"),
    })
    monkeypatch.setattr(mod, "api_request", api)
    out = mod.draft_list("to:alice", 5)
    assert api.calls[0]["params"] == {"maxResults": 5, "q": "to:alice"}
    assert api.calls_to("GET", "/drafts/r-1")[0]["params"] == {"format": "metadata"}
    assert out[0] == {
        "draft_id": "r-1", "message_id": "dm-1", "threadId": "t-dm-1",
        "to": "alice@example.com", "subject": "Re: Plan", "snippet": "Old body",
    }
    assert len(out) == 2


def test_draft_list_empty(monkeypatch):
    mod = load_wrapper()
    monkeypatch.setattr(mod, "api_request", FakeApi({("GET", "/drafts"): {}}))
    assert mod.draft_list() == []


def test_draft_get_body_and_cc_bcc(monkeypatch):
    mod = load_wrapper()
    plain = {
        "mimeType": "text/plain",
        "headers": [{"name": "Content-Type", "value": "text/plain; charset=utf-8"}],
        "body": {"data": _b64("Old body.\n".encode())},
    }
    api = FakeApi({("GET", "/drafts/r-1"): _draft_resource("r-1", "dm-1", {"mimeType": "multipart/alternative", "parts": [plain]})})
    monkeypatch.setattr(mod, "api_request", api)
    out = mod.draft_get("r-1")
    assert api.calls[0]["params"] == {"format": "full"}
    assert out["draft_id"] == "r-1" and out["message_id"] == "dm-1" and out["threadId"] == "t-dm-1"
    assert out["cc"] == "bob@example.com" and out["bcc"] == "eve@example.com"
    assert out["body_text"] == "Old body.\n"


def test_draft_get_unknown_is_not_found(monkeypatch):
    mod = load_wrapper()

    def missing(_p, _payload):
        raise RuntimeError("Gmail API error 404: not found")

    monkeypatch.setattr(mod, "api_request", FakeApi({("GET", "/drafts/nope"): missing}))
    with pytest.raises(RuntimeError, match="^Draft not found: nope$"):
        mod.draft_get("nope")


def test_draft_update_parser_keeps_unset_fields_none():
    mod = load_wrapper()
    args = mod.parser().parse_args(["draft-update", "--id", "r-1", "--body=-starts with dash"])
    assert args.body == "-starts with dash"
    assert args.subject is None and args.to is None and args.cc is None and args.bcc is None
    assert args.body_html is None


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

TOOLS = ["gmail_list_drafts", "gmail_get_draft", "gmail_update_draft"]


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_drafts")
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append(list(args))
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured = calls
    return mod


def test_mcp_list_drafts(server):
    asyncio.run(server.gmail_list_drafts(query="to:a", limit=3))
    assert server._captured[0] == ["draft-list", "--query=to:a", "--limit", "3"]


def test_mcp_list_drafts_negated_query_is_not_a_flag(server):
    asyncio.run(server.gmail_list_drafts(query="-to:me"))
    assert server._captured[0][1] == "--query=-to:me"


def test_draft_list_parser_accepts_negated_query():
    mod = load_wrapper()
    assert mod.parser().parse_args(["draft-list", "--query=-to:me"]).query == "-to:me"


def test_mcp_get_draft(server):
    asyncio.run(server.gmail_get_draft(draft_id="r-1"))
    assert server._captured[0] == ["draft-get", "--id", "r-1"]


def test_mcp_update_draft_passes_only_given_fields(server):
    asyncio.run(server.gmail_update_draft(draft_id="r-1", body="New", cc=""))
    assert server._captured[0] == ["draft-update", "--id", "r-1", "--body=New", "--cc="]


def test_mcp_update_draft_all_fields(server):
    asyncio.run(server.gmail_update_draft(
        draft_id="r-1", body="b", subject="s", to="t@x.test", cc="c@x.test", bcc="d@x.test", body_html="<p>h</p>",
    ))
    assert server._captured[0][3:] == [
        "--body=b", "--subject=s", "--to=t@x.test", "--cc=c@x.test", "--bcc=d@x.test", "--body-html=<p>h</p>",
    ]


@pytest.mark.parametrize("tool", TOOLS)
def test_tool_docstrings_say_never_sends(server, tool):
    assert "never sends" in " ".join(getattr(server, tool).__doc__.split())


@pytest.mark.parametrize("tool", TOOLS)
def test_tools_gated_by_tool_enabled(tmp_path_factory, tool):
    pytest.importorskip("mcp")
    on = load_server_with_disabled(tmp_path_factory.mktemp("on"), [], f"_gwtest_don_{tool}")
    assert hasattr(on, tool)
    off = load_server_with_disabled(tmp_path_factory.mktemp("off"), [tool], f"_gwtest_doff_{tool}")
    assert not hasattr(off, tool)
