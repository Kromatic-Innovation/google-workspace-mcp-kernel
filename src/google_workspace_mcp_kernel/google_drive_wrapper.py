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
import re
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_drive_wrapper`.
    from .op_subprocess import (
        OpItemReadError,  # noqa: F401  (re-exported: callers may catch it)
    )
    from .op_subprocess import run_op as op_run  # noqa: F401  (resolved via globals() by _google_oauth)
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from op_subprocess import (
        OpItemReadError,  # noqa: F401  (re-exported: callers may catch it)
    )
    from op_subprocess import run_op as op_run  # noqa: F401  (resolved via globals() by _google_oauth)

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_drive_wrapper`.
    from .google_auth_errors import structured_error  # noqa: F401  (re-exported; see tests/test_package_context_import.py)
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error  # noqa: F401  (re-exported; see tests/test_package_context_import.py)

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

DRIVE_API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
TOKEN_URL = _google_oauth.TOKEN_URL

GOOGLE_SHEET_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"

# Source extension (lower-case, with dot) -> Google-native type Drive converts to
# on upload when it is set as the metadata mimeType (`upload --convert`).
CONVERT_MIME_BY_EXT = {
    ".xlsx": GOOGLE_SHEET_MIME,
    ".xls": GOOGLE_SHEET_MIME,
    ".csv": GOOGLE_SHEET_MIME,
    ".ods": GOOGLE_SHEET_MIME,
    ".docx": GOOGLE_DOC_MIME,
    ".doc": GOOGLE_DOC_MIME,
    ".odt": GOOGLE_DOC_MIME,
    ".txt": GOOGLE_DOC_MIME,
    ".md": GOOGLE_DOC_MIME,
    ".pptx": GOOGLE_SLIDES_MIME,
    ".ppt": GOOGLE_SLIDES_MIME,
    ".odp": GOOGLE_SLIDES_MIME,
}

# Source Content-Type sent for the media part when converting, so Drive always
# knows the source format (a host's mimetypes table can lack .md/.odt/.ods/...).
SOURCE_MIME_BY_EXT = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".csv": "text/csv",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".odp": "application/vnd.oasis.opendocument.presentation",
}
assert set(SOURCE_MIME_BY_EXT) == set(CONVERT_MIME_BY_EXT)

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


# Shared OAuth / token-cache / 1Password logic lives in _google_oauth.py (issue #71);
# it resolves the names above/below from this module's globals at call time, so
# monkeypatching a wrapper attribute still takes effect.
log = _google_oauth.make_log("google-drive-wrapper")
die = _google_oauth.die
_normalize_label = _google_oauth.normalize_label
_field = _google_oauth.field
_op_item_fields = _google_oauth.make_op_item_fields(globals(), "op_run")
_token_cache_path, _read_cached_token, _write_cached_token = _google_oauth.make_token_cache(globals())
_load_creds_from_op = _google_oauth.make_load_creds_from_op(globals())
load_creds = _google_oauth.make_load_creds(globals())
refresh_access_token = _google_oauth.make_refresh_access_token(globals())
get_access_token = _google_oauth.make_get_access_token(globals())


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


def cmd_copy(args: argparse.Namespace) -> int:
    body: dict[str, object] = {}
    if args.name:
        body["name"] = args.name
    if args.parent_id:
        body["parents"] = [args.parent_id]

    result = api_request(
        "POST",
        f"{DRIVE_API}/files/{args.id}/copy",
        params={
            "fields": "id,name,webViewLink",
            "supportsAllDrives": "true",
        },
        payload=body,
    )
    print(json.dumps(result, indent=2))
    return 0


# Drive also answers 403 for rate limits and for a token that lacks the OAuth
# scope; those are NOT "this account cannot edit the file" and keep the stock
# structured_error remediation.
_NON_FILE_PERMISSION_403_REASONS = (
    "ratelimitexceeded",  # userRateLimitExceeded / rateLimitExceeded
    "quotaexceeded",
    "insufficientpermissions",  # missing OAuth scope (not ...FilePermissions)
    "access_token_scope_insufficient",
    "domainpolicy",
)


def _is_permission_error(message: str) -> bool:
    """True when an `api_request` RuntimeError is a Drive 403 about file access."""
    if not message.startswith("Drive API error 403"):
        return False
    lowered = message.lower()
    return not any(reason in lowered for reason in _NON_FILE_PERMISSION_403_REASONS)


def cmd_trash(args: argparse.Namespace) -> int:
    """Move a file to the trash (`trashed: true` via files.update).

    Never permanent deletion: `files.delete` is never called (and `api_request`
    refuses the DELETE verb outright).
    """
    try:
        result = api_request(
            "PATCH",
            f"{DRIVE_API}/files/{args.id}",
            params={
                "fields": "id,name,trashed",
                "supportsAllDrives": "true",
            },
            payload={"trashed": True},
        )
    except RuntimeError as e:
        if not _is_permission_error(str(e)):
            raise
        # api_request surfaces HTTP errors as RuntimeError("Drive API error
        # <code>: <body>"). A 403 here means the account cannot edit the file;
        # structured_error's stock "insufficient" branch would blame OAuth
        # scopes, so override the remediation text.
        err = structured_error(f"Permission denied: this account cannot trash file {args.id} ({e})")
        err["error_code"] = "permission_denied"
        err["suggested_action"] = (
            "This account lacks edit access to the file (Drive 403), so it cannot be trashed. "
            "Ask the owner for edit access, or use the account that owns/edits it."
        )
        print(json.dumps(err))
        return 1
    print(json.dumps(result, indent=2))
    return 0


SHARE_ROLES = ("reader", "commenter", "writer")
# One address, no list separators / display-name syntax. Deliberately strict: a
# value that is not plainly `local@domain.tld` is refused, never "fixed up".
# Local part: no whitespace, list separators or display-name syntax (an
# apostrophe, as in o'brien@, is allowed). Domain: dot-separated labels, never
# an empty one (so a@x..com and a@.com are refused).
_EMAIL_LOCAL = r"[^@\s,;:<>()\[\]\"\\]+"
_EMAIL_LABEL = r"[^@\s,;:<>()\[\]\"'\\.]+"
_EMAIL_RE = re.compile(rf"^{_EMAIL_LOCAL}@(?:{_EMAIL_LABEL}\.)+{_EMAIL_LABEL}$")
# Words that name a non-user grantee type (or, for "owner", a transfer). They are
# not emails, so they fail the email check anyway; this just gives a clear reason.
_FORBIDDEN_GRANTEES = {"anyone", "anyonewithlink", "domain", "group", "owner"}


def validate_share_request(role: str, emails: list[str]) -> tuple[list[str], str | None]:
    """Validate a share request WITHOUT touching the API.

    Returns (normalised unique emails, None) or ([], error message). The only
    grantee type ever created is `user`, so there is no type parameter to
    validate: an attempt to name `anyone` / `domain` arrives as an "email" and is
    refused here.
    """
    if role not in SHARE_ROLES:
        return [], (
            f"Refused: role must be one of {', '.join(SHARE_ROLES)} (got {role!r}). "
            "Granting or transferring ownership is not supported."
        )
    if not emails:
        return [], "Refused: at least one email address is required."
    cleaned: list[str] = []
    for raw in emails:
        email = raw.strip() if isinstance(raw, str) else ""
        if email.lower() in _FORBIDDEN_GRANTEES:
            return [], (
                f"Refused: {raw!r} is not an email address. Only individual users can be "
                "shared with: no public/anyone-with-link, domain or group sharing."
            )
        if not _EMAIL_RE.match(email):
            return [], f"Refused: {raw!r} is not a valid email address. Nothing was shared."
        if email.lower() not in (c.lower() for c in cleaned):
            cleaned.append(email)
    return cleaned, None


def cmd_permissions_list(args: argparse.Namespace) -> int:
    permissions: list[dict] = []
    page_token = None
    while True:
        params = {
            "fields": "nextPageToken,permissions(id,type,role,emailAddress,domain)",
            "supportsAllDrives": "true",
            "pageSize": "100",
        }
        if page_token:
            params["pageToken"] = page_token
        result = api_request("GET", f"{DRIVE_API}/files/{args.id}/permissions", params=params)
        if not isinstance(result, dict):
            return die("Unexpected response from permissions.list")
        for perm in result.get("permissions", []):
            permissions.append({
                key: perm.get(key) for key in ("id", "type", "role", "emailAddress", "domain")
            })
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    print(json.dumps({"permissions": permissions}, indent=2))
    return 0


def cmd_share(args: argparse.Namespace) -> int:
    """Grant reader/commenter/writer to specific email addresses (type=user only)."""
    emails, problem = validate_share_request(args.role, list(args.email or []))
    if problem:
        return die(problem)

    notify = bool(args.notify)
    message = args.message or ""
    params = {
        "supportsAllDrives": "true",
        "sendNotificationEmail": "true" if notify else "false",
        "fields": "id,type,role,emailAddress",
    }
    if notify and message:
        params["emailMessage"] = message

    shared: list[dict] = []
    for email in emails:
        try:
            result = api_request(
                "POST",
                f"{DRIVE_API}/files/{args.id}/permissions",
                params=params,
                payload={"type": "user", "role": args.role, "emailAddress": email},
            )
        except Exception as e:  # HTTP errors arrive as RuntimeError; timeouts/resets do not
            err = structured_error(f"Sharing with {email} failed: {e}")
            err["shared"] = shared
            print(json.dumps(err))
            return 1
        shared.append(result if isinstance(result, dict) else {"emailAddress": email})
    print(json.dumps({"shared": shared, "notified": notify}, indent=2))
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    file_path = args.file
    if not os.path.exists(file_path):
        return die(f"File not found: {file_path}")

    file_name = os.path.basename(file_path)
    native_mime: str | None = None
    source_mime: str | None = None
    if getattr(args, "convert", False):
        stem, ext = os.path.splitext(file_name)
        native_mime = CONVERT_MIME_BY_EXT.get(ext.lower())
        if native_mime is None:
            return die(
                f"Cannot convert '{file_name}' on upload: extension '{ext}' has no Google-native "
                f"equivalent. Convertible extensions: {', '.join(sorted(CONVERT_MIME_BY_EXT))}. "
                "Upload without convert to keep the file as-is."
            )
        source_mime = SOURCE_MIME_BY_EXT[ext.lower()]
        file_name = stem
    with open(file_path, "rb") as f:
        file_content = f.read()

    # Step 1: Create file metadata
    metadata: dict[str, object] = {"name": file_name}
    if native_mime:
        metadata["mimeType"] = native_mime
    if args.folder_id:
        metadata["parents"] = [args.folder_id]

    # Simple upload for files under 5MB, multipart for larger
    # Using simple upload with metadata via multipart
    import mimetypes

    mime_type = source_mime or mimetypes.guess_type(file_path)[0] or "application/octet-stream"

    # Build multipart body
    boundary = "gwmk_upload_boundary"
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

    # copy
    p_copy = sub.add_parser("copy")
    p_copy.add_argument("--id", required=True, help="File ID to copy")
    p_copy.add_argument("--name", default=None, help="Name for the copy (default: Drive's 'Copy of ...')")
    p_copy.add_argument("--parent-id", default=None, help="Folder ID to put the copy in")

    # trash
    p_trash = sub.add_parser("trash")
    p_trash.add_argument("--id", required=True, help="File ID to move to the trash (never deletes)")

    # permissions-list
    p_perms = sub.add_parser("permissions-list")
    p_perms.add_argument("--id", required=True, help="File ID")

    # share (type=user only; there is deliberately no --type flag)
    p_share = sub.add_parser("share")
    p_share.add_argument("--id", required=True, help="File ID")
    p_share.add_argument(
        "--email", action="append", default=[],
        help="Email address to share with (repeat for several)",
    )
    p_share.add_argument("--role", default="reader", help="reader (default), commenter or writer")
    p_share.add_argument("--notify", action="store_true", help="Send Google's notification email (default: no)")
    p_share.add_argument("--message", default="", help="Note in the notification email (only with --notify)")

    # upload
    p_upload = sub.add_parser("upload")
    p_upload.add_argument("--file", required=True, help="Local file path to upload")
    p_upload.add_argument("--folder-id", default=None, help="Target folder ID")
    p_upload.add_argument(
        "--convert", action="store_true",
        help="Convert to a native Google Sheet/Doc/Slides (xlsx/xls/csv/ods, docx/doc/odt/txt/md, "
             "pptx/ppt/odp); the name drops the source extension. Unmapped extensions are an error.",
    )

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
        if args.command == "copy":
            return cmd_copy(args)
        if args.command == "trash":
            return cmd_trash(args)
        if args.command == "permissions-list":
            return cmd_permissions_list(args)
        if args.command == "share":
            return cmd_share(args)
        if args.command == "upload":
            return cmd_upload(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
