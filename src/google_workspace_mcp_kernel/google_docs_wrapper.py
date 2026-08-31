#!/usr/bin/env python3
"""Minimal Google Docs wrapper.

Capabilities:
- get: Get document metadata and full text content by document ID
- create: Create a new Google Doc with title and optional initial body text
- append: Append text to the end of an existing document
- search: Search for documents by name/content (uses Drive API)
- list: List recent documents (uses Drive API with mimeType filter)

Auth: Same OAuth pattern as other Google wrappers (1Password).
Scopes:
- https://www.googleapis.com/auth/documents (Docs API)
- https://www.googleapis.com/auth/drive.readonly (search/list via Drive API)

Examples:
  python3 scripts/google_docs_wrapper.py get --doc-id DOC_ID
  python3 scripts/google_docs_wrapper.py create --title 'Meeting Notes'
  python3 scripts/google_docs_wrapper.py create --title 'Draft' --body 'Initial content here.'
  python3 scripts/google_docs_wrapper.py append --doc-id DOC_ID --text 'Appended paragraph.'
  python3 scripts/google_docs_wrapper.py search --query 'meeting notes'
  python3 scripts/google_docs_wrapper.py list --limit 10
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
    # `google_workspace_mcp_kernel.google_docs_wrapper`.
    from .google_auth_errors import structured_error
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_docs_wrapper`.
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

DOCS_API = "https://docs.googleapis.com/v1"
DRIVE_API = "https://www.googleapis.com/drive/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[google-docs-wrapper] {message}", file=sys.stderr, flush=True)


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
        candidates = [field.get("id"), field.get("label"), field.get("title"), field.get("purpose")]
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
) -> dict:
    """Make an authenticated API request. URL must be a full URL."""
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
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")
        if e.code == 403:
            if "missing_scope" in body_text.lower():
                log(
                    f"Docs API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://www.googleapis.com/auth/documents"
                )
            else:
                log(
                    f"Docs API returned 403 (permission denied) for account {_active_account}. "
                    "The document may not be shared with this Google account."
                )
        raise RuntimeError(f"API error {e.code}: {body_text}")


# --- Helpers ---

def extract_text(doc: dict) -> str:
    """Extract plain text from a Google Docs document body."""
    body = doc.get("body", {})
    content = body.get("content", [])
    parts: list[str] = []
    for element in content:
        paragraph = element.get("paragraph")
        if paragraph:
            for pe in paragraph.get("elements", []):
                text_run = pe.get("textRun")
                if text_run:
                    parts.append(text_run.get("content", ""))
    return "".join(parts)


def get_end_index(doc: dict) -> int:
    """Get the end index of the document body (for appending)."""
    body = doc.get("body", {})
    content = body.get("content", [])
    if content:
        last = content[-1]
        return last.get("endIndex", 1) - 1
    return 1


# --- Commands ---

def cmd_get(args: argparse.Namespace) -> int:
    url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}"
    doc = api_request("GET", url)
    text = extract_text(doc)
    result = {
        "documentId": doc.get("documentId"),
        "title": doc.get("title"),
        "revisionId": doc.get("revisionId"),
        "text": text,
    }
    print(json.dumps(result, indent=2))
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    if not args.title:
        return die("create requires --title")

    # Step 1: Create the document
    url = f"{DOCS_API}/documents"
    doc = api_request("POST", url, payload={"title": args.title})
    doc_id = doc.get("documentId", "")

    # Step 2: If body text provided, insert it
    if args.body:
        batch_url = f"{DOCS_API}/documents/{urllib.parse.quote(doc_id, safe='')}:batchUpdate"
        requests = [
            {
                "insertText": {
                    "location": {"index": 1},
                    "text": args.body,
                }
            }
        ]
        api_request("POST", batch_url, payload={"requests": requests})

    result = {
        "documentId": doc_id,
        "title": doc.get("title"),
        "url": f"https://docs.google.com/document/d/{doc_id}/edit",
    }
    print(json.dumps(result, indent=2))
    return 0


def cmd_append(args: argparse.Namespace) -> int:
    if not args.doc_id:
        return die("append requires --doc-id")
    if not args.text:
        return die("append requires --text")

    # Get the document to find the end index
    doc_url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}"
    doc = api_request("GET", doc_url)
    end_index = get_end_index(doc)

    # Ensure text starts with a newline for clean separation
    text = args.text
    if end_index > 1 and not text.startswith("\n"):
        text = "\n" + text

    batch_url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}:batchUpdate"
    requests = [
        {
            "insertText": {
                "location": {"index": end_index},
                "text": text,
            }
        }
    ]
    api_request("POST", batch_url, payload={"requests": requests})

    result = {
        "documentId": args.doc_id,
        "appended": len(text),
        "status": "ok",
    }
    print(json.dumps(result, indent=2))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    if not args.query:
        return die("search requires --query")

    # Use Drive API to search for Google Docs by name/content
    q_parts = [
        "mimeType='application/vnd.google-apps.document'",
        f"fullText contains '{args.query}'",
        "trashed=false",
    ]
    params = {
        "q": " and ".join(q_parts),
        "fields": "files(id,name,modifiedTime,owners,webViewLink)",
        "orderBy": "modifiedTime desc",
        "pageSize": str(args.limit),
    }
    url = f"{DRIVE_API}/files"
    data = api_request("GET", url, params=params)
    files = data.get("files", [])
    results = []
    for f in files:
        results.append({
            "documentId": f.get("id"),
            "title": f.get("name"),
            "modifiedTime": f.get("modifiedTime"),
            "url": f.get("webViewLink"),
        })
    print(json.dumps(results, indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    # NOTE: drop-by-default allowlist (Drive API `fields=`). See
    # google_drive_wrapper.cmd_list for the rationale. Audit: voltaire#178
    # follow-up tracking issue.
    params = {
        "q": "mimeType='application/vnd.google-apps.document' and trashed=false",
        "fields": "files(id,name,modifiedTime,owners,webViewLink)",
        "orderBy": "modifiedTime desc",
        "pageSize": str(args.limit),
    }
    url = f"{DRIVE_API}/files"
    data = api_request("GET", url, params=params)
    files = data.get("files", [])
    results = []
    for f in files:
        results.append({
            "documentId": f.get("id"),
            "title": f.get("name"),
            "modifiedTime": f.get("modifiedTime"),
            "url": f.get("webViewLink"),
        })
    print(json.dumps(results, indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Minimal Google Docs wrapper")
    p.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_get = sub.add_parser("get")
    p_get.add_argument("--doc-id", required=True, help="Document ID")

    p_create = sub.add_parser("create")
    p_create.add_argument("--title", required=True, help="Document title")
    p_create.add_argument("--body", help="Initial body text")

    p_append = sub.add_parser("append")
    p_append.add_argument("--doc-id", required=True, help="Document ID")
    p_append.add_argument("--text", required=True, help="Text to append")

    p_search = sub.add_parser("search")
    p_search.add_argument("--query", required=True, help="Search query")
    p_search.add_argument("--limit", type=int, default=10, help="Max results")

    p_list = sub.add_parser("list")
    p_list.add_argument("--limit", type=int, default=10, help="Max results")

    return p


def main() -> int:
    global _active_account
    args = parser().parse_args()
    _active_account = getattr(args, "account", "1")
    try:
        if args.command == "get":
            return cmd_get(args)
        if args.command == "create":
            return cmd_create(args)
        if args.command == "append":
            return cmd_append(args)
        if args.command == "search":
            return cmd_search(args)
        if args.command == "list":
            return cmd_list(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
