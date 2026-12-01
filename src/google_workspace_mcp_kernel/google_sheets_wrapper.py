#!/usr/bin/env python3
"""General-purpose Google Sheets wrapper.

Capabilities:
  create         — Create a new spreadsheet
  read           — Read a range of cells
  write          — Write data to a range
  append         — Append rows to a sheet tab
  list-sheets    — List all sheet tabs in a spreadsheet
  add-sheet      — Add a new sheet tab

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
        }[args.command](args)
    except Exception as e:
        log(f"Error: {e}")
        print(json.dumps(structured_error(str(e))))
        sys.exit(1)


if __name__ == "__main__":
    main()
