#!/usr/bin/env python3
"""Hermetic tests for decoded Gmail bodies (issue #86).

`extract_bodies` over real-shaped Gmail payload trees, and the `get` / `thread`
subcommands plus their MCP tools.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from gmail_fakes import FakeApi, gmail_message, load_server, load_wrapper  # noqa: E402


def _b64(text: str, charset: str = "utf-8") -> str:
    return base64.urlsafe_b64encode(text.encode(charset)).decode().rstrip("=")


def _part(mime_type: str, text: str | None = None, charset: str = "utf-8", **extra) -> dict:
    headers = [{"name": "Content-Type", "value": f"{mime_type}; charset={charset}"}]
    body = {"size": len(text or "")}
    if text is not None:
        body["data"] = _b64(text, charset)
    return {"mimeType": mime_type, "headers": headers, "body": body, **extra}


# multipart/mixed
# ├── multipart/alternative
# │   ├── text/plain
# │   └── text/html
# └── application/pdf (attachment)
NESTED = {
    "mimeType": "multipart/mixed",
    "headers": [{"name": "Subject", "value": "Report"}],
    "body": {"size": 0},
    "parts": [
        {
            "mimeType": "multipart/alternative",
            "body": {"size": 0},
            "parts": [
                _part("text/plain", "Hello Bob,\nThe report is attached.\n"),
                _part("text/html", "<p>Hello Bob,</p><p>The report is attached.</p>"),
            ],
        },
        {
            "mimeType": "application/pdf",
            "filename": "report.pdf",
            "headers": [{"name": "Content-Disposition", "value": 'attachment; filename="report.pdf"'}],
            "body": {"attachmentId": "ATT-1", "size": 12345},
        },
    ],
}

HTML_ONLY = _part(
    "text/html",
    "<html><head><style>p{color:red}</style></head><body>"
    "<p>Meeting moved to <b>3pm</b> &amp; room 2.</p><div>See you</div></body></html>",
)

LATIN1 = _part("text/plain", "Café crème à côté", charset="iso-8859-1")


def test_nested_alternative_in_mixed_with_attachment():
    mod = load_wrapper()
    out = mod.extract_bodies(NESTED)
    assert out["text"] == "Hello Bob,\nThe report is attached.\n"
    assert "<p>Hello Bob,</p>" in out["html"]
    assert out["attachments"] == [
        {"filename": "report.pdf", "mimeType": "application/pdf", "size": 12345, "attachmentId": "ATT-1"}
    ]


def test_html_only_message_yields_non_empty_text():
    mod = load_wrapper()
    out = mod.extract_bodies(HTML_ONLY)
    # Counter-example from the issue: HTML-only must not give an empty body_text.
    assert out["text"]
    assert out["text"] == "Meeting moved to 3pm & room 2.\n\nSee you"
    assert "color:red" not in out["text"]
    assert out["html"].startswith("<html>")
    assert out["attachments"] == []


@pytest.mark.parametrize("html", [
    "<html><head><meta charset=utf-8><body><p>Body survives</p></body></html>",
    "<html><head><title>Subject</title><meta charset=utf-8><body><p>Body survives</p></body></html>",
])
def test_unclosed_head_does_not_hide_body(html):
    mod = load_wrapper()
    assert mod.html_to_text(html) == "Body survives"


def test_iso_8859_1_charset_is_decoded():
    mod = load_wrapper()
    out = mod.extract_bodies(LATIN1)
    assert out["text"] == "Café crème à côté"


def test_unknown_charset_falls_back_without_raising():
    mod = load_wrapper()
    part = _part("text/plain", "plain ascii")
    part["headers"] = [{"name": "Content-Type", "value": "text/plain; charset=x-no-such-charset"}]
    out = mod.extract_bodies(part)
    assert out["text"] == "plain ascii"


def test_undecodable_bytes_are_replaced_not_raised():
    mod = load_wrapper()
    part = {
        "mimeType": "text/plain",
        "headers": [{"name": "Content-Type", "value": "text/plain; charset=utf-8"}],
        "body": {"data": base64.urlsafe_b64encode(b"ok \xff\xfe end").decode()},
    }
    assert mod.extract_bodies(part)["text"].startswith("ok ")


def test_empty_payload():
    mod = load_wrapper()
    assert mod.extract_bodies({}) == {"text": "", "html": "", "attachments": []}


def test_cap_body():
    mod = load_wrapper()
    assert mod.cap_body("abcdef", 3) == ("abc", True)
    assert mod.cap_body("abc", 3) == ("abc", False)
    assert mod.cap_body("abcdef", 0) == ("abcdef", False)


# ---------------------------------------------------------------------------
# get / thread subcommands
# ---------------------------------------------------------------------------

HEADERS = {"From": "a@x.test", "To": "b@x.test", "Subject": "Report", "Date": "Mon, 1 Dec 2026 10:00:00 +0000"}


def _full_message(msg_id="m-1", payload=None):
    msg = gmail_message(msg_id, "t-1", HEADERS, snippet="Hello Bob", labelIds=["INBOX"])
    msg["payload"].update(payload or NESTED)
    msg["payload"]["headers"] = [{"name": k, "value": v} for k, v in HEADERS.items()]
    return msg


def _run_get(mod, capsys, fmt="full", max_chars=20000):
    rc = mod.cmd_get(argparse.Namespace(id="m-1", format=fmt, max_body_chars=max_chars))
    assert rc == 0
    return json.loads(capsys.readouterr().out)


def test_get_full_returns_summary_body_and_attachments(monkeypatch, capsys):
    mod = load_wrapper()
    api = FakeApi({("GET", "/messages/m-1"): _full_message()})
    monkeypatch.setattr(mod, "api_request", api)
    out = _run_get(mod, capsys)
    assert api.calls[0]["params"] == {"format": "full"}
    assert out["id"] == "m-1" and out["threadId"] == "t-1"
    assert out["subject"] == "Report" and out["from"] == "a@x.test"
    assert out["body_text"] == "Hello Bob,\nThe report is attached.\n"
    assert out["truncated"] is False
    assert out["attachments"][0]["attachmentId"] == "ATT-1"
    assert "payload" not in out


def test_get_full_truncates_body(monkeypatch, capsys):
    mod = load_wrapper()
    monkeypatch.setattr(mod, "api_request", FakeApi({("GET", "/messages/m-1"): _full_message()}))
    out = _run_get(mod, capsys, max_chars=5)
    assert out["body_text"] == "Hello"
    assert out["truncated"] is True


@pytest.mark.parametrize("fmt", ["metadata", "minimal", "raw"])
def test_get_other_formats_return_raw_payload_unchanged(monkeypatch, capsys, fmt):
    mod = load_wrapper()
    raw = {"id": "m-1", "threadId": "t-1", "raw": "UkFX", "payload": {"headers": []}}
    api = FakeApi({("GET", "/messages/m-1"): raw})
    monkeypatch.setattr(mod, "api_request", api)
    assert _run_get(mod, capsys, fmt=fmt) == raw
    assert api.calls[0]["params"] == {"format": fmt}


def test_get_parser_default_max_body_chars():
    mod = load_wrapper()
    args = mod.parser().parse_args(["get", "--id", "m-1"])
    assert args.format == "full" and args.max_body_chars == 20000


def _thread_api(fmt_seen):
    def thread(params, _payload):
        fmt_seen.append(params["format"])
        return {"messages": [_full_message("m-1"), _full_message("m-2", payload=HTML_ONLY)]}

    return FakeApi({
        ("GET", "/messages/m-1"): {"id": "m-1", "threadId": "t-1"},
        ("GET", "/threads/t-1"): thread,
    })


def test_thread_without_bodies_is_unchanged(monkeypatch, capsys):
    mod = load_wrapper()
    seen = []
    monkeypatch.setattr(mod, "api_request", _thread_api(seen))
    args = mod.parser().parse_args(["thread", "--id", "m-1"])
    assert mod.cmd_thread(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert seen == ["metadata"]
    assert len(out) == 2
    assert all("body_text" not in m for m in out)


def test_thread_include_bodies_fetches_full_and_decodes(monkeypatch, capsys):
    mod = load_wrapper()
    seen = []
    monkeypatch.setattr(mod, "api_request", _thread_api(seen))
    args = mod.parser().parse_args(["thread", "--id", "m-1", "--include-bodies", "--max-body-chars", "10"])
    assert mod.cmd_thread(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert seen == ["full"]
    assert out[0]["body_text"] == "Hello Bob,"
    assert out[0]["truncated"] is True
    assert out[1]["body_text"] == "Meeting moved to 3pm & room 2.\nSee you"[:10]


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_bodies")
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append(list(args))
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured = calls
    return mod


def test_mcp_get_message_defaults(server):
    asyncio.run(server.gmail_get_message(message_id="m-1"))
    assert server._captured[0] == ["get", "--id", "m-1", "--format", "full", "--max-body-chars", "20000"]


def test_mcp_get_message_raw_format_passthrough(server):
    asyncio.run(server.gmail_get_message(message_id="m-1", format="raw"))
    args = server._captured[0]
    assert args[args.index("--format") + 1] == "raw"


def test_mcp_get_thread_default_has_no_bodies(server):
    asyncio.run(server.gmail_get_thread(message_id="m-1"))
    assert server._captured[0] == ["thread", "--id", "m-1"]


def test_mcp_get_thread_include_bodies(server):
    asyncio.run(server.gmail_get_thread(message_id="m-1", include_bodies=True, max_body_chars=500))
    assert server._captured[0] == ["thread", "--id", "m-1", "--include-bodies", "--max-body-chars", "500"]
