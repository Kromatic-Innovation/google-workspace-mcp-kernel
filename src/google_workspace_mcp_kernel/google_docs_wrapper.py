#!/usr/bin/env python3
"""Minimal Google Docs wrapper.

Capabilities:
- get: Get document metadata and full text content by document ID
- create: Create a new Google Doc with title and optional initial body text
- append: Append text to the end of an existing document
- replace: Replace every match of a string (one replaceAllText batchUpdate)
- insert: Insert text at a character index or after a heading (insertText)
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
  python3 scripts/google_docs_wrapper.py replace --doc-id DOC_ID --find '{{date}}' --replace '2026-12-04'
  python3 scripts/google_docs_wrapper.py insert --doc-id DOC_ID --text 'New text' --after-heading 'Summary'
  python3 scripts/google_docs_wrapper.py search --query 'meeting notes'
  python3 scripts/google_docs_wrapper.py list --limit 10
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_docs_wrapper`.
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
    # `google_workspace_mcp_kernel.google_docs_wrapper`.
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

DOCS_API = "https://docs.googleapis.com/v1"
DRIVE_API = "https://www.googleapis.com/drive/v3"
TOKEN_URL = _google_oauth.TOKEN_URL

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


# Shared OAuth / token-cache / 1Password logic lives in _google_oauth.py (issue #71);
# it resolves the names above/below from this module's globals at call time, so
# monkeypatching a wrapper attribute still takes effect.
log = _google_oauth.make_log("google-docs-wrapper")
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


HEADING_STYLES = frozenset(f"HEADING_{n}" for n in range(1, 7))


def find_heading_end_index(doc: dict, text: str) -> int | None:
    """End index of the first heading paragraph whose text matches, else None.

    A heading is a paragraph whose namedStyleType is HEADING_1..HEADING_6; body
    paragraphs with the same text never match. Text is compared with the
    trailing newline and surrounding whitespace stripped. The returned value is
    the paragraph's ``endIndex`` (one past its trailing newline).
    """
    wanted = text.strip()
    for element in doc.get("body", {}).get("content", []):
        paragraph = element.get("paragraph")
        if not paragraph:
            continue
        style = paragraph.get("paragraphStyle", {}).get("namedStyleType")
        if style not in HEADING_STYLES:
            continue
        runs = "".join(
            pe.get("textRun", {}).get("content", "") for pe in paragraph.get("elements", [])
        )
        if runs.strip() == wanted:
            return element.get("endIndex", 1)
    return None


def _utf16_len(text: str) -> int:
    """Docs indexes count UTF-16 code units, not Python code points."""
    return len(text.encode("utf-16-le")) // 2


def after_heading_requests(doc: dict, heading_end: int, text: str) -> tuple[int, list[dict]]:
    """Requests that add ``text`` as its own NORMAL_TEXT paragraph(s) after a heading.

    Inserting bare text at the heading's end index would glue it onto the start
    of the next paragraph (or, for a heading that ends the document, onto the
    heading line itself). So the text always gets a paragraph break, and the new
    paragraph(s) are reset to NORMAL_TEXT so they do not inherit a heading style.

    Returns ``(new paragraph start index, requests)``.
    """
    body = text[:-1] if text.endswith("\n") else text
    last = get_end_index(doc) + 1  # endIndex of the final body paragraph
    if heading_end < last:
        # Insert at the start of the next paragraph: "<body>\n" becomes a new
        # paragraph ending right before it.
        location, inserted = heading_end, body + "\n"
        span = _utf16_len(inserted)
    else:
        # The heading ends the document; Docs refuses an insert at the segment's
        # final index, so split just before the heading's own newline.
        location, inserted = heading_end - 1, "\n" + body
        span = max(_utf16_len(body), 1)
    start = heading_end
    return start, [
        {"insertText": {"location": {"index": location}, "text": inserted}},
        {
            "updateParagraphStyle": {
                "range": {"startIndex": start, "endIndex": start + span},
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        },
    ]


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


def cmd_replace(args: argparse.Namespace) -> int:
    if not args.doc_id:
        return die("replace requires --doc-id")
    if not args.find:
        return die("replace requires a non-empty --find")
    replace = args.replace if args.replace is not None else ""

    batch_url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}:batchUpdate"
    requests = [
        {
            "replaceAllText": {
                "containsText": {"text": args.find, "matchCase": bool(args.match_case)},
                "replaceText": replace,
            }
        }
    ]
    resp = api_request("POST", batch_url, payload={"requests": requests})
    replies = resp.get("replies") or [{}]
    changed = (replies[0].get("replaceAllText") or {}).get("occurrencesChanged", 0)

    result: dict = {
        "documentId": args.doc_id,
        "occurrencesChanged": changed,
        "status": "ok",
    }
    if not changed:
        result["warning"] = f"No matches found for {args.find!r}; document unchanged."
    print(json.dumps(result, indent=2))
    return 0


def cmd_insert(args: argparse.Namespace) -> int:
    if not args.doc_id:
        return die("insert requires --doc-id")
    if not args.text:
        return die("insert requires --text")
    if (args.index is None) == (args.after_heading is None):
        return die("insert requires exactly one of --index or --after-heading")

    doc_url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}"
    doc = api_request("GET", doc_url)
    end_index = get_end_index(doc)

    if args.index is not None:
        index = args.index
        if index < 1 or index > end_index:
            return die(
                f"index {index} is out of range: valid indexes are 1 to the "
                f"document's end index {end_index}"
            )
        requests = [{"insertText": {"location": {"index": index}, "text": args.text}}]
    else:
        found = find_heading_end_index(doc, args.after_heading)
        if found is None:
            return die(f"No heading found with text {args.after_heading!r}")
        index, requests = after_heading_requests(doc, found, args.text)

    batch_url = f"{DOCS_API}/documents/{urllib.parse.quote(args.doc_id, safe='')}:batchUpdate"
    api_request("POST", batch_url, payload={"requests": requests})

    result = {
        "documentId": args.doc_id,
        "insertedAt": index,
        "inserted": len(args.text),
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

    p_replace = sub.add_parser("replace")
    p_replace.add_argument("--doc-id", required=True, help="Document ID")
    p_replace.add_argument("--find", required=True, help="Text to find")
    p_replace.add_argument("--replace", required=True, help="Replacement text (may be empty)")
    p_replace.add_argument(
        "--match-case", action=argparse.BooleanOptionalAction, default=True,
        help="Case-sensitive match (default: true)",
    )

    p_insert = sub.add_parser("insert")
    p_insert.add_argument("--doc-id", required=True, help="Document ID")
    p_insert.add_argument("--text", required=True, help="Text to insert")
    p_insert.add_argument("--index", type=int, help="Character index to insert at")
    p_insert.add_argument("--after-heading", help="Insert after the first heading with this text")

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
        if args.command == "replace":
            return cmd_replace(args)
        if args.command == "insert":
            return cmd_insert(args)
        if args.command == "search":
            return cmd_search(args)
        if args.command == "list":
            return cmd_list(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
