#!/usr/bin/env python3
"""Hermetic tests for docs_replace_text / docs_insert_text (issue #95)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

import pytest

from google_workspace_mcp_kernel import google_docs_wrapper as docs

sys.path.insert(0, os.path.dirname(__file__))
from gmail_fakes import load_server  # noqa: E402


def _para(start, text, style):
    return {
        "startIndex": start,
        "endIndex": start + len(text),
        "paragraph": {
            "paragraphStyle": {"namedStyleType": style},
            "elements": [{"textRun": {"content": text}}],
        },
    }


# "Summary" heading, "Summary" body paragraph, "Details" heading, last body paragraph.
FIXTURE_DOC = {
    "documentId": "d1",
    "body": {
        "content": [
            {"startIndex": 0, "endIndex": 1, "sectionBreak": {}},
            _para(1, "Intro\n", "NORMAL_TEXT"),  # 1-7
            _para(7, "Summary\n", "NORMAL_TEXT"),  # 7-15 (body, same text)
            _para(15, "Summary\n", "HEADING_2"),  # 15-23
            _para(23, "Body text\n", "NORMAL_TEXT"),  # 23-33
            _para(33, "Details\n", "HEADING_1"),  # 33-41 (last paragraph)
        ]
    },
}


@pytest.fixture
def api(monkeypatch):
    calls = []

    def fake(method, url, params=None, payload=None):
        calls.append({"method": method, "url": url, "payload": payload})
        if method == "GET":
            return FIXTURE_DOC
        reqs = payload["requests"]
        if "replaceAllText" in reqs[0]:
            return {"replies": [{"replaceAllText": {"occurrencesChanged": 3}}]}
        return {"replies": [{}]}

    monkeypatch.setattr(docs, "api_request", fake)
    return calls


def _insert(**kw):
    ns = dict(doc_id="d1", text="NEW", index=None, after_heading=None)
    ns.update(kw)
    return docs.cmd_insert(argparse.Namespace(**ns))


def _replace(**kw):
    ns = dict(doc_id="d1", find="{{date}}", replace="today", match_case=True)
    ns.update(kw)
    return docs.cmd_replace(argparse.Namespace(**ns))


def test_replace_sends_one_replace_all_text(api, capsys):
    assert _replace() == 0
    assert len(api) == 1
    assert api[0]["method"] == "POST"
    assert api[0]["url"].endswith("/documents/d1:batchUpdate")
    assert api[0]["payload"] == {
        "requests": [
            {
                "replaceAllText": {
                    "containsText": {"text": "{{date}}", "matchCase": True},
                    "replaceText": "today",
                }
            }
        ]
    }
    out = json.loads(capsys.readouterr().out)
    assert out["occurrencesChanged"] == 3
    assert "warning" not in out


def test_replace_match_case_false(api):
    _replace(match_case=False)
    assert api[0]["payload"]["requests"][0]["replaceAllText"]["containsText"]["matchCase"] is False


def test_replace_zero_matches_warns_not_errors(monkeypatch, capsys):
    monkeypatch.setattr(
        docs, "api_request",
        lambda *a, **k: {"replies": [{"replaceAllText": {}}]},
    )
    assert _replace() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["occurrencesChanged"] == 0
    assert out["warning"]
    assert "error" not in out


def test_insert_at_index(api, capsys):
    assert _insert(index=10) == 0
    assert api[1]["payload"] == {
        "requests": [{"insertText": {"location": {"index": 10}, "text": "NEW"}}]
    }
    assert json.loads(capsys.readouterr().out)["insertedAt"] == 10


def test_insert_after_heading_uses_heading_end_not_body_paragraph(api):
    assert _insert(after_heading="Summary") == 0
    # The HEADING_2 paragraph ends at 23; the NORMAL_TEXT "Summary" (ends 15) is ignored.
    assert api[1]["payload"]["requests"][0]["insertText"]["location"]["index"] == 23


def test_body_paragraph_with_same_text_is_not_a_heading(capsys, monkeypatch):
    doc = {"body": {"content": [
        {"endIndex": 1, "sectionBreak": {}},
        _para(1, "Summary\n", "NORMAL_TEXT"),
        _para(9, "Tail\n", "HEADING_1"),
    ]}}
    assert docs.find_heading_end_index(doc, "Summary") is None
    monkeypatch.setattr(docs, "api_request", lambda *a, **k: doc)
    assert _insert(after_heading="Summary") == 1
    assert "No heading found" in json.loads(capsys.readouterr().out)["error"]


def test_find_heading_strips_whitespace_and_last_paragraph(api):
    assert docs.find_heading_end_index(FIXTURE_DOC, "  Details ") == 40  # endIndex 41 - 1
    assert docs.find_heading_end_index(FIXTURE_DOC, "Intro") is None


def test_insert_index_past_end_errors_with_end_index(api, capsys):
    assert docs.get_end_index(FIXTURE_DOC) == 40
    assert _insert(index=500) == 1
    out = json.loads(capsys.readouterr().out)
    assert "end index 40" in out["error"]
    assert len(api) == 1  # GET only, no write


@pytest.mark.parametrize("kw", [{}, {"index": 5, "after_heading": "Summary"}])
def test_insert_requires_exactly_one_locator(api, capsys, kw):
    assert _insert(**kw) == 1
    assert "exactly one" in json.loads(capsys.readouterr().out)["error"]
    assert api == []


def test_parser_roundtrip():
    p = docs.parser()
    a = p.parse_args(["replace", "--doc-id", "d", "--find", "x", "--replace", "", "--no-match-case"])
    assert a.replace == "" and a.match_case is False
    a = p.parse_args(["insert", "--doc-id", "d", "--text", "t", "--index", "3"])
    assert a.index == 3 and a.after_heading is None


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_docs_edit")
    calls = []

    async def _fake(wrapper, args, account="1"):
        calls.append({"wrapper": wrapper, "args": list(args), "account": account})
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake)
    mod._captured = calls
    return mod


def test_mcp_replace_text(server):
    asyncio.run(server.docs_replace_text("d1", "a", "b", match_case=False, account="2"))
    c = server._captured[0]
    assert c["wrapper"] == server.DOCS_WRAPPER and c["account"] == "2"
    assert c["args"] == ["replace", "--doc-id", "d1", "--find", "a", "--replace", "b", "--no-match-case"]
    asyncio.run(server.docs_replace_text("d1", "a", "b"))
    assert server._captured[1]["args"][-1] == "--match-case"


def test_mcp_insert_text(server):
    asyncio.run(server.docs_insert_text("d1", "t", index=4))
    assert server._captured[0]["args"] == ["insert", "--doc-id", "d1", "--text", "t", "--index", "4"]
    asyncio.run(server.docs_insert_text("d1", "t", after_heading="H"))
    assert server._captured[1]["args"][-2:] == ["--after-heading", "H"]
