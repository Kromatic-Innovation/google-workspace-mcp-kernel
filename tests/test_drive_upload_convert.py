#!/usr/bin/env python3
"""Hermetic tests for `drive_upload_file(convert=True)` (#93)."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os

import pytest

from google_workspace_mcp_kernel import google_drive_wrapper as drive

SHEET = "application/vnd.google-apps.spreadsheet"
DOC = "application/vnd.google-apps.document"
SLIDES = "application/vnd.google-apps.presentation"


@pytest.fixture
def calls(monkeypatch):
    seen: list[dict] = []

    def _fake(method, url, params=None, raw_data=None, **kwargs):
        seen.append({"method": method, "url": url, "params": params, "raw": raw_data})
        return {"id": "N"}

    monkeypatch.setattr(drive, "api_request", _fake)
    return seen


def _metadata(raw: bytes) -> dict:
    """The JSON metadata part of the multipart/related body."""
    part = raw.split(b"\r\n\r\n", 1)[1].split(b"\r\n--gwmk_upload_boundary", 1)[0]
    return json.loads(part)


def _upload(tmp_path, filename, *, convert, folder_id=None):
    path = tmp_path / filename
    path.write_bytes(b"data")
    return argparse.Namespace(file=str(path), folder_id=folder_id, convert=convert)


@pytest.mark.parametrize(
    "filename,native,name",
    [
        ("Report.xlsx", SHEET, "Report"),
        ("old.xls", SHEET, "old"),
        ("data.csv", SHEET, "data"),
        ("calc.ods", SHEET, "calc"),
        ("Memo.docx", DOC, "Memo"),
        ("Memo.doc", DOC, "Memo"),
        ("Memo.odt", DOC, "Memo"),
        ("notes.txt", DOC, "notes"),
        ("README.md", DOC, "README"),
        ("Deck.pptx", SLIDES, "Deck"),
        ("Deck.ppt", SLIDES, "Deck"),
        ("Deck.odp", SLIDES, "Deck"),
        ("UPPER.XLSX", SHEET, "UPPER"),  # case-insensitive extension
        ("v1.2.report.xlsx", SHEET, "v1.2.report"),  # only the last extension drops
    ],
)
def test_convert_sets_native_mimetype_and_drops_extension(calls, tmp_path, filename, native, name):
    assert drive.cmd_upload(_upload(tmp_path, filename, convert=True, folder_id="FOLD")) == 0
    assert len(calls) == 1
    assert _metadata(calls[0]["raw"]) == {"name": name, "mimeType": native, "parents": ["FOLD"]}
    assert "mimeType" in calls[0]["params"]["fields"].split(",")


def test_convert_png_errors_before_any_api_call(calls, tmp_path, capsys):
    assert drive.cmd_upload(_upload(tmp_path, "pic.png", convert=True)) != 0
    assert calls == []
    out = json.loads(capsys.readouterr().out)
    assert "error" in out and "error_code" in out and ".png" in out["error"]


def test_convert_no_extension_errors_before_any_api_call(calls, tmp_path):
    assert drive.cmd_upload(_upload(tmp_path, "Makefile", convert=True)) != 0
    assert calls == []


def test_convert_false_unchanged(calls, tmp_path):
    drive.cmd_upload(_upload(tmp_path, "Report.xlsx", convert=False))
    assert _metadata(calls[0]["raw"]) == {"name": "Report.xlsx"}


def test_convert_false_png_still_uploads(calls, tmp_path):
    drive.cmd_upload(_upload(tmp_path, "pic.png", convert=False))
    assert len(calls) == 1
    assert _metadata(calls[0]["raw"]) == {"name": "pic.png"}


def test_namespace_without_convert_attr_behaves_as_false(calls, tmp_path):
    ns = _upload(tmp_path, "Report.xlsx", convert=False)
    del ns.convert
    drive.cmd_upload(ns)
    assert _metadata(calls[0]["raw"]) == {"name": "Report.xlsx"}


def test_cli_flag_parses():
    p = drive.parser()
    assert p.parse_args(["upload", "--file", "a.xlsx", "--convert"]).convert is True
    assert p.parse_args(["upload", "--file", "a.xlsx"]).convert is False


pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)), "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_93", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list[list[str]] = []

    async def _fake_run_json(wrapper, args, account="1"):
        seen.append(args)
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod.seen = seen
    return mod


def test_tool_passes_convert_flag(server):
    asyncio.run(server.drive_upload_file("/x/a.xlsx", convert=True))
    assert server.seen[-1] == ["upload", "--file", "/x/a.xlsx", "--convert"]


def test_tool_default_has_no_convert_flag(server):
    asyncio.run(server.drive_upload_file("/x/a.xlsx", folder_id="F"))
    assert server.seen[-1] == ["upload", "--file", "/x/a.xlsx", "--folder-id", "F"]


@pytest.mark.parametrize("filename", sorted("f" + ext for ext in drive.CONVERT_MIME_BY_EXT))
def test_convert_media_part_names_the_source_type_without_mimetypes(calls, tmp_path, monkeypatch, filename):
    """Sentry review on #112: Drive needs the source Content-Type to convert, and a
    host's mimetypes table can lack .md/.odt/.ods/... So converting never relies
    on it; the media part always names the source type from SOURCE_MIME_BY_EXT."""
    import mimetypes

    monkeypatch.setattr(mimetypes, "guess_type", lambda *a, **k: (None, None))
    assert drive.cmd_upload(_upload(tmp_path, filename, convert=True)) == 0
    ext = "." + filename.rsplit(".", 1)[1]
    expected = drive.SOURCE_MIME_BY_EXT[ext].encode()
    assert b"Content-Type: " + expected + b"\r\n" in calls[0]["raw"]
    assert b"application/octet-stream" not in calls[0]["raw"]
