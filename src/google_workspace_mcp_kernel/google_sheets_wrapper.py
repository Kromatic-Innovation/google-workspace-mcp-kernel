#!/usr/bin/env python3
"""General-purpose Google Sheets wrapper.

Capabilities:
  create         — Create a new spreadsheet
  read           — Read a range of cells
  write          — Write data to a range
  append         — Append rows to a sheet tab
  list-sheets    — List all sheet tabs in a spreadsheet
  add-sheet      — Add a new sheet tab
  insert-dimension — Insert rows or columns at an index
  delete-dimension — Delete a half-open range of rows or columns
  format-range   — Bold/italic/colors/number format/wrap/alignment on a range
  set-dimension-size — Column width or row height in pixels
  freeze         — Frozen rows and/or columns
  (write --expand-grid grows the grid when a write ends past its edge)

Uses the same Google OAuth credentials as gmail/calendar wrappers.
Secrets loaded from 1Password.

Examples:
  python3 scripts/google_sheets_wrapper.py create --title "Weekly Report"
  python3 scripts/google_sheets_wrapper.py read --spreadsheet-id <ID> --range "Sheet1!A1:C10"
  python3 scripts/google_sheets_wrapper.py write --spreadsheet-id <ID> --range "Sheet1!A1" --data '[["Name","Score"],["Alice",95]]'
  python3 scripts/google_sheets_wrapper.py append --spreadsheet-id <ID> --sheet "Sheet1" --data '[["Bob",88]]'
  python3 scripts/google_sheets_wrapper.py list-sheets --spreadsheet-id <ID>
  python3 scripts/google_sheets_wrapper.py add-sheet --spreadsheet-id <ID> --title "Q2 Data"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_sheets_wrapper`.
    from .op_subprocess import (
        OpItemReadError,  # noqa: F401  (re-exported: callers may catch it)
    )
    from .op_subprocess import run_op as _op_run  # noqa: F401  (resolved via globals() by _google_oauth)
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from op_subprocess import (
        OpItemReadError,  # noqa: F401  (re-exported: callers may catch it)
    )
    from op_subprocess import run_op as _op_run  # noqa: F401  (resolved via globals() by _google_oauth)

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_sheets_wrapper`.
    from .google_auth_errors import structured_error
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error

try:
    # Package-qualified import when installed/imported as a package module.
    from . import _google_oauth
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    import _google_oauth

OP_VAULT = _google_oauth.OP_VAULT
OP_CLIENT_ITEM = _google_oauth.OP_CLIENT_ITEM
OP_CREDS_ITEMS = _google_oauth.OP_CREDS_ITEMS
TOKEN_URL = _google_oauth.TOKEN_URL
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


# Shared OAuth / token-cache / 1Password logic lives in _google_oauth.py (issue #71);
# it resolves the names above/below from this module's globals at call time, so
# monkeypatching a wrapper attribute still takes effect.
log = _google_oauth.make_log("google-sheets-wrapper")
_normalize_label = _google_oauth.normalize_label
_field = _google_oauth.field
_op_item_fields = _google_oauth.make_op_item_fields(globals(), "_op_run")
_token_cache_path, _read_cached_token, _write_cached_token = _google_oauth.make_token_cache(globals())
_load_creds_from_op = _google_oauth.make_load_creds_from_op(globals())
load_creds = _google_oauth.make_load_creds(globals())
refresh_access_token = _google_oauth.make_refresh_access_token(globals())
get_access_token = _google_oauth.make_get_access_token(globals())


# ---------------------------------------------------------------------------
# Credential loading (shared pattern with other wrappers)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Google Sheets API helpers
# ---------------------------------------------------------------------------


def sheets_request(
    method: str,
    url: str,
    params: dict | None = None,
    payload: dict | None = None,
) -> dict | list:
    """Make an authenticated request to the Sheets API."""
    token = get_access_token()
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode()
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        if e.code == 403:
            if "missing_scope" in err_body.lower():
                log(
                    f"Sheets API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://www.googleapis.com/auth/spreadsheets"
                )
            else:
                log(
                    f"Sheets API returned 403 (permission denied) for account {_active_account}. "
                    "The spreadsheet may not be shared with this Google account."
                )
        raise RuntimeError(
            f"Sheets API error ({e.code}) [account {_active_account}]: {err_body}"
        )


def batch_update(spreadsheet_id: str, requests: list[dict]) -> list[dict]:
    """POST ``requests`` to ``spreadsheets/<id>:batchUpdate``; return ``replies``."""
    result = sheets_request(
        "POST",
        f"{SHEETS_API}/{spreadsheet_id}:batchUpdate",
        payload={"requests": requests},
    )
    return result.get("replies", []) if isinstance(result, dict) else []


def col_to_index(letters: str) -> int:
    """Column letters to a 0-based index (``A``=0, ``Z``=25, ``AA``=26, ``AC``=28)."""
    letters = letters.strip().upper()
    if not letters.isalpha() or not letters.isascii():
        raise ValueError(f"Invalid column letters: {letters!r}")
    index = 0
    for ch in letters:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1


def split_a1(a1: str) -> tuple[str | None, str]:
    """Split ``Tab!A1:B2`` / ``'Read me'!A1`` into ``(tab_or_None, cell_part)``.

    A quoted tab name may contain spaces, ``!`` and doubled ``''`` quotes.
    """
    a1 = a1.strip()
    if a1.startswith("'"):
        i = 1
        name = []
        while i < len(a1):
            if a1[i] == "'":
                if a1[i + 1 : i + 2] == "'":
                    name.append("'")
                    i += 2
                    continue
                break
            name.append(a1[i])
            i += 1
        else:
            raise ValueError(f"Unterminated quoted tab name in range: {a1!r}")
        rest = a1[i + 1 :]
        if not rest.strip():
            return "".join(name), ""  # a quoted bare tab name: the whole tab
        if not rest.startswith("!"):
            raise ValueError(f"Expected '!' after quoted tab name in range: {a1!r}")
        return "".join(name), rest[1:]
    if "!" in a1:
        tab, cells = a1.split("!", 1)
        return tab, cells
    return None, a1


# Sheets caps a grid at 18,278 columns (A..ZZZ), so ZZZ is the last valid index.
MAX_COLUMN_INDEX = 18277

_CELL_RE = re.compile(r"^\$?([A-Za-z]*)\$?(\d*)$")


def _parse_cell(ref: str) -> tuple[int | None, int | None]:
    """``AC12`` -> (28, 11); ``AC`` -> (28, None); ``12`` -> (None, 11). 0-based."""
    m = _CELL_RE.match(ref.strip())
    if not m or not (m.group(1) or m.group(2)):
        raise ValueError(f"Invalid A1 cell reference: {ref!r}")
    col = col_to_index(m.group(1)) if m.group(1) else None
    if col is not None and col > MAX_COLUMN_INDEX:
        raise ValueError(
            f"Invalid A1 cell reference: {ref!r} (column is past the Sheets maximum, ZZZ)"
        )
    row = int(m.group(2)) - 1 if m.group(2) else None
    if row is not None and row < 0:
        raise ValueError(f"Invalid A1 cell reference: {ref!r}")
    return col, row


def list_tabs(spreadsheet_id: str) -> list[dict]:
    """Return each tab's ``properties`` (sheetId, title, index, gridProperties)."""
    result = sheets_request(
        "GET", f"{SHEETS_API}/{spreadsheet_id}", params={"fields": "sheets.properties"}
    )
    return [s.get("properties", {}) for s in result.get("sheets", [])]


def resolve_sheet(spreadsheet_id: str, sheet: str | int | None) -> dict:
    """Resolve a tab name (or numeric sheetId) to the tab's ``properties``.

    ``None`` means the first tab. An unknown tab raises ``ValueError`` listing
    the available tab names. A title match wins over a numeric sheetId match.
    """
    tabs = list_tabs(spreadsheet_id)
    if sheet is None:
        if tabs:
            return tabs[0]
    else:
        for props in tabs:
            if props.get("title") == str(sheet):
                return props
        if str(sheet).strip().isdigit():
            for props in tabs:
                if props.get("sheetId") == int(str(sheet).strip()):
                    return props
    available = ", ".join(repr(p.get("title")) for p in tabs) or "(none)"
    raise ValueError(
        f"Tab {sheet!r} not found in spreadsheet {spreadsheet_id}. "
        f"Available tabs: {available}"
    )


def resolve_range_target(spreadsheet_id: str, a1: str) -> tuple[dict, str | None]:
    """Resolve an A1 range to ``(tab properties, cell part or None)``.

    A range with no ``!`` may be a bare tab name (``Data`` means "all of the
    Data tab", exactly as the Sheets API reads it) or a cell reference on the
    first tab (``AC1``). An exact tab-title match is treated as the tab and
    returns ``None`` for the cell part, so a name such as ``Sheet1`` is never
    parsed as column SHEET.
    """
    tab, cells = split_a1(a1)
    if tab is not None:
        return resolve_sheet(spreadsheet_id, tab), (cells if cells.strip() else None)
    tabs = list_tabs(spreadsheet_id)
    for props in tabs:
        if props.get("title") == cells.strip():
            return props, None
    if not tabs:
        raise ValueError(f"Spreadsheet {spreadsheet_id} has no tabs")
    return tabs[0], cells


def resolve_write_target(spreadsheet_id: str, a1: str) -> tuple[dict, str]:
    """Like ``resolve_range_target``; a bare tab name writes from ``A1``."""
    props, cells = resolve_range_target(spreadsheet_id, a1)
    return props, "A1" if cells is None else cells


def _check_dimension(dimension: str) -> str:
    dim = str(dimension).upper()
    if dim not in ("ROWS", "COLUMNS"):
        raise ValueError(f"dimension must be ROWS or COLUMNS, got {dimension!r}")
    return dim


def build_insert_dimension(
    sheet_id: int, dimension: str, start_index: int, count: int, inherit_from_before: bool
) -> dict:
    if start_index < 0:
        raise ValueError("start_index must be >= 0")
    if count < 1:
        raise ValueError("count must be >= 1")
    return {
        "insertDimension": {
            "range": {
                "sheetId": sheet_id,
                "dimension": _check_dimension(dimension),
                "startIndex": start_index,
                "endIndex": start_index + count,
            },
            "inheritFromBefore": inherit_from_before,
        }
    }


def build_delete_dimension(
    sheet_id: int, dimension: str, start_index: int, end_index: int
) -> dict:
    if start_index < 0 or end_index <= start_index:
        raise ValueError("Need 0 <= start_index < end_index (half-open range)")
    return {
        "deleteDimension": {
            "range": {
                "sheetId": sheet_id,
                "dimension": _check_dimension(dimension),
                "startIndex": start_index,
                "endIndex": end_index,
            }
        }
    }


def build_grow_requests(
    props: dict, a1_cells: str, data: list
) -> tuple[list[dict], dict]:
    """``appendDimension`` requests for exactly the rows/cols a write is missing."""
    parts = a1_cells.split(":")
    if len(parts) > 2:
        raise ValueError(f"Invalid A1 range: {a1_cells!r}")
    start_col, start_row = _parse_cell(parts[0])
    end_col, end_row = _parse_cell(parts[1]) if len(parts) == 2 else (None, None)
    n_rows = len(data)
    n_cols = max((len(r) for r in data if isinstance(r, list)), default=0)
    last_cols = [c for c in (end_col, (start_col or 0) + n_cols - 1 if start_col is not None else None) if c is not None]
    last_rows = [r for r in (end_row, (start_row or 0) + n_rows - 1 if start_row is not None else None) if r is not None]
    grid = props.get("gridProperties", {})
    sheet_id = props["sheetId"]
    requests: list[dict] = []
    appended = {"rows": 0, "columns": 0}
    if last_rows:
        missing = max(last_rows) + 1 - grid.get("rowCount", 0)
        if missing > 0:
            requests.append(
                {"appendDimension": {"sheetId": sheet_id, "dimension": "ROWS", "length": missing}}
            )
            appended["rows"] = missing
    if last_cols:
        missing = max(last_cols) + 1 - grid.get("columnCount", 0)
        if missing > 0:
            requests.append(
                {"appendDimension": {"sheetId": sheet_id, "dimension": "COLUMNS", "length": missing}}
            )
            appended["columns"] = missing
    return requests, appended


def hex_to_rgb(color: str) -> dict:
    """``#RRGGBB`` to a Sheets ``Color`` (0-1 floats). Invalid input raises ValueError."""
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color.strip()):
        raise ValueError(f"Invalid color {color!r}: expected #RRGGBB (e.g. #FF8800)")
    h = color.strip()[1:]
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return {"red": r, "green": g, "blue": b}


def a1_to_grid_range(a1: str, sheet_id: int) -> dict:
    """A1 range (optionally ``Tab!`` / ``'Read me'!`` prefixed) to a ``GridRange``.

    The tab prefix is ignored here (the caller resolves it to ``sheet_id``).
    Indexes are 0-based, end indexes exclusive; an open side (``A:A``, ``1:2``,
    ``A1:B``) omits that bound, which Sheets reads as unbounded.
    """
    _tab, cells = split_a1(a1)
    parts = cells.split(":")
    if len(parts) > 2:
        raise ValueError(f"Invalid A1 range: {a1!r}")
    c1, r1 = _parse_cell(parts[0])
    c2, r2 = _parse_cell(parts[1]) if len(parts) == 2 else (c1, r1)
    grid: dict = {"sheetId": sheet_id}
    if r1 is not None:
        grid["startRowIndex"] = r1
    if r2 is not None:
        grid["endRowIndex"] = r2 + 1
    if c1 is not None:
        grid["startColumnIndex"] = c1
    if c2 is not None:
        grid["endColumnIndex"] = c2 + 1
    return grid


_H_ALIGN = ("LEFT", "CENTER", "RIGHT")


def build_format_request(
    grid_range: dict,
    bold: bool | None = None,
    italic: bool | None = None,
    text_color: str | None = None,
    background_color: str | None = None,
    number_format: str | None = None,
    wrap: bool | None = None,
    horizontal_alignment: str | None = None,
) -> dict:
    """One ``repeatCell``; ``fields`` lists only the parameters that were passed."""
    fmt: dict = {}
    fields: list[str] = []
    text_fmt: dict = {}
    if bold is not None:
        text_fmt["bold"] = bool(bold)
        fields.append("userEnteredFormat.textFormat.bold")
    if italic is not None:
        text_fmt["italic"] = bool(italic)
        fields.append("userEnteredFormat.textFormat.italic")
    if text_color is not None:
        text_fmt["foregroundColor"] = hex_to_rgb(text_color)
        fields.append("userEnteredFormat.textFormat.foregroundColor")
    if text_fmt:
        fmt["textFormat"] = text_fmt
    if background_color is not None:
        fmt["backgroundColor"] = hex_to_rgb(background_color)
        fields.append("userEnteredFormat.backgroundColor")
    if number_format is not None:
        fmt["numberFormat"] = {"type": "NUMBER", "pattern": number_format}
        fields.append("userEnteredFormat.numberFormat")
    if wrap is not None:
        fmt["wrapStrategy"] = "WRAP" if wrap else "OVERFLOW_CELL"
        fields.append("userEnteredFormat.wrapStrategy")
    if horizontal_alignment is not None:
        align = str(horizontal_alignment).upper()
        if align not in _H_ALIGN:
            raise ValueError(
                f"horizontal_alignment must be one of {', '.join(_H_ALIGN)}, got {horizontal_alignment!r}"
            )
        fmt["horizontalAlignment"] = align
        fields.append("userEnteredFormat.horizontalAlignment")
    if not fields:
        raise ValueError("No formatting parameters passed; nothing to do")
    return {
        "repeatCell": {
            "range": grid_range,
            "cell": {"userEnteredFormat": fmt},
            "fields": ",".join(fields),
        }
    }


def build_set_dimension_size(
    sheet_id: int, dimension: str, start_index: int, end_index: int, pixel_size: int
) -> dict:
    if start_index < 0 or end_index <= start_index:
        raise ValueError("Need 0 <= start_index < end_index (half-open range)")
    if pixel_size < 1:
        raise ValueError("pixel_size must be >= 1")
    return {
        "updateDimensionProperties": {
            "range": {
                "sheetId": sheet_id,
                "dimension": _check_dimension(dimension),
                "startIndex": start_index,
                "endIndex": end_index,
            },
            "properties": {"pixelSize": pixel_size},
            "fields": "pixelSize",
        }
    }


def build_freeze(sheet_id: int, rows: int | None, columns: int | None) -> dict:
    grid: dict = {}
    fields: list[str] = []
    if rows is not None:
        if rows < 0:
            raise ValueError("rows must be >= 0")
        grid["frozenRowCount"] = rows
        fields.append("gridProperties.frozenRowCount")
    if columns is not None:
        if columns < 0:
            raise ValueError("columns must be >= 0")
        grid["frozenColumnCount"] = columns
        fields.append("gridProperties.frozenColumnCount")
    if not fields:
        raise ValueError("Pass rows and/or columns to freeze")
    return {
        "updateSheetProperties": {
            "properties": {"sheetId": sheet_id, "gridProperties": grid},
            "fields": ",".join(fields),
        }
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _with_account(output: dict) -> dict:
    """Inject the active account into every JSON response."""
    return {"account": _active_account, **output}


def cmd_create(args: argparse.Namespace) -> None:
    """Create a new spreadsheet."""
    payload: dict = {"properties": {"title": args.title}}
    if args.sheets:
        sheet_titles = [s.strip() for s in args.sheets.split(",")]
        payload["sheets"] = [
            {"properties": {"title": t}} for t in sheet_titles
        ]

    result = sheets_request("POST", SHEETS_API, payload=payload)
    output = {
        "spreadsheetId": result["spreadsheetId"],
        "spreadsheetUrl": result["spreadsheetUrl"],
        "title": result["properties"]["title"],
        "sheets": [
            s["properties"]["title"] for s in result.get("sheets", [])
        ],
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_read(args: argparse.Namespace) -> None:
    """Read a range of cells."""
    encoded_range = urllib.parse.quote(args.range)
    url = f"{SHEETS_API}/{args.spreadsheet_id}/values/{encoded_range}"
    result = sheets_request("GET", url)
    output = {
        "range": result.get("range", args.range),
        "values": result.get("values", []),
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_write(args: argparse.Namespace) -> None:
    """Write data to a range."""
    data = json.loads(args.data)
    appended = None
    if getattr(args, "expand_grid", False):
        props, cells = resolve_write_target(args.spreadsheet_id, args.range)
        grow, appended = build_grow_requests(props, cells, data)
        if grow:
            batch_update(args.spreadsheet_id, grow)
    encoded_range = urllib.parse.quote(args.range)
    url = f"{SHEETS_API}/{args.spreadsheet_id}/values/{encoded_range}"
    result = sheets_request(
        "PUT",
        url,
        params={"valueInputOption": args.input_option},
        payload={"values": data},
    )
    output = {
        "updatedRange": result.get("updatedRange", ""),
        "updatedRows": result.get("updatedRows", 0),
        "updatedColumns": result.get("updatedColumns", 0),
        "updatedCells": result.get("updatedCells", 0),
    }
    if appended is not None:
        output["appended"] = appended
    print(json.dumps(_with_account(output), indent=2))


def cmd_append(args: argparse.Namespace) -> None:
    """Append rows to a sheet tab."""
    data = json.loads(args.data)
    encoded_sheet = urllib.parse.quote(args.sheet)
    url = f"{SHEETS_API}/{args.spreadsheet_id}/values/{encoded_sheet}:append"
    result = sheets_request(
        "POST",
        url,
        params={
            "valueInputOption": args.input_option,
            "insertDataOption": "INSERT_ROWS",
        },
        payload={"values": data},
    )
    updates = result.get("updates", {})
    output = {
        "updatedRange": updates.get("updatedRange", ""),
        "updatedRows": updates.get("updatedRows", 0),
        "updatedCells": updates.get("updatedCells", 0),
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_list_sheets(args: argparse.Namespace) -> None:
    """List all sheet tabs in a spreadsheet."""
    # NOTE: drop-by-default allowlist (Sheets API `fields=`). See
    # google_drive_wrapper.cmd_list for the rationale. Audit: voltaire#178
    # follow-up tracking issue.
    url = f"{SHEETS_API}/{args.spreadsheet_id}"
    result = sheets_request("GET", url, params={"fields": "sheets.properties"})
    sheets = []
    for s in result.get("sheets", []):
        props = s.get("properties", {})
        sheets.append(
            {
                "sheetId": props.get("sheetId"),
                "title": props.get("title"),
                "index": props.get("index"),
                "rowCount": props.get("gridProperties", {}).get("rowCount"),
                "columnCount": props.get("gridProperties", {}).get(
                    "columnCount"
                ),
            }
        )
    print(json.dumps(_with_account({"sheets": sheets}), indent=2))


def cmd_add_sheet(args: argparse.Namespace) -> None:
    """Add a new sheet tab to a spreadsheet."""
    url = f"{SHEETS_API}/{args.spreadsheet_id}:batchUpdate"
    payload = {
        "requests": [
            {
                "addSheet": {
                    "properties": {"title": args.title},
                }
            }
        ]
    }
    result = sheets_request("POST", url, payload=payload)
    reply = result.get("replies", [{}])[0]
    props = reply.get("addSheet", {}).get("properties", {})
    output = {
        "sheetId": props.get("sheetId"),
        "title": props.get("title"),
        "index": props.get("index"),
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_insert_dimension(args: argparse.Namespace) -> None:
    """Insert rows or columns at a 0-based index."""
    props = resolve_sheet(args.spreadsheet_id, args.sheet)
    req = build_insert_dimension(
        props["sheetId"], args.dimension, args.start_index, args.count,
        args.inherit_from_before,
    )
    batch_update(args.spreadsheet_id, [req])
    rng = req["insertDimension"]["range"]
    output = {
        "sheetId": props["sheetId"],
        "title": props.get("title"),
        "dimension": rng["dimension"],
        "startIndex": rng["startIndex"],
        "endIndex": rng["endIndex"],
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_delete_dimension(args: argparse.Namespace) -> None:
    """Delete the half-open range [start, end) of rows or columns."""
    props = resolve_sheet(args.spreadsheet_id, args.sheet)
    req = build_delete_dimension(
        props["sheetId"], args.dimension, args.start_index, args.end_index
    )
    batch_update(args.spreadsheet_id, [req])
    rng = req["deleteDimension"]["range"]
    output = {
        "sheetId": props["sheetId"],
        "title": props.get("title"),
        "dimension": rng["dimension"],
        "startIndex": rng["startIndex"],
        "endIndex": rng["endIndex"],
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_format_range(args: argparse.Namespace) -> None:
    """Apply formatting to an A1 range with one repeatCell request."""
    props, cells = resolve_range_target(args.spreadsheet_id, args.range)
    grid = (
        {"sheetId": props["sheetId"]}  # a bare tab name: the whole tab
        if cells is None
        else a1_to_grid_range(cells, props["sheetId"])
    )
    req = build_format_request(
        grid,
        bold=args.bold,
        italic=args.italic,
        text_color=args.text_color,
        background_color=args.background_color,
        number_format=args.number_format,
        wrap=args.wrap,
        horizontal_alignment=args.horizontal_alignment,
    )
    batch_update(args.spreadsheet_id, [req])
    output = {
        "range": args.range,
        "gridRange": req["repeatCell"]["range"],
        "fields": req["repeatCell"]["fields"],
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_set_dimension_size(args: argparse.Namespace) -> None:
    """Set column width or row height in pixels."""
    props = resolve_sheet(args.spreadsheet_id, args.sheet)
    req = build_set_dimension_size(
        props["sheetId"], args.dimension, args.start_index, args.end_index, args.pixel_size
    )
    batch_update(args.spreadsheet_id, [req])
    rng = req["updateDimensionProperties"]["range"]
    output = {
        "sheetId": props["sheetId"],
        "title": props.get("title"),
        "dimension": rng["dimension"],
        "startIndex": rng["startIndex"],
        "endIndex": rng["endIndex"],
        "pixelSize": args.pixel_size,
    }
    print(json.dumps(_with_account(output), indent=2))


def cmd_freeze(args: argparse.Namespace) -> None:
    """Freeze rows and/or columns."""
    props = resolve_sheet(args.spreadsheet_id, args.sheet)
    req = build_freeze(props["sheetId"], args.rows, args.columns)
    batch_update(args.spreadsheet_id, [req])
    output = {
        "sheetId": props["sheetId"],
        "title": props.get("title"),
        "fields": req["updateSheetProperties"]["fields"],
        **req["updateSheetProperties"]["properties"]["gridProperties"],
    }
    print(json.dumps(_with_account(output), indent=2))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    global _active_account
    parser = argparse.ArgumentParser(
        description="General-purpose Google Sheets wrapper"
    )
    parser.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = sub.add_parser("create", help="Create a new spreadsheet")
    p_create.add_argument("--title", required=True, help="Spreadsheet title")
    p_create.add_argument(
        "--sheets",
        help="Comma-separated sheet tab names (default: Sheet1)",
    )

    # read
    p_read = sub.add_parser("read", help="Read a range of cells")
    p_read.add_argument("--spreadsheet-id", required=True)
    p_read.add_argument(
        "--range", required=True, help='A1 notation (e.g. "Sheet1!A1:C10")'
    )

    # write
    p_write = sub.add_parser("write", help="Write data to a range")
    p_write.add_argument("--spreadsheet-id", required=True)
    p_write.add_argument("--range", required=True, help="A1 notation for top-left cell")
    p_write.add_argument(
        "--data", required=True, help='JSON array of arrays (e.g. \'[["a","b"],[1,2]]\')'
    )
    p_write.add_argument(
        "--input-option",
        default="USER_ENTERED",
        choices=["RAW", "USER_ENTERED"],
        help="How values are interpreted (default: USER_ENTERED)",
    )
    p_write.add_argument(
        "--expand-grid",
        action="store_true",
        help="Append exactly the missing rows/columns first if the write ends past the grid",
    )

    # append
    p_append = sub.add_parser("append", help="Append rows to a sheet tab")
    p_append.add_argument("--spreadsheet-id", required=True)
    p_append.add_argument("--sheet", required=True, help="Tab name to append to")
    p_append.add_argument(
        "--data", required=True, help='JSON array of arrays'
    )
    p_append.add_argument(
        "--input-option",
        default="USER_ENTERED",
        choices=["RAW", "USER_ENTERED"],
    )

    # list-sheets
    p_list = sub.add_parser("list-sheets", help="List sheet tabs")
    p_list.add_argument("--spreadsheet-id", required=True)

    # add-sheet
    p_add = sub.add_parser("add-sheet", help="Add a new sheet tab")
    p_add.add_argument("--spreadsheet-id", required=True)
    p_add.add_argument("--title", required=True, help="New tab name")

    # insert-dimension / delete-dimension
    p_ins = sub.add_parser("insert-dimension", help="Insert rows or columns")
    p_ins.add_argument("--spreadsheet-id", required=True)
    p_ins.add_argument("--sheet", required=True, help="Tab name or numeric sheetId")
    p_ins.add_argument("--dimension", required=True, type=str.upper, choices=["ROWS", "COLUMNS"])
    p_ins.add_argument("--start-index", required=True, type=int, help="0-based index")
    p_ins.add_argument("--count", type=int, default=1)
    p_ins.add_argument(
        "--no-inherit-from-before",
        dest="inherit_from_before",
        action="store_false",
        help="Inherit formatting from the row/column after instead of before",
    )

    p_del = sub.add_parser("delete-dimension", help="Delete rows or columns")
    p_del.add_argument("--spreadsheet-id", required=True)
    p_del.add_argument("--sheet", required=True, help="Tab name or numeric sheetId")
    p_del.add_argument("--dimension", required=True, type=str.upper, choices=["ROWS", "COLUMNS"])
    p_del.add_argument("--start-index", required=True, type=int, help="0-based, inclusive")
    p_del.add_argument("--end-index", required=True, type=int, help="0-based, exclusive")

    # format-range / set-dimension-size / freeze
    def _bool(v: str) -> bool:
        if v.lower() in ("true", "1", "yes"):
            return True
        if v.lower() in ("false", "0", "no"):
            return False
        raise argparse.ArgumentTypeError(f"expected true or false, got {v!r}")

    p_fmt = sub.add_parser("format-range", help="Format a range")
    p_fmt.add_argument("--spreadsheet-id", required=True)
    p_fmt.add_argument("--range", required=True, help="A1 with tab, e.g. \"'Read me'!A1:B2\"")
    p_fmt.add_argument("--bold", type=_bool)
    p_fmt.add_argument("--italic", type=_bool)
    p_fmt.add_argument("--text-color", help="#RRGGBB")
    p_fmt.add_argument("--background-color", help="#RRGGBB")
    p_fmt.add_argument("--number-format", help='Pattern, e.g. "#,##0.00"')
    p_fmt.add_argument("--wrap", type=_bool)
    p_fmt.add_argument("--horizontal-alignment", choices=list(_H_ALIGN))

    p_size = sub.add_parser("set-dimension-size", help="Column width / row height")
    p_size.add_argument("--spreadsheet-id", required=True)
    p_size.add_argument("--sheet", required=True, help="Tab name or numeric sheetId")
    p_size.add_argument("--dimension", required=True, type=str.upper, choices=["ROWS", "COLUMNS"])
    p_size.add_argument("--start-index", required=True, type=int)
    p_size.add_argument("--end-index", required=True, type=int)
    p_size.add_argument("--pixel-size", required=True, type=int)

    p_freeze = sub.add_parser("freeze", help="Freeze rows and/or columns")
    p_freeze.add_argument("--spreadsheet-id", required=True)
    p_freeze.add_argument("--sheet", required=True, help="Tab name or numeric sheetId")
    p_freeze.add_argument("--rows", type=int)
    p_freeze.add_argument("--columns", type=int)

    args = parser.parse_args()
    _active_account = getattr(args, "account", "1")

    try:
        {
            "create": cmd_create,
            "read": cmd_read,
            "write": cmd_write,
            "append": cmd_append,
            "list-sheets": cmd_list_sheets,
            "add-sheet": cmd_add_sheet,
            "insert-dimension": cmd_insert_dimension,
            "delete-dimension": cmd_delete_dimension,
            "format-range": cmd_format_range,
            "set-dimension-size": cmd_set_dimension_size,
            "freeze": cmd_freeze,
        }[args.command](args)
    except Exception as e:
        log(f"Error: {e}")
        print(json.dumps(structured_error(str(e))))
        sys.exit(1)


if __name__ == "__main__":
    main()
