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


def resolve_write_target(spreadsheet_id: str, a1: str) -> tuple[dict, str]:
    """Resolve a write range to ``(tab properties, cell part)``.

    A range with no ``!`` may be a bare tab name (``Data`` means "all of the
    Data tab", starting at A1, exactly as the Sheets API reads it) or a cell
    reference on the first tab (``AC1``). An exact tab-title match is treated
    as the tab, so a name such as ``Sheet1`` is never parsed as column SHEET.
    """
    tab, cells = split_a1(a1)
    if tab is not None:
        return resolve_sheet(spreadsheet_id, tab), cells
    tabs = list_tabs(spreadsheet_id)
    for props in tabs:
        if props.get("title") == cells.strip():
            return props, "A1"
    if not tabs:
        raise ValueError(f"Spreadsheet {spreadsheet_id} has no tabs")
    return tabs[0], cells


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
        }[args.command](args)
    except Exception as e:
        log(f"Error: {e}")
        print(json.dumps(structured_error(str(e))))
        sys.exit(1)


if __name__ == "__main__":
    main()
