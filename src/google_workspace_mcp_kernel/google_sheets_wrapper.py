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
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_sheets_wrapper`.
    from .google_auth_errors import structured_error
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_sheets_wrapper`.
    from .op_subprocess import run_op as _op_run
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from op_subprocess import run_op as _op_run


OP_VAULT = os.environ.get("GOOGLE_1PASSWORD_VAULT", "Agent Tools")
OP_CLIENT_ITEM = os.environ.get("GOOGLE_1PASSWORD_CLIENT", "Google OAuth Client")
OP_CREDS_ITEMS = {
    "1": os.environ.get("GOOGLE_1PASSWORD_ITEM", "Google OAuth Credentials"),
    "2": os.environ.get("GOOGLE_1PASSWORD_ITEM_2", "Google OAuth Credentials 2"),
}
TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[google-sheets-wrapper] {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Credential loading (shared pattern with other wrappers)
# ---------------------------------------------------------------------------




def _op_item_json(item_title: str) -> dict:
    try:
        raw = _op_run(["op", "item", "get", item_title, "--format", "json"])
        return json.loads(raw)
    except RuntimeError as first_error:
        try:
            items = json.loads(
                _op_run(["op", "item", "list", "--format", "json"])
            )
            match = next(
                (i for i in items if i.get("title") == item_title), None
            )
            if match:
                raw = _op_run(
                    ["op", "item", "get", match["id"], "--format", "json"]
                )
                return json.loads(raw)
        except Exception:
            pass
        raise first_error


def _op_field(item: dict, label: str) -> str:
    for f in item.get("fields", []):
        if f.get("label") == label or f.get("id") == label:
            return f.get("value", "")
    raise RuntimeError(f"Field '{label}' not found in 1Password item")


def _op_read(uri: str) -> str | None:
    """Read a single field via op:// URI. Returns None on failure."""
    try:
        val = _op_run(["op", "read", uri]).strip()
        return val or None
    except RuntimeError:
        return None


# ---------------------------------------------------------------------------
# On-disk access-token cache (cwc#630)
#
# Repeated wrapper invocations re-read OAuth secrets from `op` and re-run the
# token refresh every call, which under `op` load pushes past the MCP per-tool
# timeout. Cache a live access token on disk so steady-state calls do zero
# `op` shell-outs until the token expires.
# ---------------------------------------------------------------------------


def _token_cache_path() -> str:
    base = os.environ.get("GWORKSPACE_TOKEN_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "gworkspace"
    )
    return os.path.join(base, f"token-acct{_active_account}.json")


def _read_cached_token() -> str | None:
    """Return a cached access token if present and not within 60s of expiry."""
    try:
        with open(_token_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("access_token")
        expires_at = data.get("expires_at")
        if token and isinstance(expires_at, (int, float)) and expires_at > time.time() + 60:
            return token
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _write_cached_token(access_token: str, expires_at: float) -> None:
    """Atomically persist the access token with 0600 perms. Best-effort."""
    path = _token_cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".token-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"access_token": access_token, "expires_at": expires_at}, f)
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError:
        pass


def _normalize_label(label: str) -> str:
    return label.strip().lower().replace("-", "_")


def _op_item_fields(item: str, vault: str) -> dict[str, str]:
    """Read one 1Password item via a single `op item get --format json` and
    return a {normalized_label: value} map. Returns {} on any failure."""
    try:
        raw = _op_run(["op", "item", "get", item, "--vault", vault, "--format", "json"])
        parsed = json.loads(raw)
    except (RuntimeError, ValueError):
        return {}
    fields = {}
    for f in parsed.get("fields", []):
        value = f.get("value")
        if not value:
            continue
        for key in (f.get("label"), f.get("id")):
            if key:
                fields[_normalize_label(str(key))] = str(value)
    return fields


def _field(fields: dict[str, str], *names: str) -> str | None:
    """Hyphen/underscore-tolerant lookup against a normalized field map."""
    for name in names:
        val = fields.get(_normalize_label(name))
        if val:
            return val
    return None


def _load_creds_from_op() -> tuple[str, str, str] | None:
    """Try loading credentials from 1Password (primary source).

    Collapses the per-field `op read` calls to one `op item get` per item.
    """
    creds_item = OP_CREDS_ITEMS.get(_active_account, OP_CREDS_ITEMS["1"])

    client_fields = _op_item_fields(OP_CLIENT_ITEM, OP_VAULT)
    creds_fields = _op_item_fields(creds_item, OP_VAULT)

    client_id = _field(client_fields, "client-id", "client_id")
    client_secret = _field(client_fields, "client-secret", "client_secret")
    if not client_id or not client_secret:
        client_id = _field(creds_fields, "client-id", "client_id")
        client_secret = _field(creds_fields, "client-secret", "client_secret")

    refresh_token = _field(creds_fields, "refresh-token", "refresh_token")

    if client_id and client_secret and refresh_token:
        return client_id, client_secret, refresh_token
    return None


def load_creds() -> tuple[str, str, str]:
    """Load OAuth credentials from 1Password."""
    result = _load_creds_from_op()
    if result:
        log(f"Loaded credentials for account {_active_account} from 1Password")
        return result
    raise RuntimeError(
        f"Google OAuth credentials not found in 1Password. "
        f"Expected '{OP_CLIENT_ITEM}' (client-id, client-secret) and "
        f"'{OP_CREDS_ITEMS.get(_active_account)}' (refresh-token) in vault '{OP_VAULT}'. "
        f"Run google_reauth.py to set up."
    )


def refresh_access_token() -> dict:
    """Exchange the refresh token for an access token. Returns the full
    token response (`access_token`, `expires_in`, `token_type`, ...).
    """
    client_id, client_secret, refresh_token = load_creds()
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        raise RuntimeError(f"Token refresh failed ({e.code}): {err_body}")


def get_access_token() -> str:
    cached = _read_cached_token()
    if cached:
        return cached
    data = refresh_access_token()
    token = data["access_token"]
    _write_cached_token(token, time.time() + int(data.get("expires_in", 3600)))
    return token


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
