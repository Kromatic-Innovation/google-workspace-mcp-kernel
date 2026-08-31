#!/usr/bin/env python3
"""Minimal Google Drive wrapper.

Capabilities:
- list files in Drive (with optional query filter, folder ID, max results)
- get file metadata by ID
- read file content by ID (text-based files only)
- search files by name/content query
- upload a file to Drive (to a specific folder)
- create a folder in Drive (with optional parent)

No delete command on purpose.

Secrets are loaded from 1Password.
Expected fields:
- client_id
- client_secret
- refresh_token

Defaults:
- user id: me

Examples:
  python3 scripts/google_drive_wrapper.py list --max-results 10
  python3 scripts/google_drive_wrapper.py list --folder-id FOLDER_ID
  python3 scripts/google_drive_wrapper.py list --query "mimeType='application/pdf'"
  python3 scripts/google_drive_wrapper.py get --id FILE_ID
  python3 scripts/google_drive_wrapper.py read --id FILE_ID
  python3 scripts/google_drive_wrapper.py search --query "budget report"
  python3 scripts/google_drive_wrapper.py upload --file /path/to/file.txt --folder-id FOLDER_ID
  python3 scripts/google_drive_wrapper.py create-folder --name "Sales Notes" --parent-id FOLDER_ID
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
    # `google_workspace_mcp_kernel.google_drive_wrapper`.
    from .google_auth_errors import structured_error
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_drive_wrapper`.
    from .op_subprocess import run_op as op_run
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from op_subprocess import run_op as op_run

OP_VAULT = os.environ.get("GOOGLE_1PASSWORD_VAULT", "Agent Tools")
OP_CLIENT_ITEM = os.environ.get("GOOGLE_1PASSWORD_CLIENT", "Google OAuth Client")
OP_CREDS_ITEMS = {
    "1": os.environ.get("GOOGLE_1PASSWORD_ITEM", "Google OAuth Credentials"),
    "2": os.environ.get("GOOGLE_1PASSWORD_ITEM_2", "Google OAuth Credentials 2"),
}

DRIVE_API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[google-drive-wrapper] {message}", file=sys.stderr, flush=True)


def die(message: str, code: int = 1) -> int:
    print(json.dumps(structured_error(message)), file=sys.stdout)
    return code




def op_item_json(item_title: str) -> dict:
    try:
        raw = op_run(["op", "item", "get", item_title, "--format", "json"])
        return json.loads(raw)
    except RuntimeError as first_error:
        try:
            items = json.loads(op_run(["op", "item", "list", "--format", "json"]))
        except RuntimeError:
            raise RuntimeError(f"Failed to read 1Password item: {first_error}")

        wanted = item_title.strip().lower()
        exact = next((i for i in items if (i.get("title") or "").strip().lower() == wanted), None)
        partial = next((i for i in items if wanted in (i.get("title") or "").strip().lower()), None)
        match = exact or partial
        if not match:
            raise RuntimeError(f"Failed to read 1Password item: {first_error}")

        raw = op_run(["op", "item", "get", match["id"], "--format", "json"])
        return json.loads(raw)


def get_field(item: dict, wanted: str) -> str | None:
    for field in item.get("fields", []):
        candidates = [
            field.get("id"),
            field.get("label"),
            field.get("title"),
            field.get("purpose"),
        ]
        if any((c or "").strip().lower() == wanted.lower() for c in candidates):
            value = field.get("value")
            if value:
                return str(value)
    return None


def _op_read(uri: str) -> str | None:
    """Read a single field via op:// URI. Returns None on failure."""
    try:
        val = op_run(["op", "read", uri]).strip()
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
        raw = op_run(["op", "item", "get", item, "--vault", vault, "--format", "json"])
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
    """Load credentials from 1Password.

    Reads client-id/client-secret from the shared client item, and
    refresh-token from the per-account credentials item.
    Falls back to legacy layout (all fields in one item).
    Collapses the per-field `op read` calls to one `op item get` per item.
    """
    creds_item = OP_CREDS_ITEMS.get(_active_account, OP_CREDS_ITEMS["1"])

    client_fields = _op_item_fields(OP_CLIENT_ITEM, OP_VAULT)
    creds_fields = _op_item_fields(creds_item, OP_VAULT)

    # Try shared client item first
    client_id = _field(client_fields, "client-id", "client_id")
    client_secret = _field(client_fields, "client-secret", "client_secret")

    # Fall back to legacy layout (all fields in creds item)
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
        body_text = e.read().decode(errors="replace")
        raise RuntimeError(f"Token refresh failed ({e.code}): {body_text}")


def get_access_token() -> str:
    cached = _read_cached_token()
    if cached:
        return cached
    data = refresh_access_token()
    token = data["access_token"]
    _write_cached_token(token, time.time() + int(data.get("expires_in", 3600)))
    return token


def api_request(
    method: str,
    url: str,
    params: dict | None = None,
    payload: dict | None = None,
    raw_data: bytes | None = None,
    extra_headers: dict | None = None,
) -> dict | str:
    token = get_access_token()
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = None
    if raw_data is not None:
        data = raw_data
    elif payload is not None:
        data = json.dumps(payload).encode()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    if method == "DELETE":
        raise RuntimeError("DELETE operations are not permitted on Google Drive")

    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            if not raw:
                return {}
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        if e.code == 403:
            if "missing_scope" in body_text.lower():
                log(
                    f"Drive API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://www.googleapis.com/auth/drive"
                )
            else:
                log(
                    f"Drive API returned 403 (permission denied) for account {_active_account}. "
                    "The file may not be shared with this Google account."
                )
        raise RuntimeError(f"Drive API error {e.code}: {body_text}")


# --- Commands ---


def cmd_list(args: argparse.Namespace) -> int:
    # NOTE: The `fields=` parameter below is a drop-by-default allowlist
    # against the Drive API. Any field not listed (webViewLink, owners,
    # description, sharedWithMeTime, etc.) is silently absent from the
    # response. If a downstream caller starts needing one, ADD it here
    # rather than diagnosing "missing field" downstream. Audit: see the
    # MCP-allowlist tracking issue (voltaire#178 follow-up).
    params: dict[str, str] = {
        "pageSize": str(args.max_results),
        "fields": "files(id,name,mimeType,modifiedTime,size,parents,driveId),nextPageToken",
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true",
    }
    query_parts: list[str] = []
    if args.folder_id:
        query_parts.append(f"'{args.folder_id}' in parents")
    if args.query:
        query_parts.append(args.query)
    if args.drive_id:
        params["corpora"] = "drive"
        params["driveId"] = args.drive_id
    else:
        # No explicit shared drive: span My Drive + every shared drive the
        # account can reach via membership. The Drive API default
        # (corpora=user) does not reliably enumerate a "'<folder_id>' in
        # parents" query for items that live on a membership-reached shared
        # drive, returning zero files (cwc#1510). corpora=allDrives is the
        # documented grouping for spanning without a known driveId; it pairs
        # with the includeItemsFromAllDrives/supportsAllDrives flags already set.
        params["corpora"] = "allDrives"
    if args.page_token:
        params["pageToken"] = args.page_token
    # Exclude trashed files by default
    query_parts.append("trashed = false")
    params["q"] = " and ".join(query_parts)

    result = api_request("GET", f"{DRIVE_API}/files", params=params)
    print(json.dumps(result, indent=2))
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    params = {
        "fields": "id,name,mimeType,modifiedTime,size,parents,driveId,webViewLink,description",
        "supportsAllDrives": "true",
    }
    result = api_request("GET", f"{DRIVE_API}/files/{args.id}", params=params)
    print(json.dumps(result, indent=2))
    return 0


def cmd_read(args: argparse.Namespace) -> int:
    # First get metadata to check mime type
    meta = api_request("GET", f"{DRIVE_API}/files/{args.id}", params={
        "fields": "mimeType,name",
        "supportsAllDrives": "true",
    })
    if not isinstance(meta, dict):
        return die("Unexpected response from metadata request")

    mime = meta.get("mimeType", "")

    # Google Workspace files need export
    export_map = {
        "application/vnd.google-apps.document": "text/plain",
        "application/vnd.google-apps.spreadsheet": "text/csv",
        "application/vnd.google-apps.presentation": "text/plain",
        "application/vnd.google-apps.drawing": "image/svg+xml",
    }

    if mime in export_map:
        export_mime = export_map[mime]
        content = api_request(
            "GET",
            f"{DRIVE_API}/files/{args.id}/export",
            params={"mimeType": export_mime, "supportsAllDrives": "true"},
        )
    else:
        content = api_request(
            "GET",
            f"{DRIVE_API}/files/{args.id}",
            params={"alt": "media", "supportsAllDrives": "true"},
        )

    if isinstance(content, dict):
        print(json.dumps(content, indent=2))
    else:
        print(content)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    params: dict[str, str] = {
        "pageSize": str(args.max_results),
        "fields": "files(id,name,mimeType,modifiedTime,size,parents,driveId),nextPageToken",
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true",
    }
    if args.raw_query:
        # Caller is supplying a Drive q expression directly.
        query_parts = [f"({args.query})", "trashed = false"]
    else:
        # Default: full-text search; escape single quotes so the wrapping is safe.
        escaped = args.query.replace("\\", "\\\\").replace("'", "\\'")
        query_parts = [f"fullText contains '{escaped}'", "trashed = false"]
    if args.drive_id:
        params["corpora"] = "drive"
        params["driveId"] = args.drive_id
    else:
        # No explicit shared drive: span My Drive + every shared drive the
        # account can reach (see cmd_list). corpora=allDrives lets a full-text
        # search reach items on membership-reached shared drives instead of
        # falling back to the corpora=user default (cwc#1510).
        params["corpora"] = "allDrives"
    params["q"] = " and ".join(query_parts)
    result = api_request("GET", f"{DRIVE_API}/files", params=params)
    print(json.dumps(result, indent=2))
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    # Get current parents
    meta = api_request("GET", f"{DRIVE_API}/files/{args.id}", params={
        "fields": "parents",
        "supportsAllDrives": "true",
    })
    if not isinstance(meta, dict):
        return die("Unexpected response from metadata request")

    current_parents = ",".join(meta.get("parents", []))
    result = api_request(
        "PATCH",
        f"{DRIVE_API}/files/{args.id}",
        params={
            "addParents": args.to_folder_id,
            "removeParents": current_parents,
            "fields": "id,name,parents",
            "supportsAllDrives": "true",
        },
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_create_folder(args: argparse.Namespace) -> int:
    metadata: dict[str, object] = {
        "name": args.name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if args.parent_id:
        metadata["parents"] = [args.parent_id]

    result = api_request(
        "POST",
        f"{DRIVE_API}/files",
        params={
            "fields": "id,name,mimeType,parents,webViewLink",
            "supportsAllDrives": "true",
        },
        payload=metadata,
    )
    print(json.dumps(result, indent=2))
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    file_path = args.file
    if not os.path.exists(file_path):
        return die(f"File not found: {file_path}")

    file_name = os.path.basename(file_path)
    with open(file_path, "rb") as f:
        file_content = f.read()

    # Step 1: Create file metadata
    metadata: dict[str, object] = {"name": file_name}
    if args.folder_id:
        metadata["parents"] = [args.folder_id]

    # Simple upload for files under 5MB, multipart for larger
    # Using simple upload with metadata via multipart
    import mimetypes

    mime_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    # Build multipart body
    boundary = "nanoclaw_upload_boundary"
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
    body += json.dumps(metadata).encode()
    body += b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += f"Content-Type: {mime_type}\r\n\r\n".encode()
    body += file_content
    body += b"\r\n"
    body += f"--{boundary}--".encode()

    result = api_request(
        "POST",
        f"{UPLOAD_API}/files",
        params={
            "uploadType": "multipart",
            "fields": "id,name,mimeType,size,webViewLink",
            "supportsAllDrives": "true",
        },
        raw_data=body,
        extra_headers={"Content-Type": f"multipart/related; boundary={boundary}"},
    )
    print(json.dumps(result, indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Minimal Google Drive wrapper")
    p.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    # list
    p_list = sub.add_parser("list")
    p_list.add_argument("--query", default="", help="Drive query filter")
    p_list.add_argument("--folder-id", default=None, help="Parent folder ID")
    p_list.add_argument("--drive-id", default=None, help="Shared drive ID (enables corpora=drive)")
    p_list.add_argument("--max-results", type=int, default=20, help="Max files to return")
    p_list.add_argument("--page-token", default=None, help="Page token for pagination")

    # get
    p_get = sub.add_parser("get")
    p_get.add_argument("--id", required=True, help="File ID")

    # read
    p_read = sub.add_parser("read")
    p_read.add_argument("--id", required=True, help="File ID")

    # search
    p_search = sub.add_parser("search")
    p_search.add_argument("--query", required=True, help="Search query")
    p_search.add_argument(
        "--raw-query", action="store_true",
        help="Pass --query directly as a Drive API q expression (e.g. \"name contains 'README'\"). "
             "Default behaviour wraps the query in fullText contains '...' for natural-language search.",
    )
    p_search.add_argument("--drive-id", default=None, help="Shared drive ID (enables corpora=drive)")
    p_search.add_argument("--max-results", type=int, default=20, help="Max files to return")

    # move
    p_move = sub.add_parser("move")
    p_move.add_argument("--id", required=True, help="File ID to move")
    p_move.add_argument("--to-folder-id", required=True, help="Destination folder ID")

    # create-folder
    p_mkdir = sub.add_parser("create-folder")
    p_mkdir.add_argument("--name", required=True, help="Folder name")
    p_mkdir.add_argument("--parent-id", default=None, help="Parent folder ID")

    # upload
    p_upload = sub.add_parser("upload")
    p_upload.add_argument("--file", required=True, help="Local file path to upload")
    p_upload.add_argument("--folder-id", default=None, help="Target folder ID")

    return p


def main() -> int:
    global _active_account
    args = parser().parse_args()
    _active_account = getattr(args, "account", "1")
    try:
        if args.command == "list":
            return cmd_list(args)
        if args.command == "get":
            return cmd_get(args)
        if args.command == "read":
            return cmd_read(args)
        if args.command == "search":
            return cmd_search(args)
        if args.command == "move":
            return cmd_move(args)
        if args.command == "create-folder":
            return cmd_create_folder(args)
        if args.command == "upload":
            return cmd_upload(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
