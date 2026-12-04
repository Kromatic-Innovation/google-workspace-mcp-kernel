#!/usr/bin/env python3
"""Hermetic tests for attachment download and draft attachments (issue #89)."""

from __future__ import annotations

import asyncio
import base64
import json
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
)

PDF = b"%PDF-1.4 fake pdf bytes"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _attachment_api(filename: str, mime_type: str = "application/pdf", data: bytes = PDF):
    message = gmail_message("m-1", "t-1", {"Subject": "x"}, payload={
        "mimeType": "multipart/mixed",
        "parts": [{"mimeType": mime_type, "filename": filename, "body": {"attachmentId": "ATT-1", "size": len(data)}}],
    })
    return FakeApi({
        ("GET", "/messages/m-1/attachments/ATT-1"): {"data": _b64(data), "size": len(data)},
        ("GET", "/messages/m-1"): message,
    })


# ---------------------------------------------------------------------------
# save_attachment
# ---------------------------------------------------------------------------


def test_save_attachment_writes_file_and_returns_metadata(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    save_dir = tmp_path_factory.mktemp("dl")
    monkeypatch.setattr(mod, "api_request", _attachment_api("report.pdf"))
    out = mod.save_attachment("m-1", "ATT-1", str(save_dir))
    assert out == {"path": str(save_dir / "report.pdf"), "size": len(PDF), "mimeType": "application/pdf"}
    assert (save_dir / "report.pdf").read_bytes() == PDF
    assert "data" not in out


def test_traversal_filename_lands_inside_save_dir(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    root = tmp_path_factory.mktemp("root")
    save_dir = root / "dl"
    monkeypatch.setattr(mod, "api_request", _attachment_api("../../etc/passwd"))
    out = mod.save_attachment("m-1", "ATT-1", str(save_dir))
    path = os.path.realpath(out["path"])
    assert os.path.dirname(path) == os.path.realpath(save_dir)
    assert os.listdir(save_dir) == [os.path.basename(path)]
    assert "/" not in os.path.basename(path)
    assert sorted(os.listdir(root)) == ["dl"]


@pytest.mark.parametrize("raw,expected", [
    ("a/b\\c.txt", "a_b_c.txt"),
    ("..", "attachment"),
    ("", "attachment"),
    (None, "attachment"),
    ("nul\x00.txt", "nul.txt"),
])
def test_safe_attachment_filename(raw, expected):
    assert load_wrapper().safe_attachment_filename(raw) == expected


def test_existing_file_is_never_overwritten(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    save_dir = tmp_path_factory.mktemp("dl")
    (save_dir / "report.pdf").write_bytes(b"original")
    (save_dir / "report-1.pdf").write_bytes(b"original-1")
    monkeypatch.setattr(mod, "api_request", _attachment_api("report.pdf"))
    out = mod.save_attachment("m-1", "ATT-1", str(save_dir))
    assert out["path"] == str(save_dir / "report-2.pdf")
    assert (save_dir / "report.pdf").read_bytes() == b"original"
    assert (save_dir / "report-1.pdf").read_bytes() == b"original-1"
    assert (save_dir / "report-2.pdf").read_bytes() == PDF


def test_no_extension_suffix(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    save_dir = tmp_path_factory.mktemp("dl")
    (save_dir / "README").write_bytes(b"x")
    monkeypatch.setattr(mod, "api_request", _attachment_api("README", "text/plain"))
    assert mod.save_attachment("m-1", "ATT-1", str(save_dir))["path"] == str(save_dir / "README-1")


def test_get_attachment_cli_with_save_dir(monkeypatch, capsys, tmp_path_factory):
    mod = load_wrapper()
    save_dir = tmp_path_factory.mktemp("dl")
    monkeypatch.setattr(mod, "api_request", _attachment_api("report.pdf"))
    monkeypatch.setattr(sys, "argv", ["gmail_wrapper.py", "get-attachment", "--message-id", "m-1",
                                      "--attachment-id", "ATT-1", "--save-dir", str(save_dir)])
    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["path"] == str(save_dir / "report.pdf") and "data" not in out


def test_get_attachment_cli_without_save_dir_is_unchanged(monkeypatch, capsys):
    mod = load_wrapper()
    monkeypatch.setattr(mod, "api_request", _attachment_api("report.pdf"))
    monkeypatch.setattr(sys, "argv", ["gmail_wrapper.py", "get-attachment", "--message-id", "m-1",
                                      "--attachment-id", "ATT-1"])
    assert mod.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["data"] == _b64(PDF) and out["filename"] == "report.pdf"


# ---------------------------------------------------------------------------
# draft attachments
# ---------------------------------------------------------------------------


def _files(tmp_path_factory):
    d = tmp_path_factory.mktemp("att")
    (d / "plan.pdf").write_bytes(PDF)
    (d / "notes.txt").write_text("some notes\n")
    (d / "blob.unknownext").write_bytes(b"\x00\x01")
    return d


def _draft_api():
    parent = gmail_message("m-1", "t-42", {"From": "a@x.test", "To": "me@x.test", "Subject": "Plan", "Message-ID": "<p@x>"})
    return FakeApi({("GET", "/messages/m-1"): parent, ("POST", "/drafts"): {"id": "r-1"}})


def _posted_mime(api):
    posts = api.calls_to("POST", "/drafts")
    assert len(posts) == 1
    return posts[0]["payload"]["message"], parse_raw(posts[0]["payload"]["message"]["raw"])


def _attachment_summary(mime):
    return [(a.get_filename(), a.get_content_type(), a.get_content()) for a in mime.iter_attachments()]


def test_draft_new_attachment_parts(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    d = _files(tmp_path_factory)
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_new("b@x.test", "Plan", "See attached.", attachments=[str(d / "plan.pdf"), str(d / "notes.txt"), str(d / "blob.unknownext")])
    _msg, mime = _posted_mime(api)
    assert mime.get_content_type() == "multipart/mixed"
    assert mime.get_body(("plain",)).get_content().strip() == "See attached."
    assert _attachment_summary(mime) == [
        ("plan.pdf", "application/pdf", PDF),
        ("notes.txt", "text/plain", "some notes\n"),
        ("blob.unknownext", "application/octet-stream", b"\x00\x01"),
    ]


def test_draft_new_html_and_attachment(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    d = _files(tmp_path_factory)
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_new("b@x.test", "Plan", "plain", body_html="<p>html</p>", attachments=[str(d / "plan.pdf")])
    _msg, mime = _posted_mime(api)
    assert mime.get_body(("html",)) is not None
    assert [a.get_filename() for a in mime.iter_attachments()] == ["plan.pdf"]


def test_draft_reply_attachment_keeps_threading(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    d = _files(tmp_path_factory)
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_reply("m-1", "reply", attachments=[str(d / "plan.pdf")])
    msg, mime = _posted_mime(api)
    assert msg["threadId"] == "t-42"
    assert mime["In-Reply-To"] == "<p@x>"
    assert [a.get_filename() for a in mime.iter_attachments()] == ["plan.pdf"]


def test_draft_reply_all_attachment(monkeypatch, tmp_path_factory):
    mod = load_wrapper()
    d = _files(tmp_path_factory)
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    mod.draft_reply_all("m-1", "reply", attachments=[str(d / "notes.txt")])
    msg, mime = _posted_mime(api)
    assert msg["threadId"] == "t-42"
    assert [a.get_filename() for a in mime.iter_attachments()] == ["notes.txt"]


@pytest.mark.parametrize("call", ["draft_new", "draft_reply", "draft_reply_all"])
def test_missing_attachment_fails_before_any_api_call(monkeypatch, tmp_path_factory, call):
    mod = load_wrapper()
    missing = str(tmp_path_factory.mktemp("att") / "nope.pdf")
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    args = ("b@x.test", "s", "b") if call == "draft_new" else ("m-1", "b")
    with pytest.raises(RuntimeError, match="Attachment file not found"):
        getattr(mod, call)(*args, attachments=[missing])
    assert api.calls == []


@pytest.mark.parametrize("call", ["draft_new", "draft_reply", "draft_reply_all"])
def test_oversize_attachments_fail_before_any_api_call(monkeypatch, tmp_path_factory, call):
    mod = load_wrapper()
    d = tmp_path_factory.mktemp("big")
    # Two sparse files: 13 MB + 12 MB = 25 MB > 24 MB, cheap to create.
    for name, size in (("a.bin", 13 * 1024 * 1024), ("b.bin", 12 * 1024 * 1024)):
        with open(d / name, "wb") as f:
            f.truncate(size)
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    args = ("b@x.test", "s", "b") if call == "draft_new" else ("m-1", "b")
    with pytest.raises(RuntimeError, match="24 MB"):
        getattr(mod, call)(*args, attachments=[str(d / "a.bin"), str(d / "b.bin")])
    assert api.calls == []


def test_exactly_24mb_is_allowed():
    mod = load_wrapper()
    import tempfile

    with tempfile.NamedTemporaryFile() as f:
        f.truncate(mod.MAX_ATTACHMENT_BYTES)
        mod.check_attachments([f.name])


def test_missing_attachment_via_cli_is_structured_error(monkeypatch, capsys, tmp_path_factory):
    mod = load_wrapper()
    api = _draft_api()
    monkeypatch.setattr(mod, "api_request", api)
    missing = str(tmp_path_factory.mktemp("att") / "nope.pdf")
    monkeypatch.setattr(sys, "argv", ["gmail_wrapper.py", "draft-reply", "--id", "m-1", "--body", "b",
                                      f"--attachment={missing}"])
    assert mod.main() != 0
    assert "Attachment file not found" in json.loads(capsys.readouterr().out)["error"]
    assert api.calls == []


@pytest.mark.parametrize("command,extra", [
    ("draft-new", ["--to", "a@x.test", "--subject", "s", "--body", "b"]),
    ("draft-reply", ["--id", "m-1", "--body", "b"]),
    ("draft-reply-all", ["--id", "m-1", "--body", "b"]),
])
def test_attachment_flag_is_repeatable(command, extra):
    mod = load_wrapper()
    args = mod.parser().parse_args([command, *extra, "--attachment", "/a", "--attachment", "/b"])
    assert args.attachment == ["/a", "/b"]
    assert mod.parser().parse_args([command, *extra]).attachment == []


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_attach")
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append(list(args))
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured = calls
    return mod


def test_mcp_get_attachment(server):
    asyncio.run(server.gmail_get_attachment(message_id="m-1", attachment_id="ATT-1", save_dir="/tmp/dl"))
    assert server._captured[0] == [
        "get-attachment", "--message-id", "m-1", "--attachment-id", "ATT-1", "--save-dir", "/tmp/dl",
    ]


def test_mcp_get_attachment_docstring_never_bytes(server):
    assert "never the raw bytes" in " ".join(server.gmail_get_attachment.__doc__.split())


@pytest.mark.parametrize("tool,kwargs", [
    ("gmail_create_draft", {"to": "a@x.test", "subject": "s", "body": "b"}),
    ("gmail_draft_reply", {"message_id": "m-1", "body": "b"}),
    ("gmail_draft_reply_all", {"message_id": "m-1", "body": "b"}),
])
def test_mcp_draft_tools_pass_attachments(server, tool, kwargs):
    asyncio.run(getattr(server, tool)(**kwargs, attachments=["/x/a.pdf", "/x/b.txt"]))
    args = server._captured[0]
    assert args[-2:] == ["--attachment=/x/a.pdf", "--attachment=/x/b.txt"]
    asyncio.run(getattr(server, tool)(**kwargs))
    assert not any(a.startswith("--attachment") for a in server._captured[1])


def test_get_attachment_gated_by_tool_enabled(tmp_path_factory):
    pytest.importorskip("mcp")
    on = load_server_with_disabled(tmp_path_factory.mktemp("on"), [], "_gwtest_aon")
    assert hasattr(on, "gmail_get_attachment")
    off = load_server_with_disabled(tmp_path_factory.mktemp("off"), ["gmail_get_attachment"], "_gwtest_aoff")
    assert not hasattr(off, "gmail_get_attachment")
