#!/usr/bin/env python3
"""Hermetic tests for Sheets formatting, sizing and freezing (#91).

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
        log.append({"method": method, "url": url, "payload": payload})
        if method == "GET":
            return TABS
        return {"replies": [{} for _ in payload["requests"]]}

    monkeypatch.setattr(sh, "sheets_request", fake)
    return log


def _request(calls):
    posts = [c for c in calls if c["url"].endswith(":batchUpdate")]
    assert len(posts) == 1
    reqs = posts[0]["payload"]["requests"]
    assert len(reqs) == 1
    return reqs[0]


def _fmt(rng, **kw):
    base = dict(bold=None, italic=None, text_color=None, background_color=None,
                number_format=None, wrap=None, horizontal_alignment=None)
    base.update(kw)
    return argparse.Namespace(spreadsheet_id="S", range=rng, **base)


# --- hex_to_rgb ------------------------------------------------------------

def test_hex_to_rgb_floats():
    assert sh.hex_to_rgb("#FF0000") == {"red": 1.0, "green": 0.0, "blue": 0.0}
    c = sh.hex_to_rgb("#336699")
    assert c == {"red": 0x33 / 255, "green": 0x66 / 255, "blue": 0x99 / 255}
    assert sh.hex_to_rgb("#ffffff") == {"red": 1.0, "green": 1.0, "blue": 1.0}


@pytest.mark.parametrize("bad", ["FF0000", "#FFF", "#GG0000", "#FF00000", "red", "", None])
def test_hex_to_rgb_invalid(bad):
    with pytest.raises(ValueError):
        sh.hex_to_rgb(bad)


def test_invalid_hex_sends_nothing(calls):
    with pytest.raises(ValueError):
        sh.cmd_format_range(_fmt("Data!A1", text_color="nope"))
    assert [c for c in calls if c["method"] == "POST"] == []


# --- a1_to_grid_range ------------------------------------------------------

@pytest.mark.parametrize("a1,expected", [
    ("Data!A1", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 1}),
    ("Data!A1:B2", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}),
    ("'Read me'!A1:B2", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}),
    ("'Bob''s tab'!C3:AC4", {"sheetId": 5, "startRowIndex": 2, "endRowIndex": 4, "startColumnIndex": 2, "endColumnIndex": 29}),
    ("A1:B2", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}),
    ("Data!A:A", {"sheetId": 5, "startColumnIndex": 0, "endColumnIndex": 1}),
    ("Data!1:2", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 2}),
    ("Data!A1:B", {"sheetId": 5, "startRowIndex": 0, "startColumnIndex": 0, "endColumnIndex": 2}),
    ("Data!$A$1:$B$2", {"sheetId": 5, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}),
])
def test_a1_to_grid_range(a1, expected):
    assert sh.a1_to_grid_range(a1, 5) == expected


def test_split_a1_quoted_names():
    assert sh.split_a1("'Read me'!A1:B2") == ("Read me", "A1:B2")
    assert sh.split_a1("'Bob''s tab'!A1") == ("Bob's tab", "A1")
    assert sh.split_a1("'Wow!'!A1") == ("Wow!", "A1")
    assert sh.split_a1("Data!A1") == ("Data", "A1")
    assert sh.split_a1("A1") == (None, "A1")


@pytest.mark.parametrize("bad", ["Data!A1:B2:C3", "Data!", "Data!!!", "'x'A1"])
def test_a1_invalid(bad):
    with pytest.raises(ValueError):
        sh.a1_to_grid_range(bad, 0)


# --- format_range ----------------------------------------------------------

def test_bold_only_fields_mask_is_exactly_bold(calls):
    sh.cmd_format_range(_fmt("Data!A1:C1", bold=True))
    rc = _request(calls)["repeatCell"]
    assert rc["fields"] == "userEnteredFormat.textFormat.bold"
    assert rc["cell"] == {"userEnteredFormat": {"textFormat": {"bold": True}}}
    assert rc["range"] == {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 1,
                           "startColumnIndex": 0, "endColumnIndex": 3}


def test_quoted_tab_resolves_to_its_sheet_id(calls):
    sh.cmd_format_range(_fmt("'Read me'!A1:B2", italic=False))
    rc = _request(calls)["repeatCell"]
    assert rc["range"]["sheetId"] == 77
    assert rc["fields"] == "userEnteredFormat.textFormat.italic"
    assert rc["cell"]["userEnteredFormat"]["textFormat"] == {"italic": False}


def test_all_params(calls):
    sh.cmd_format_range(_fmt("Data!A1", bold=True, italic=True, text_color="#FF0000",
                             background_color="#00FF00", number_format="#,##0.00",
                             wrap=True, horizontal_alignment="center"))
    rc = _request(calls)["repeatCell"]
    assert rc["fields"].split(",") == [
        "userEnteredFormat.textFormat.bold",
        "userEnteredFormat.textFormat.italic",
        "userEnteredFormat.textFormat.foregroundColor",
        "userEnteredFormat.backgroundColor",
        "userEnteredFormat.numberFormat",
        "userEnteredFormat.wrapStrategy",
        "userEnteredFormat.horizontalAlignment",
    ]
    assert rc["cell"]["userEnteredFormat"] == {
        "textFormat": {"bold": True, "italic": True,
                       "foregroundColor": {"red": 1.0, "green": 0.0, "blue": 0.0}},
        "backgroundColor": {"red": 0.0, "green": 1.0, "blue": 0.0},
        "numberFormat": {"type": "NUMBER", "pattern": "#,##0.00"},
        "wrapStrategy": "WRAP",
        "horizontalAlignment": "CENTER",
    }


def test_only_background_does_not_touch_text_format(calls):
    sh.cmd_format_range(_fmt("Data!A1", background_color="#FFFF00"))
    rc = _request(calls)["repeatCell"]
    assert rc["fields"] == "userEnteredFormat.backgroundColor"
    assert "textFormat" not in rc["cell"]["userEnteredFormat"]


def test_wrap_false_and_bad_alignment_and_empty(calls):
    sh.cmd_format_range(_fmt("Data!A1", wrap=False))
    assert _request(calls)["repeatCell"]["cell"]["userEnteredFormat"]["wrapStrategy"] == "OVERFLOW_CELL"
    with pytest.raises(ValueError):
        sh.cmd_format_range(_fmt("Data!A1", horizontal_alignment="JUSTIFY"))
    with pytest.raises(ValueError):
        sh.cmd_format_range(_fmt("Data!A1"))


def test_range_without_tab_uses_first_tab(calls):
    sh.cmd_format_range(_fmt("A1", bold=True))
    assert _request(calls)["repeatCell"]["range"]["sheetId"] == 0


def test_unknown_tab_lists_tabs(calls):
    with pytest.raises(ValueError, match="Available tabs: 'Data', 'Read me'"):
        sh.cmd_format_range(_fmt("Nope!A1", bold=True))


# --- set_dimension_size ----------------------------------------------------

def test_set_dimension_size_body(calls):
    sh.cmd_set_dimension_size(argparse.Namespace(
        spreadsheet_id="S", sheet="Read me", dimension="COLUMNS",
        start_index=0, end_index=3, pixel_size=240))
    assert _request(calls) == {"updateDimensionProperties": {
        "range": {"sheetId": 77, "dimension": "COLUMNS", "startIndex": 0, "endIndex": 3},
        "properties": {"pixelSize": 240},
        "fields": "pixelSize"}}


@pytest.mark.parametrize("s,e,px", [(2, 2, 10), (-1, 2, 10), (0, 1, 0)])
def test_set_dimension_size_validates(calls, s, e, px):
    with pytest.raises(ValueError):
        sh.cmd_set_dimension_size(argparse.Namespace(
            spreadsheet_id="S", sheet="Data", dimension="ROWS",
            start_index=s, end_index=e, pixel_size=px))


# --- freeze ----------------------------------------------------------------

def _freeze(**kw):
    return argparse.Namespace(spreadsheet_id="S", sheet="Data", rows=None, columns=None, **kw)


def test_freeze_rows_only(calls):
    ns = _freeze()
    ns.rows = 1
    sh.cmd_freeze(ns)
    assert _request(calls) == {"updateSheetProperties": {
        "properties": {"sheetId": 0, "gridProperties": {"frozenRowCount": 1}},
        "fields": "gridProperties.frozenRowCount"}}


def test_freeze_columns_only(calls):
    ns = _freeze()
    ns.columns = 2
    sh.cmd_freeze(ns)
    assert _request(calls)["updateSheetProperties"]["fields"] == "gridProperties.frozenColumnCount"


def test_freeze_both_and_zero_unfreezes(calls):
    ns = _freeze()
    ns.rows, ns.columns = 0, 3
    sh.cmd_freeze(ns)
    u = _request(calls)["updateSheetProperties"]
    assert u["properties"]["gridProperties"] == {"frozenRowCount": 0, "frozenColumnCount": 3}
    assert u["fields"] == "gridProperties.frozenRowCount,gridProperties.frozenColumnCount"


def test_freeze_requires_something(calls):
    with pytest.raises(ValueError):
        sh.cmd_freeze(_freeze())


# --- CLI + MCP -------------------------------------------------------------

def test_cli_format_range_end_to_end(calls, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["w", "format-range", "--spreadsheet-id", "S",
                                     "--range", "'Read me'!A1:B2", "--bold", "true"])
    sh.main()
    out = json.loads(capsys.readouterr().out)
    assert out["fields"] == "userEnteredFormat.textFormat.bold"
    assert _request(calls)["repeatCell"]["range"]["sheetId"] == 77


def test_cli_invalid_hex_is_structured_error(calls, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["w", "format-range", "--spreadsheet-id", "S",
                                     "--range", "Data!A1", "--text-color", "red"])
    with pytest.raises(SystemExit) as ei:
        sh.main()
    assert ei.value.code == 1
    assert "#RRGGBB" in json.loads(capsys.readouterr().out)["error"]


pytest.importorskip("mcp")

import google_workspace_mcp_kernel  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__)),
                           "mcp_server.py")


@pytest.fixture
def server(monkeypatch):
    spec = importlib.util.spec_from_file_location("_gwmcp_server_sheets_fmt", SERVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list = []

    async def fake_run_json(wrapper, args, account="1"):
        seen.append(args)
        return {}

    monkeypatch.setattr(mod, "_run_json", fake_run_json)
    mod.seen = seen
    return mod


def test_mcp_format_range_passes_only_given_params(server):
    asyncio.run(server.sheets_format_range("S", "Data!A1", bold=True))
    assert server.seen[0] == ["format-range", "--spreadsheet-id=S", "--range=Data!A1", "--bold=true"]
    asyncio.run(server.sheets_format_range("S", "Data!A1", wrap=False, horizontal_alignment="right",
                                           background_color="#FFFFFF"))
    assert server.seen[1] == ["format-range", "--spreadsheet-id=S", "--range=Data!A1",
                              "--background-color=#FFFFFF", "--wrap=false",
                              "--horizontal-alignment=RIGHT"]


def test_mcp_size_and_freeze_args(server):
    asyncio.run(server.sheets_set_dimension_size("S", "Data", "COLUMNS", 0, 2, 200))
    assert server.seen[0] == ["set-dimension-size", "--spreadsheet-id=S", "--sheet=Data",
                              "--dimension=COLUMNS", "--start-index=0", "--end-index=2",
                              "--pixel-size=200"]
    asyncio.run(server.sheets_freeze("S", "Data", rows=1))
    assert server.seen[1] == ["freeze", "--spreadsheet-id=S", "--sheet=Data", "--rows=1"]
    asyncio.run(server.sheets_freeze("S", "Data", columns=0))
    assert server.seen[2] == ["freeze", "--spreadsheet-id=S", "--sheet=Data", "--columns=0"]


def test_format_bare_tab_name_formats_the_whole_tab(calls):
    """A bare tab name is the whole tab (same bug the Sentry review found in
    write --expand-grid on PR #107): no row/column bounds, never column READ ME."""
    sh.cmd_format_range(_fmt("Read me", bold=True))
    req = [c for c in calls if c["url"].endswith(":batchUpdate")][0]["payload"]["requests"][0]
    assert req["repeatCell"]["range"] == {"sheetId": 77}


def test_format_bare_cell_uses_first_tab(calls):
    sh.cmd_format_range(_fmt("B2", bold=True))
    req = [c for c in calls if c["url"].endswith(":batchUpdate")][0]["payload"]["requests"][0]
    assert req["repeatCell"]["range"] == {
        "sheetId": 0, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 2,
    }


def test_mcp_dash_prefixed_tab_survives_argparse():
    ns_argv = ["freeze", "--spreadsheet-id=S", "--sheet=-draft", "--rows=1"]
    import sys as _sys

    seen = {}
    orig = sh.cmd_freeze
    try:
        sh.cmd_freeze = lambda a: seen.setdefault("sheet", a.sheet)
        old = _sys.argv
        _sys.argv = ["w", *ns_argv]
        try:
            sh.main()
        except SystemExit:
            pass
        finally:
            _sys.argv = old
    finally:
        sh.cmd_freeze = orig
    assert seen["sheet"] == "-draft"


def test_quoted_bare_tab_name_is_the_whole_tab(calls):
    """Sentry review on #111: "'Read me'" with no "!" is the whole tab, not an error."""
    assert sh.split_a1("'Read me'") == ("Read me", "")
    sh.cmd_format_range(_fmt("'Read me'", italic=True))
    req = [c for c in calls if c["url"].endswith(":batchUpdate")][0]["payload"]["requests"][0]
    assert req["repeatCell"]["range"] == {"sheetId": 77}


def test_set_dimension_size_cli_dimension_is_case_insensitive():
    """Sentry review on #111: "columns" must parse like insert/delete-dimension."""
    import sys as _sys

    seen = {}
    orig, old = sh.cmd_set_dimension_size, _sys.argv
    sh.cmd_set_dimension_size = lambda a: seen.setdefault("dim", a.dimension)
    _sys.argv = ["w", "set-dimension-size", "--spreadsheet-id=S", "--sheet=Data",
                 "--dimension=columns", "--start-index=0", "--end-index=1", "--pixel-size=120"]
    try:
        sh.main()
    except SystemExit:
        pass
    finally:
        sh.cmd_set_dimension_size, _sys.argv = orig, old
    assert seen["dim"] == "COLUMNS"
