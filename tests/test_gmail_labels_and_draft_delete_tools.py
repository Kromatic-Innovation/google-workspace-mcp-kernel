#!/usr/bin/env python3
"""Hermetic tests for draft delete and label management tools (issue #87)."""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from gmail_fakes import FakeApi, load_server, load_server_with_disabled, load_wrapper  # noqa: E402

LABELS = {
    "labels": [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "UNREAD", "name": "UNREAD", "type": "system"},
        {"id": "STARRED", "name": "STARRED", "type": "system"},
        {"id": "Label_7", "name": "Clients/Acme", "type": "user"},
    ]
}


def _api():
    def modify(_params, payload):
        return {"id": "m-1", "labelIds": sorted(set(["INBOX", "UNREAD"]) - set(payload["removeLabelIds"])
                                               | set(payload["addLabelIds"]))}

    return FakeApi({("GET", "/labels"): LABELS, ("POST", "/messages/m-1/modify"): modify})


def _run_main(mod, monkeypatch, capsys, argv):
    monkeypatch.setattr(sys, "argv", ["gmail_wrapper.py", *argv])
    rc = mod.main()
    return rc, json.loads(capsys.readouterr().out)


def test_modify_labels_one_call_with_both_lists(monkeypatch):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    out = mod.modify_labels("m-1", add=["clients/acme"], remove=["INBOX", "unread"])
    posts = api.calls_to("POST", "/messages/m-1/modify")
    assert len(posts) == 1
    assert posts[0]["payload"] == {"addLabelIds": ["Label_7"], "removeLabelIds": ["INBOX", "UNREAD"]}
    assert len(api.calls_to("GET", "/labels")) == 1
    assert out == {"id": "m-1", "labelIds": ["Label_7"]}


@pytest.mark.parametrize("label", ["INBOX", "UNREAD"])
def test_archive_and_mark_read_use_system_label_names(monkeypatch, capsys, label):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    rc, out = _run_main(mod, monkeypatch, capsys, ["label-modify", "--id", "m-1", f"--remove={label}"])
    assert rc == 0
    assert api.calls_to("POST", "/messages/m-1/modify")[0]["payload"] == {
        "addLabelIds": [], "removeLabelIds": [label],
    }
    assert label not in out["labelIds"]


def test_unknown_label_is_a_structured_error_not_a_noop(monkeypatch, capsys):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    rc, out = _run_main(mod, monkeypatch, capsys, ["label-modify", "--id", "m-1", "--add=NoSuchLabel"])
    # Counter-example from the issue: add=["NoSuchLabel"] must fail, not succeed.
    assert rc != 0
    assert "NoSuchLabel" in out["error"]
    assert api.calls_to("POST", "/messages/m-1/modify") == []


def test_unknown_label_mixed_with_known_changes_nothing(monkeypatch):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    with pytest.raises(RuntimeError, match="Ghost"):
        mod.modify_labels("m-1", add=["STARRED"], remove=["Ghost"])
    assert api.calls_to("POST", "/messages/m-1/modify") == []


def test_no_labels_at_all_is_an_error(monkeypatch):
    mod = load_wrapper()
    api = _api()
    monkeypatch.setattr(mod, "api_request", api)
    with pytest.raises(RuntimeError, match="at least one"):
        mod.modify_labels("m-1", add=[], remove=[])
    assert api.calls == []


def test_label_modify_parser_repeatable_and_dash_safe():
    mod = load_wrapper()
    args = mod.parser().parse_args(
        ["label-modify", "--id", "m-1", "--add=A", "--add=-dash", "--remove=INBOX"]
    )
    assert args.add == ["A", "-dash"] and args.remove == ["INBOX"]


def test_label_create_returns_id(monkeypatch, capsys):
    mod = load_wrapper()
    api = FakeApi({("POST", "/labels"): {"id": "Label_9", "name": "Follow up"}})
    monkeypatch.setattr(mod, "api_request", api)
    rc, out = _run_main(mod, monkeypatch, capsys, ["label-create", "--name", "Follow up"])
    assert rc == 0
    assert out["id"] == "Label_9"
    assert api.calls[0]["payload"]["name"] == "Follow up"


def test_draft_delete_via_cli(monkeypatch, capsys):
    mod = load_wrapper()
    api = FakeApi({("DELETE", "/drafts/r-5"): {}})
    monkeypatch.setattr(mod, "api_request", api)
    rc, out = _run_main(mod, monkeypatch, capsys, ["draft-delete", "--id", "r-5"])
    assert rc == 0
    assert out == {"id": "r-5", "deleted": True}


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

TOOLS = ["gmail_delete_draft", "gmail_create_label", "gmail_modify_labels"]


@pytest.fixture
def server(monkeypatch):
    pytest.importorskip("mcp")
    mod = load_server("_gwtest_mcp_labels")
    calls = []

    async def _fake_run_json(wrapper, args, account="1"):
        calls.append({"wrapper": wrapper, "args": list(args), "account": account})
        return {}

    monkeypatch.setattr(mod, "_run_json", _fake_run_json)
    mod._captured = calls
    return mod


def test_mcp_delete_draft(server):
    asyncio.run(server.gmail_delete_draft(draft_id="r-5", account="2"))
    call = server._captured[0]
    assert call["wrapper"] == server.GMAIL_WRAPPER
    assert call["args"] == ["draft-delete", "--id", "r-5"]
    assert call["account"] == "2"


def test_mcp_delete_draft_docstring_scopes_to_drafts():
    pytest.importorskip("mcp")
    doc = " ".join(load_server("_gwtest_mcp_labels_doc").gmail_delete_draft.__doc__.split())
    assert "drafts only" in doc
    assert "never" in doc and "sent or received mail" in doc


def test_mcp_create_label(server):
    asyncio.run(server.gmail_create_label(name="Follow up"))
    assert server._captured[0]["args"] == ["label-create", "--name", "Follow up"]


def test_mcp_modify_labels_both_lists(server):
    asyncio.run(server.gmail_modify_labels(message_id="m-1", add=["Clients/Acme"], remove=["INBOX", "UNREAD"]))
    assert server._captured[0]["args"] == [
        "label-modify", "--id", "m-1", "--add=Clients/Acme", "--remove=INBOX", "--remove=UNREAD",
    ]


def test_mcp_modify_labels_defaults_empty(server):
    asyncio.run(server.gmail_modify_labels(message_id="m-1", remove=["INBOX"]))
    assert server._captured[0]["args"] == ["label-modify", "--id", "m-1", "--remove=INBOX"]


@pytest.mark.parametrize("tool", TOOLS)
def test_tools_gated_by_tool_enabled(tmp_path_factory, tool):
    pytest.importorskip("mcp")
    on = load_server_with_disabled(tmp_path_factory.mktemp("on"), [], f"_gwtest_lon_{tool}")
    assert hasattr(on, tool)
    off = load_server_with_disabled(tmp_path_factory.mktemp("off"), [tool], f"_gwtest_loff_{tool}")
    assert not hasattr(off, tool)
