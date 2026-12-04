#!/usr/bin/env python3
"""Hermetic tests for Sheets insert/delete dimension and write(expand_grid) (#90).

`sheets_request` is monkeypatched; no network, no `op`.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os

import pytest

from google_workspace_mcp_kernel import google_sheets_wrapper as sh

TABS = {
    "sheets": [
        {"properties": {"sheetId": 0, "title": "Data", "index": 0,
                        "gridProperties": {"rowCount": 100, "columnCount": 28}}},
        {"properties": {"sheetId": 77, "title": "Read me", "index": 1,
                        "gridProperties": {"rowCount": 10, "columnCount": 5}}},
    ]
}


@pytest.fixture
def calls(monkeypatch):
    log: list[dict] = []

    def fake(method, url, params=None, payload=None):
        log.append({"method": method, "url": url, "params": params, "payload": payload})
        if method == "GET":
            return TABS
        if url.endswith(":batchUpdate"):
            return {"replies": [{} for _ in payload["requests"]]}
        return {"updatedRange": "x", "updatedRows": 1, "updatedColumns": 1, "updatedCells": 1}

    monkeypatch.setattr(sh, "sheets_request", fake)
    return log


def _batches(calls):
    return [c["payload"]["requests"] for c in calls if c["url"].endswith(":batchUpdate")]


# --- col_to_index ----------------------------------------------------------

@pytest.mark.parametrize("letters,idx", [("A", 0), ("Z", 25), ("AA", 26), ("AC", 28), ("ac", 28), ("AZ", 51), ("BA", 52)])
def test_col_to_index(letters, idx):
    assert sh.col_to_index(letters) == idx


def test_col_to_index_rejects_garbage():
    with pytest.raises(ValueError):
        sh.col_to_index("A1")


# --- batch_update ----------------------------------------------------------

def test_batch_update_posts_and_returns_replies(calls):
    reqs = [{"x": 1}]
    assert sh.batch_update("SID", reqs) == [{}]
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == f"{sh.SHEETS_API}/SID:batchUpdate"
    assert calls[0]["payload"] == {"requests": reqs}


# --- tab resolution --------------------------------------------------------

def test_resolve_by_name_and_numeric_id(calls):
    assert sh.resolve_sheet("S", "Read me")["sheetId"] == 77
    assert sh.resolve_sheet("S", "77")["title"] == "Read me"


def test_unknown_tab_lists_available_tabs(calls):
    with pytest.raises(ValueError) as ei:
        sh.resolve_sheet("S", "Nope")
    msg = str(ei.value)
    assert "Nope" in msg and "'Data'" in msg and "'Read me'" in msg


def test_unknown_tab_surfaces_as_structured_error(calls, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["w", "insert-dimension", "--spreadsheet-id", "S",
                                     "--sheet", "Nope", "--dimension", "ROWS", "--start-index", "0"])
    with pytest.raises(SystemExit) as ei:
        sh.main()
    assert ei.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert "Data" in out["error"] and "Read me" in out["error"]
    assert [c for c in calls if c["method"] != "GET"] == []


# --- insert / delete -------------------------------------------------------

def _ns(**kw):
    return argparse.Namespace(spreadsheet_id="S", **kw)


def test_insert_dimension_body(calls):
    sh.cmd_insert_dimension(_ns(sheet="Data", dimension="COLUMNS", start_index=28, count=2,
                                inherit_from_before=True))
    assert _batches(calls) == [[{"insertDimension": {
        "range": {"sheetId": 0, "dimension": "COLUMNS", "startIndex": 28, "endIndex": 30},
        "inheritFromBefore": True}}]]


def test_insert_dimension_default_count_and_no_inherit(calls):
    sh.cmd_insert_dimension(_ns(sheet="Read me", dimension="rows", start_index=3, count=1,
                                inherit_from_before=False))
    req = _batches(calls)[0][0]["insertDimension"]
    assert req["range"] == {"sheetId": 77, "dimension": "ROWS", "startIndex": 3, "endIndex": 4}
    assert req["inheritFromBefore"] is False


def test_delete_dimension_half_open(calls):
    sh.cmd_delete_dimension(_ns(sheet="Data", dimension="ROWS", start_index=2, end_index=5))
    assert _batches(calls) == [[{"deleteDimension": {
        "range": {"sheetId": 0, "dimension": "ROWS", "startIndex": 2, "endIndex": 5}}}]]


@pytest.mark.parametrize("start,end", [(5, 5), (5, 2), (-1, 2)])
def test_delete_dimension_rejects_bad_range(calls, start, end):
    with pytest.raises(ValueError):
        sh.cmd_delete_dimension(_ns(sheet="Data", dimension="ROWS", start_index=start, end_index=end))


def test_bad_dimension_rejected(calls):
    with pytest.raises(ValueError):
        sh.cmd_insert_dimension(_ns(sheet="Data", dimension="CELLS", start_index=0, count=1,
                                    inherit_from_before=True))


# --- write expand_grid -----------------------------------------------------

def _write(rng, data, expand):
    return argparse.Namespace(spreadsheet_id="S", range=rng, data=json.dumps(data),
                              input_option="USER_ENTERED", expand_grid=expand)


def test_expand_grid_ac1_appends_exactly_one_column(calls):
    sh.cmd_write(_write("Data!AC1", [["x"]], True))
    assert _batches(calls) == [[{"appendDimension": {"sheetId": 0, "dimension": "COLUMNS", "length": 1}}]]
    # the append happens BEFORE the values write
    methods = [(c["method"], c["url"].endswith(":batchUpdate")) for c in calls]
    assert methods.index(("POST", True)) < methods.index(("PUT", False))


def test_expand_grid_ad1_appends_two_columns(calls):
    sh.cmd_write(_write("Data!AD1", [["x"]], True))
    assert _batches(calls) == [[{"appendDimension": {"sheetId": 0, "dimension": "COLUMNS", "length": 2}}]]


def test_expand_grid_inside_grid_appends_nothing(calls):
    sh.cmd_write(_write("Data!AB1", [["x"]], True))  # AB = index 27, last column of 28
    assert _batches(calls) == []


def test_expand_grid_uses_data_extent_and_rows(calls):
    sh.cmd_write(_write("'Read me'!E9", [["a", "b"], ["c", "d"], ["e", "f"]], True))
    assert _batches(calls) == [[
        {"appendDimension": {"sheetId": 77, "dimension": "ROWS", "length": 1}},
        {"appendDimension": {"sheetId": 77, "dimension": "COLUMNS", "length": 1}},
    ]]


def test_expand_grid_explicit_end_of_range(calls):
    sh.cmd_write(_write("Data!A1:AD1", [["x"]], True))
    assert _batches(calls)[0][0]["appendDimension"]["length"] == 2


def test_expand_grid_false_never_touches_grid(calls):
    sh.cmd_write(_write("Data!AD1", [["x"]], False))
    assert [c["method"] for c in calls] == ["PUT"]


# --- MCP tools -------------------------------------------------------------

pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)),
                           "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_sheets_structure", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list = []

    async def fake_run_json(wrapper, args, account="1"):
        seen.append((wrapper.name, args, account))
        return {}

    monkeypatch.setattr(mod, "_run_json", fake_run_json)
    mod.seen = seen
    return mod


def test_mcp_insert_dimension_args(server):
    asyncio.run(server.sheets_insert_dimension("S", "Data", "COLUMNS", 28, count=2, inherit_from_before=False))
    name, args, _ = server.seen[0]
    assert name == "google_sheets_wrapper.py"
    assert args == ["insert-dimension", "--spreadsheet-id=S", "--sheet=Data", "--dimension=COLUMNS", "--start-index=28", "--count=2", "--no-inherit-from-before"]


def test_mcp_delete_dimension_args(server):
    asyncio.run(server.sheets_delete_dimension("S", "Data", "ROWS", 2, 5))
    assert server.seen[0][1] == ["delete-dimension", "--spreadsheet-id=S", "--sheet=Data",
                                 "--dimension=ROWS", "--start-index=2", "--end-index=5"]


def test_mcp_write_expand_grid_flag(server):
    asyncio.run(server.sheets_write("S", "Data!AC1", "[[1]]", expand_grid=True))
    assert "--expand-grid" in server.seen[0][1]
    asyncio.run(server.sheets_write("S", "Data!AC1", "[[1]]"))
    assert "--expand-grid" not in server.seen[1][1]


def test_cli_dimension_is_case_insensitive(monkeypatch):
    """An MCP caller passing ``columns`` must not hit an argparse usage error."""
    import sys as _sys

    from google_workspace_mcp_kernel import google_sheets_wrapper as _sw

    seen = {}
    monkeypatch.setattr(_sw, "cmd_insert_dimension", lambda a: seen.setdefault("dim", a.dimension))
    monkeypatch.setattr(
        _sys, "argv",
        ["x", "insert-dimension", "--spreadsheet-id=S", "--sheet=T",
         "--dimension=columns", "--start-index=0"],
    )
    try:
        _sw.main()
    except SystemExit:
        pass
    assert seen["dim"] == "COLUMNS"


def test_expand_grid_bare_tab_name_is_the_tab_not_a_cell(calls):
    """Sentry review on #107: a bare tab name ("Data") is a valid Sheets range
    meaning the whole tab from A1. It must not be parsed as column DATA."""
    sh.cmd_write(_write("Data", [["a", "b"]], True))
    assert _batches(calls) == []  # A1:B1 fits inside the 100x28 grid


def test_expand_grid_bare_tab_name_grows_from_a1(calls):
    sh.cmd_write(_write("Read me", [["a"] * 7], True))  # 7 cols vs 5
    assert _batches(calls) == [[{"appendDimension": {"sheetId": 77, "dimension": "COLUMNS", "length": 2}}]]


def test_expand_grid_bare_cell_uses_first_tab(calls):
    sh.cmd_write(_write("AC1", [["x"]], True))
    assert _batches(calls) == [[{"appendDimension": {"sheetId": 0, "dimension": "COLUMNS", "length": 1}}]]


def test_expand_grid_unknown_bare_word_is_refused_not_grown(calls):
    """A word that is neither a tab nor a sane cell (column past ZZZ) errors
    before any batchUpdate instead of asking for millions of columns."""
    with pytest.raises(ValueError, match="maximum"):
        sh.cmd_write(_write("Sheet1", [["x"]], True))
    assert _batches(calls) == []


def test_expand_grid_quoted_bare_tab_writes_from_a1(calls):
    sh.cmd_write(_write("'Read me'", [["a"] * 7], True))  # 7 cols vs 5
    assert _batches(calls) == [[{"appendDimension": {"sheetId": 77, "dimension": "COLUMNS", "length": 2}}]]
