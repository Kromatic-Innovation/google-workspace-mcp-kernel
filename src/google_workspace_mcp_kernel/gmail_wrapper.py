#!/usr/bin/env python3
"""Minimal Gmail wrapper.

Capabilities:
- list messages
- get message
- get attachment
- list labels
- add/remove labels
- create a label
- create a new draft
- delete a draft
- create a reply draft
- send a new email or reply-all (for explicitly authorized workflows)
- send a new email with attachment

Secrets are loaded from 1Password via op:// URIs. 1Password items in
"Agent Tools" vault:
- "Google OAuth Client" → client-id, client-secret
- "Google OAuth Credentials" → refresh-token (account 1)
- "Google OAuth Credentials 2" → refresh-token (account 2)

Defaults:
- user id: me

Examples:
  python3 scripts/gmail_wrapper.py labels
  python3 scripts/gmail_wrapper.py list --query 'in:inbox newer_than:7d' --limit 10
  python3 scripts/gmail_wrapper.py get --id <message_id>
  python3 scripts/gmail_wrapper.py thread --id <message_id>
  python3 scripts/gmail_wrapper.py label-create --name claw-spam
  python3 scripts/gmail_wrapper.py label-add --id <message_id> --labels follow-up
  python3 scripts/gmail_wrapper.py label-remove --id <message_id> --labels INBOX
  python3 scripts/gmail_wrapper.py draft-new --to someone@example.com --subject 'Hello' --body 'Hi there'
  python3 scripts/gmail_wrapper.py draft-delete --id <draft_id>
  python3 scripts/gmail_wrapper.py draft-reply --id <message_id> --body 'Thanks — sounds good.'
  python3 scripts/gmail_wrapper.py draft-reply-all --id <message_id> --body 'Thanks everyone.'
  python3 scripts/gmail_wrapper.py send-reply-all --id <message_id> --body 'Thanks everyone.'
  python3 scripts/gmail_wrapper.py get-attachment --message-id <msg_id> --attachment-id <att_id>
  python3 scripts/gmail_wrapper.py send-with-attachment --to someone@example.com --subject 'See attached' --body 'Here you go.' --attachment-path /tmp/report.pdf
"""

from __future__ import annotations

import argparse
import base64
import email
import email.message
import email.policy
import email.utils
import json
import mimetypes
import os
import urllib.error
import urllib.parse
import urllib.request
from email import encoders
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html.parser import HTMLParser

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.gmail_wrapper`.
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
    # `google_workspace_mcp_kernel.gmail_wrapper`.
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


USER_ID = os.environ.get("GMAIL_USER_ID", "me")
SELF_EMAILS = {s.strip().lower() for s in os.environ.get("GMAIL_SELF_EMAILS", "").split(",") if s.strip()}
GMAIL_API = f"https://gmail.googleapis.com/gmail/v1/users/{USER_ID}"
TOKEN_URL = _google_oauth.TOKEN_URL

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


# Shared OAuth / token-cache / 1Password logic lives in _google_oauth.py (issue #71);
# it resolves the names above/below from this module's globals at call time, so
# monkeypatching a wrapper attribute still takes effect.
log = _google_oauth.make_log("gmail-wrapper")
die = _google_oauth.die
_normalize_label = _google_oauth.normalize_label
_field = _google_oauth.field
_op_item_fields = _google_oauth.make_op_item_fields(globals(), "op_run")
_token_cache_path, _read_cached_token, _write_cached_token = _google_oauth.make_token_cache(globals())
_load_creds_from_op = _google_oauth.make_load_creds_from_op(globals())
load_creds = _google_oauth.make_load_creds(globals())
refresh_access_token = _google_oauth.make_refresh_access_token(globals())
get_access_token = _google_oauth.make_get_access_token(globals())


def cmd_token(_args: argparse.Namespace) -> int:
    """Emit a JSON object with the freshly refreshed access token and its
    `expires_in` (seconds). Used by callers that want to talk to the Gmail
    REST API directly and only need this wrapper for the OAuth/1Password
    handshake (see voltaire/src/gmail.ts).
    """
    data = refresh_access_token()
    out = {
        "access_token": data["access_token"],
        "expires_in": int(data.get("expires_in", 3600)),
        "token_type": data.get("token_type", "Bearer"),
    }
    print(json.dumps(out))
    return 0


def api_request(method: str, path: str, params: dict | None = None, payload: dict | None = None) -> dict:
    token = get_access_token()
    url = GMAIL_API + path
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
        body = e.read().decode(errors="replace")
        if e.code == 403:
            if "missing_scope" in body.lower():
                log(
                    f"Gmail API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://mail.google.com/"
                )
            else:
                log(
                    f"Gmail API returned 403 (permission denied) for account {_active_account}. "
                    "The mailbox may not be accessible with this Google account."
                )
        raise RuntimeError(f"Gmail API error {e.code}: {body}")


def header_map(message: dict) -> dict[str, str]:
    headers = {}
    for h in message.get("payload", {}).get("headers", []):
        name = h.get("name")
        value = h.get("value")
        if name and value:
            headers[name.lower()] = value
    return headers


def parse_addresses(value: str | None) -> list[str]:
    if not value:
        return []
    return [addr for _name, addr in email.utils.getaddresses([value]) if addr]


def dedupe_preserve(items: list[str]) -> list[str]:
    seen = set()
    out = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def message_summary(detail: dict) -> dict:
    headers = header_map(detail)
    return {
        "id": detail.get("id"),
        "threadId": detail.get("threadId"),
        "from": headers.get("from"),
        "to": headers.get("to"),
        "cc": headers.get("cc"),
        "subject": headers.get("subject"),
        "date": headers.get("date"),
        "snippet": detail.get("snippet"),
        "labelIds": detail.get("labelIds", []),
    }


DEFAULT_MAX_BODY_CHARS = 20000

# Tags whose start or end marks a line break in the plain-text rendering.
_HTML_BLOCK_TAGS = {
    "br", "p", "div", "li", "tr", "table", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "ul", "ol",
}
# Elements whose text is never body content. `head` is deliberately absent:
# its only text-bearing children are already listed, and an unclosed <head>
# would otherwise swallow the whole body.
_HTML_SKIP_TAGS = {"script", "style", "title"}


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            # A stray unclosed skip tag must not hide the body. (An unclosed
            # <script>/<style> — and, on newer Pythons, <title> — swallows the
            # rest of the document as raw text, as it does in a browser, so
            # the parser never reports <body> in that case.)
            self._skip_depth = 0
        elif tag in _HTML_SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _HTML_BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in _HTML_SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in _HTML_BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self.chunks.append(data)


def html_to_text(html_text: str) -> str:
    """Strip tags from HTML with the stdlib parser and tidy the whitespace."""
    parser = _HTMLTextExtractor()
    parser.feed(html_text)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.chunks).splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _part_header(part: dict, name: str) -> str | None:
    for h in part.get("headers", []) or []:
        if (h.get("name") or "").lower() == name:
            return h.get("value")
    return None


def _decode_part_data(part: dict) -> str | None:
    """Decode a part's base64url body using its declared charset."""
    data = (part.get("body") or {}).get("data")
    if not data:
        return None
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    charset = "utf-8"
    content_type = _part_header(part, "content-type")
    if content_type:
        probe = email.message.Message()
        probe["Content-Type"] = content_type
        charset = probe.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def extract_bodies(payload: dict) -> dict:
    """Walk a Gmail MIME payload tree and return its readable content.

    Returns `{text, html, attachments}`: `text` is the decoded `text/plain`
    content, or the tag-stripped `text/html` when the message has no plain
    part; `html` is the decoded `text/html` content (empty when absent); and
    `attachments` lists `{filename, mimeType, size, attachmentId}` for every
    part that carries a filename.
    """
    plain: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict] = []

    def walk(part: dict) -> None:
        mime_type = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        if part.get("filename"):
            attachments.append({
                "filename": part["filename"],
                "mimeType": part.get("mimeType"),
                "size": body.get("size", 0),
                "attachmentId": body.get("attachmentId"),
            })
        elif mime_type == "text/plain":
            decoded = _decode_part_data(part)
            if decoded is not None:
                plain.append(decoded)
        elif mime_type == "text/html":
            decoded = _decode_part_data(part)
            if decoded is not None:
                html_parts.append(decoded)
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload or {})
    html_text = "\n".join(html_parts)
    text = "\n".join(plain) if plain else (html_to_text(html_text) if html_text else "")
    return {"text": text, "html": html_text, "attachments": attachments}


def cap_body(text: str, max_chars: int) -> tuple[str, bool]:
    """Cut `text` to `max_chars` (no cap when `max_chars` <= 0)."""
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars], True
    return text, False


def find_label_ids(label_names: list[str]) -> list[str]:
    labels = api_request("GET", "/labels").get("labels", [])
    lookup = {}
    for label in labels:
        lookup[label["id"].lower()] = label["id"]
        lookup[label["name"].lower()] = label["id"]
    result = []
    missing = []
    for name in label_names:
        label_id = lookup.get(name.lower())
        if label_id:
            result.append(label_id)
        else:
            missing.append(name)
    if missing:
        raise RuntimeError(f"Unknown label(s): {', '.join(missing)}")
    return result


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def ensure_re_subject(subject: str) -> str:
    if subject.lower().startswith("re:"):
        return subject
    return f"Re: {subject}"


# Gmail caps a raw message at about 25 MB; leave headroom for the body.
MAX_ATTACHMENT_BYTES = 24 * 1024 * 1024


def check_attachments(paths: list[str] | None) -> None:
    """Fail fast — before any API call — on a missing file or an oversize total."""
    if not paths:
        return
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise RuntimeError(f"Attachment file not found: {', '.join(missing)}")
    total = sum(os.path.getsize(p) for p in paths)
    if total > MAX_ATTACHMENT_BYTES:
        raise RuntimeError(
            f"Attachments total {total} bytes, over the {MAX_ATTACHMENT_BYTES}-byte (24 MB) limit "
            "(Gmail's raw-message limit is about 25 MB)"
        )


def add_attachments(msg: EmailMessage, paths: list[str] | None) -> None:
    """Attach each local file as a MIME part with a guessed content type."""
    for path in paths or []:
        mime_type, _ = mimetypes.guess_type(path)
        if mime_type is None:
            mime_type = "application/octet-stream"
        main_type, sub_type = mime_type.split("/", 1)
        with open(path, "rb") as f:
            data = f.read()
        msg.add_attachment(data, maintype=main_type, subtype=sub_type, filename=os.path.basename(path))


def draft_new(
    to: str,
    subject: str,
    body: str,
    body_html: str | None = None,
    attachments: list[str] | None = None,
) -> dict:
    check_attachments(attachments)
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    add_attachments(msg, attachments)
    return api_request("POST", "/drafts", payload={"message": {"raw": b64url(msg.as_bytes())}})


def draft_delete(draft_id: str) -> dict:
    """Permanently delete a draft (Gmail `users.drafts.delete`).

    The API returns an empty 200 body on success; `api_request` already maps an
    empty body to `{}`, so we return a small synthetic confirmation instead of
    that bare dict for a more useful CLI/JSON result.
    """
    api_request("DELETE", f"/drafts/{draft_id}")
    return {"id": draft_id, "deleted": True}


def _draft_request(method: str, draft_id: str, params: dict | None = None, payload: dict | None = None) -> dict:
    """Call /drafts/{id}, turning Gmail's 404 into a clear not-found error."""
    try:
        return api_request(method, f"/drafts/{draft_id}", params=params, payload=payload)
    except RuntimeError as e:
        if str(e).startswith("Gmail API error 404"):
            raise RuntimeError(f"Draft not found: {draft_id}") from e
        raise


def _draft_fields(draft: dict) -> dict:
    message = draft.get("message", {})
    headers = header_map(message)
    return {
        "draft_id": draft.get("id"),
        "message_id": message.get("id"),
        "threadId": message.get("threadId"),
        "to": headers.get("to"),
        "subject": headers.get("subject"),
        "snippet": message.get("snippet"),
    }


def draft_list(query: str = "", limit: int = 20) -> list[dict]:
    """List drafts (newest first), one metadata read per draft."""
    params: dict = {"maxResults": limit}
    if query:
        params["q"] = query
    drafts = api_request("GET", "/drafts", params=params).get("drafts", [])
    out = []
    for item in drafts[:limit]:
        draft = _draft_request("GET", item["id"], params={"format": "metadata"})
        out.append(_draft_fields(draft))
    return out


def draft_get(draft_id: str) -> dict:
    """One draft: list fields plus cc, bcc and decoded body_text."""
    draft = _draft_request("GET", draft_id, params={"format": "full"})
    headers = header_map(draft.get("message", {}))
    out = _draft_fields(draft)
    out["cc"] = headers.get("cc")
    out["bcc"] = headers.get("bcc")
    out["body_text"] = extract_bodies(draft.get("message", {}).get("payload", {}))["text"]
    return out


# Headers that describe the MIME structure; rebuilt, never copied, on update.
_STRUCTURE_HEADERS = {"content-type", "content-transfer-encoding", "mime-version"}


def draft_update(
    draft_id: str,
    body: str | None = None,
    subject: str | None = None,
    to: str | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    body_html: str | None = None,
) -> dict:
    """Replace a draft's content in place (Gmail `users.drafts.update`).

    Reads the current draft as raw MIME and rebuilds it: every existing
    header (In-Reply-To, References and the rest) is copied, then each field
    that is not None overrides its current value (an empty string clears
    to/cc/bcc/subject). The draft keeps its threadId and its attachments.

    When `body` is given without `body_html`, an existing HTML part is
    DROPPED rather than kept: Gmail displays the HTML part, so keeping it
    would show the old text. Pass `body_html` to keep an HTML part.
    """
    current = _draft_request("GET", draft_id, params={"format": "raw"})
    message = current.get("message", {})
    raw = message.get("raw", "")
    original = email.message_from_bytes(
        base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), policy=email.policy.default
    )

    overrides = {"to": to, "cc": cc, "bcc": bcc, "subject": subject}
    msg = EmailMessage()
    for name, value in original.items():
        key = name.lower()
        if key in _STRUCTURE_HEADERS or (key in overrides and overrides[key] is not None):
            continue
        msg[name] = str(value)
    for key, value in overrides.items():
        if value:
            msg[key.capitalize()] = value

    plain_part = original.get_body(("plain",))
    html_part = original.get_body(("html",))
    plain = body if body is not None else (plain_part.get_content() if plain_part else None)
    if body_html is not None:
        html = body_html or None
    elif body is None and html_part is not None:
        html = html_part.get_content()
    else:
        html = None
    if plain is None and html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(plain or "")
        if html:
            msg.add_alternative(html, subtype="html")

    # Carry attachments over. An inline part (one with a Content-ID, e.g. an
    # image the HTML references as cid:...) keeps its Content-ID and inline
    # disposition, and goes back into multipart/related beside the HTML part
    # when there is one, so the cid: reference still resolves.
    # Walk every leaf (iter_attachments() misses parts nested inside
    # multipart/related), skipping only the two body parts read above.
    html_container = msg.get_body(("html",)) if html else None
    body_parts = [p for p in (plain_part, html_part) if p is not None]
    for part in original.walk():
        if part.is_multipart() or any(part is b for b in body_parts):
            continue
        content = part.get_content()
        if isinstance(content, str):
            content = content.encode(part.get_content_charset() or "utf-8")
        kwargs = {
            "maintype": part.get_content_maintype(),
            "subtype": part.get_content_subtype(),
            "filename": part.get_filename(),
            "disposition": part.get_content_disposition() or "attachment",
        }
        cid = part.get("Content-ID")
        if cid:
            kwargs["cid"] = cid
        if cid and html_container is not None:
            html_container.add_related(content, **kwargs)
        else:
            msg.add_attachment(content, **kwargs)

    payload = {"id": draft_id, "message": {"raw": b64url(msg.as_bytes())}}
    if message.get("threadId"):
        payload["message"]["threadId"] = message["threadId"]
    return _draft_request("PUT", draft_id, payload=payload)


def send_new(to: str, subject: str, body: str, body_html: str | None = None) -> dict:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    return api_request("POST", "/messages/send", payload={"raw": b64url(msg.as_bytes())})


def set_reply_threading_headers(msg: EmailMessage, parent_headers: dict[str, str]) -> None:
    """Set In-Reply-To and References on a reply to the parent message.

    RFC 5322 §3.6.4: `In-Reply-To` is the parent's `Message-ID`, and
    `References` is the parent's `References` (or, failing that, its
    `In-Reply-To`) followed by the parent's `Message-ID` — the whole chain,
    not just the parent.
    """
    parent_id = parent_headers.get("message-id")
    if not parent_id:
        return
    msg["In-Reply-To"] = parent_id
    chain = parent_headers.get("references") or parent_headers.get("in-reply-to") or ""
    chain_ids = chain.split()
    if parent_id not in chain_ids:
        chain_ids.append(parent_id)
    msg["References"] = " ".join(chain_ids)


def draft_reply(
    message_id: str,
    body: str,
    body_html: str | None = None,
    attachments: list[str] | None = None,
) -> dict:
    check_attachments(attachments)
    original = api_request("GET", f"/messages/{message_id}", params={"format": "full"})
    headers = header_map(original)
    to_addr = headers.get("reply-to") or headers.get("from")
    subject = ensure_re_subject(headers.get("subject", "(no subject)"))

    msg = EmailMessage()
    msg["To"] = to_addr
    msg["Subject"] = subject
    set_reply_threading_headers(msg, headers)
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    add_attachments(msg, attachments)

    payload = {
        "message": {
            "threadId": original.get("threadId"),
            "raw": b64url(msg.as_bytes()),
        }
    }
    return api_request("POST", "/drafts", payload=payload)


def build_reply_all_message(
    message_id: str,
    body: str,
    allow_self: bool = False,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
) -> tuple[dict, dict]:
    check_attachments(attachments)
    original = api_request("GET", f"/messages/{message_id}", params={"format": "full"})
    headers = header_map(original)
    subject = ensure_re_subject(headers.get("subject", "(no subject)"))

    to_list = parse_addresses(headers.get("reply-to") or headers.get("from"))
    cc_list = parse_addresses(headers.get("to")) + parse_addresses(headers.get("cc"))

    if not allow_self:
        to_list = [a for a in to_list if a.lower() not in SELF_EMAILS]
        cc_list = [a for a in cc_list if a.lower() not in SELF_EMAILS and a.lower() not in {x.lower() for x in to_list}]

    # Add extra CC recipients from --cc parameter
    if cc:
        extra_cc = [addr.strip() for addr in cc.split(",") if addr.strip()]
        cc_list.extend(extra_cc)

    # BCC recipients
    bcc_list: list[str] = []
    if bcc:
        bcc_list = [addr.strip() for addr in bcc.split(",") if addr.strip()]

    msg = EmailMessage()
    if to_list:
        msg["To"] = ", ".join(dedupe_preserve(to_list))
    if cc_list:
        msg["Cc"] = ", ".join(dedupe_preserve(cc_list))
    if bcc_list:
        msg["Bcc"] = ", ".join(dedupe_preserve(bcc_list))
    msg["Subject"] = subject
    set_reply_threading_headers(msg, headers)
    msg.set_content(body)
    add_attachments(msg, attachments)

    return original, msg


def draft_reply_all(
    message_id: str,
    body: str,
    allow_self: bool = False,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
) -> dict:
    original, msg = build_reply_all_message(
        message_id, body, allow_self=allow_self, cc=cc, bcc=bcc, attachments=attachments,
    )
    payload = {
        "message": {
            "threadId": original.get("threadId"),
            "raw": b64url(msg.as_bytes()),
        }
    }
    return api_request("POST", "/drafts", payload=payload)


def send_reply_all(message_id: str, body: str, allow_self: bool = False, cc: str | None = None, bcc: str | None = None) -> dict:
    original, msg = build_reply_all_message(message_id, body, allow_self=allow_self, cc=cc, bcc=bcc)
    payload = {
        "threadId": original.get("threadId"),
        "raw": b64url(msg.as_bytes()),
    }
    return api_request("POST", "/messages/send", payload=payload)


def find_attachment_part(parts: list[dict], attachment_id: str) -> dict | None:
    """Recursively search message parts for a part matching the attachment ID."""
    for part in parts:
        body = part.get("body", {})
        if body.get("attachmentId") == attachment_id:
            return part
        # Recurse into nested parts (e.g. multipart/mixed)
        nested = part.get("parts", [])
        if nested:
            found = find_attachment_part(nested, attachment_id)
            if found:
                return found
    return None


def get_attachment(message_id: str, attachment_id: str) -> dict:
    """Download an attachment and return its data with metadata."""
    # Fetch the attachment data
    data = api_request(
        "GET",
        f"/messages/{message_id}/attachments/{attachment_id}",
    )
    # Fetch the message to find filename and mimeType from the part headers
    message = api_request("GET", f"/messages/{message_id}", params={"format": "full"})
    parts = message.get("payload", {}).get("parts", [])
    part = find_attachment_part(parts, attachment_id)
    filename = None
    mime_type = None
    if part:
        filename = part.get("filename")
        mime_type = part.get("mimeType")
    return {
        "data": data.get("data", ""),
        "size": data.get("size", 0),
        "filename": filename,
        "mimeType": mime_type,
    }


def safe_attachment_filename(filename: str | None) -> str:
    """A bare file name with no path separators, safe to join onto a directory."""
    name = (filename or "").replace("/", "_").replace("\\", "_").replace("\x00", "")
    name = name.strip()
    if name in ("", ".", ".."):
        name = "attachment"
    return name


def save_attachment(message_id: str, attachment_id: str, save_dir: str) -> dict:
    """Download an attachment into `save_dir`; return {path, size, mimeType}.

    The file keeps its original name with path separators replaced, so it
    always lands inside `save_dir`. An existing file is never overwritten:
    `name-1.ext`, `name-2.ext`, ... are tried instead.
    """
    info = get_attachment(message_id, attachment_id)
    data = info.get("data") or ""
    content = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))

    os.makedirs(save_dir, exist_ok=True)
    base_dir = os.path.realpath(save_dir)
    name = safe_attachment_filename(info.get("filename"))
    stem, ext = os.path.splitext(name)
    if not stem:
        stem, ext = name, ""
    for n in range(0, 10000):
        candidate = name if n == 0 else f"{stem}-{n}{ext}"
        path = os.path.join(base_dir, candidate)
        if os.path.dirname(os.path.realpath(path)) != base_dir:
            raise RuntimeError(f"Refusing to write attachment outside {base_dir}: {candidate}")
        try:
            # "xb": create only — never overwrite, even if a file appears meanwhile.
            with open(path, "xb") as f:
                f.write(content)
        except FileExistsError:
            continue
        return {"path": path, "size": len(content), "mimeType": info.get("mimeType")}
    raise RuntimeError(f"Could not find a free file name for {name} in {base_dir}")


def send_with_attachment(
    to: str,
    subject: str,
    body: str,
    attachment_path: str,
    attachment_name: str | None = None,
) -> dict:
    """Send a new email with a file attachment."""
    if not os.path.isfile(attachment_path):
        raise RuntimeError(f"Attachment file not found: {attachment_path}")

    if attachment_name is None:
        attachment_name = os.path.basename(attachment_path)

    mime_type, _ = mimetypes.guess_type(attachment_path)
    if mime_type is None:
        mime_type = "application/octet-stream"
    main_type, sub_type = mime_type.split("/", 1)

    msg = MIMEMultipart()
    msg["To"] = to
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain"))

    with open(attachment_path, "rb") as f:
        attachment_data = f.read()

    attachment_part = MIMEBase(main_type, sub_type)
    attachment_part.set_payload(attachment_data)
    encoders.encode_base64(attachment_part)
    attachment_part.add_header(
        "Content-Disposition", "attachment", filename=attachment_name,
    )
    msg.attach(attachment_part)

    raw = b64url(msg.as_bytes())
    return api_request("POST", "/messages/send", payload={"raw": raw})


def cmd_get_attachment(args: argparse.Namespace) -> int:
    save_dir = getattr(args, "save_dir", None)
    if save_dir:
        data = save_attachment(args.message_id, args.attachment_id, save_dir)
    else:
        data = get_attachment(args.message_id, args.attachment_id)
    print(json.dumps(data, indent=2))
    return 0


def cmd_send_with_attachment(args: argparse.Namespace) -> int:
    data = send_with_attachment(
        args.to, args.subject, args.body, args.attachment_path,
        attachment_name=args.attachment_name,
    )
    print(json.dumps(data, indent=2))
    return 0


def cmd_labels(_args: argparse.Namespace) -> int:
    data = api_request("GET", "/labels")
    print(json.dumps(data.get("labels", []), indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    params = {"maxResults": args.limit}
    if args.query:
        params["q"] = args.query
    data = api_request("GET", "/messages", params=params)
    msgs = []
    for msg in data.get("messages", [])[: args.limit]:
        detail = api_request("GET", f"/messages/{msg['id']}", params={"format": "metadata"})
        headers = header_map(detail)
        msgs.append(
            {
                "id": detail.get("id"),
                "threadId": detail.get("threadId"),
                "from": headers.get("from"),
                "subject": headers.get("subject"),
                "date": headers.get("date"),
                "snippet": detail.get("snippet"),
            }
        )
    print(json.dumps(msgs, indent=2))
    return 0


def message_with_body(detail: dict, max_body_chars: int, include_attachments: bool = True) -> dict:
    """Summary fields plus decoded `body_text` (capped) for a format=full message."""
    bodies = extract_bodies(detail.get("payload", {}))
    text, truncated = cap_body(bodies["text"], max_body_chars)
    out = message_summary(detail)
    out["body_text"] = text
    out["truncated"] = truncated
    if include_attachments:
        out["attachments"] = bodies["attachments"]
    return out


def cmd_get(args: argparse.Namespace) -> int:
    data = api_request("GET", f"/messages/{args.id}", params={"format": args.format})
    if args.format == "full":
        max_chars = getattr(args, "max_body_chars", DEFAULT_MAX_BODY_CHARS)
        data = message_with_body(data, max_chars)
    print(json.dumps(data, indent=2))
    return 0


def cmd_thread(args: argparse.Namespace) -> int:
    include_bodies = getattr(args, "include_bodies", False)
    max_chars = getattr(args, "max_body_chars", DEFAULT_MAX_BODY_CHARS)
    msg = api_request("GET", f"/messages/{args.id}", params={"format": "metadata"})
    thread_format = "full" if include_bodies else "metadata"
    thread = api_request("GET", f"/threads/{msg['threadId']}", params={"format": thread_format})
    if include_bodies:
        out = [
            message_with_body(m, max_chars, include_attachments=False)
            for m in thread.get("messages", [])
        ]
    else:
        out = [message_summary(m) for m in thread.get("messages", [])]
    print(json.dumps(out, indent=2))
    return 0


def cmd_label_create(args: argparse.Namespace) -> int:
    payload = {
        "name": args.name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    data = api_request("POST", "/labels", payload=payload)
    print(json.dumps(data, indent=2))
    return 0


def cmd_modify(args: argparse.Namespace, add: bool) -> int:
    label_ids = find_label_ids(args.labels)
    payload = {"addLabelIds": label_ids if add else [], "removeLabelIds": [] if add else label_ids}
    data = api_request("POST", f"/messages/{args.id}/modify", payload=payload)
    print(json.dumps({"id": data.get("id"), "labelIds": data.get("labelIds", [])}, indent=2))
    return 0


def modify_labels(message_id: str, add: list[str], remove: list[str]) -> dict:
    """Add and remove labels on one message in a single `messages.modify` call.

    Names and ids (system ids such as INBOX and UNREAD included) resolve
    case-insensitively. An unknown name raises, naming it, before any change
    is made; asking for no change at all raises too, rather than a silent no-op.
    """
    if not add and not remove:
        raise RuntimeError("label-modify needs at least one --add or --remove label")
    resolved = find_label_ids(list(add) + list(remove))
    payload = {"addLabelIds": resolved[: len(add)], "removeLabelIds": resolved[len(add):]}
    data = api_request("POST", f"/messages/{message_id}/modify", payload=payload)
    return {"id": data.get("id"), "labelIds": data.get("labelIds", [])}


def cmd_label_modify(args: argparse.Namespace) -> int:
    data = modify_labels(args.id, args.add or [], args.remove or [])
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_new(args: argparse.Namespace) -> int:
    data = draft_new(
        args.to, args.subject, args.body, getattr(args, "body_html", None),
        attachments=getattr(args, "attachment", None),
    )
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_delete(args: argparse.Namespace) -> int:
    data = draft_delete(args.id)
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_list(args: argparse.Namespace) -> int:
    print(json.dumps(draft_list(args.query, args.limit), indent=2))
    return 0


def cmd_draft_get(args: argparse.Namespace) -> int:
    print(json.dumps(draft_get(args.id), indent=2))
    return 0


def cmd_draft_update(args: argparse.Namespace) -> int:
    data = draft_update(
        args.id, body=args.body, subject=args.subject, to=args.to,
        cc=args.cc, bcc=args.bcc, body_html=args.body_html,
    )
    print(json.dumps(data, indent=2))
    return 0


def cmd_send_new(args: argparse.Namespace) -> int:
    data = send_new(args.to, args.subject, args.body, getattr(args, "body_html", None))
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_reply(args: argparse.Namespace) -> int:
    data = draft_reply(
        args.id, args.body, getattr(args, "body_html", None),
        attachments=getattr(args, "attachment", None),
    )
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_reply_all(args: argparse.Namespace) -> int:
    data = draft_reply_all(
        args.id, args.body, allow_self=args.allow_self, cc=args.cc, bcc=args.bcc,
        attachments=getattr(args, "attachment", None),
    )
    print(json.dumps(data, indent=2))
    return 0


def cmd_send_reply_all(args: argparse.Namespace) -> int:
    data = send_reply_all(args.id, args.body, allow_self=args.allow_self, cc=args.cc, bcc=args.bcc)
    print(json.dumps(data, indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Minimal Gmail wrapper")
    p.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("labels")

    sub.add_parser(
        "token",
        help="Print a JSON {access_token, expires_in} for direct REST callers",
    )

    p_thread = sub.add_parser("thread")
    p_thread.add_argument("--id", required=True)
    p_thread.add_argument("--include-bodies", dest="include_bodies", action="store_true",
                          help="Fetch format=full and add decoded body_text to each message")
    p_thread.add_argument("--max-body-chars", dest="max_body_chars", type=int,
                          default=DEFAULT_MAX_BODY_CHARS,
                          help="Cap each body_text at this many characters (0 = no cap)")

    p_label_create = sub.add_parser("label-create")
    p_label_create.add_argument("--name", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("--query", default="")
    p_list.add_argument("--limit", type=int, default=10)

    p_get = sub.add_parser("get")
    p_get.add_argument("--id", required=True)
    p_get.add_argument("--format", default="full", choices=["full", "metadata", "minimal", "raw"])
    p_get.add_argument("--max-body-chars", dest="max_body_chars", type=int,
                       default=DEFAULT_MAX_BODY_CHARS,
                       help="Cap body_text (format=full only) at this many characters (0 = no cap)")

    for name in ["label-add", "label-remove"]:
        p_mod = sub.add_parser(name)
        p_mod.add_argument("--id", required=True)
        p_mod.add_argument("--labels", nargs="+", required=True)

    p_lm = sub.add_parser("label-modify", help="Add and remove labels on one message in one call")
    p_lm.add_argument("--id", required=True)
    p_lm.add_argument("--add", action="append", default=[], metavar="LABEL",
                      help="Label name or id to add (repeatable)")
    p_lm.add_argument("--remove", action="append", default=[], metavar="LABEL",
                      help="Label name or id to remove (repeatable), e.g. INBOX to archive, UNREAD to mark read")

    p_dn = sub.add_parser("draft-new")
    p_dn.add_argument("--to", required=True)
    p_dn.add_argument("--subject", required=True)
    p_dn.add_argument("--body", required=True)
    p_dn.add_argument("--body-html", dest="body_html", default=None,
                      help="Optional HTML alternative part (stored verbatim; links NOT wrapped)")

    p_dn.add_argument("--attachment", action="append", default=[], metavar="PATH",
                      help="Local file to attach (repeatable)")

    p_dd = sub.add_parser("draft-delete")
    p_dd.add_argument("--id", required=True, help="Draft ID to delete")

    p_dl = sub.add_parser("draft-list")
    p_dl.add_argument("--query", default="", help="Gmail search query over drafts")
    p_dl.add_argument("--limit", type=int, default=20)

    p_dg = sub.add_parser("draft-get")
    p_dg.add_argument("--id", required=True, help="Draft ID")

    p_du = sub.add_parser("draft-update", help="Replace fields of a draft; omitted fields keep their value")
    p_du.add_argument("--id", required=True, help="Draft ID")
    for flag in ("body", "subject", "to", "cc", "bcc"):
        p_du.add_argument(f"--{flag}", default=None)
    p_du.add_argument("--body-html", dest="body_html", default=None)

    p_sn = sub.add_parser("send-new")
    p_sn.add_argument("--to", required=True)
    p_sn.add_argument("--subject", required=True)
    p_sn.add_argument("--body", required=True)
    p_sn.add_argument("--body-html", dest="body_html", default=None,
                      help="Optional HTML alternative part (stored verbatim; links NOT wrapped)")

    p_dr = sub.add_parser("draft-reply")
    p_dr.add_argument("--id", required=True)
    p_dr.add_argument("--body", required=True)
    p_dr.add_argument("--body-html", dest="body_html", default=None,
                      help="Optional HTML alternative part (stored verbatim; links NOT wrapped)")

    p_dr.add_argument("--attachment", action="append", default=[], metavar="PATH",
                      help="Local file to attach (repeatable)")

    p_dra = sub.add_parser("draft-reply-all")
    p_dra.add_argument("--id", required=True)
    p_dra.add_argument("--body", required=True)
    p_dra.add_argument("--allow-self", action="store_true")
    p_dra.add_argument("--cc", default=None, help="Comma-separated CC recipients")
    p_dra.add_argument("--bcc", default=None, help="Comma-separated BCC recipients")

    p_dra.add_argument("--attachment", action="append", default=[], metavar="PATH",
                      help="Local file to attach (repeatable)")

    p_sra = sub.add_parser("send-reply-all")
    p_sra.add_argument("--id", required=True)
    p_sra.add_argument("--body", required=True)
    p_sra.add_argument("--allow-self", action="store_true")
    p_sra.add_argument("--cc", default=None, help="Comma-separated CC recipients")
    p_sra.add_argument("--bcc", default=None, help="Comma-separated BCC recipients")

    p_ga = sub.add_parser("get-attachment")
    p_ga.add_argument("--message-id", required=True)
    p_ga.add_argument("--attachment-id", required=True)
    p_ga.add_argument("--save-dir", dest="save_dir", default=None,
                      help="Write the file into this directory and print {path, size, mimeType} "
                           "instead of the base64 data")

    p_sa = sub.add_parser("send-with-attachment")
    p_sa.add_argument("--to", required=True)
    p_sa.add_argument("--subject", required=True)
    p_sa.add_argument("--body", required=True)
    p_sa.add_argument("--attachment-path", required=True, help="Local file path to attach")
    p_sa.add_argument("--attachment-name", default=None, help="Filename for the attachment (defaults to basename of path)")

    return p


def main() -> int:
    global _active_account
    args = parser().parse_args()
    _active_account = getattr(args, "account", "1")
    try:
        if args.command == "labels":
            return cmd_labels(args)
        if args.command == "token":
            return cmd_token(args)
        if args.command == "thread":
            return cmd_thread(args)
        if args.command == "label-create":
            return cmd_label_create(args)
        if args.command == "list":
            return cmd_list(args)
        if args.command == "get":
            return cmd_get(args)
        if args.command == "label-add":
            return cmd_modify(args, add=True)
        if args.command == "label-remove":
            return cmd_modify(args, add=False)
        if args.command == "label-modify":
            return cmd_label_modify(args)
        if args.command == "draft-new":
            return cmd_draft_new(args)
        if args.command == "draft-delete":
            return cmd_draft_delete(args)
        if args.command == "draft-list":
            return cmd_draft_list(args)
        if args.command == "draft-get":
            return cmd_draft_get(args)
        if args.command == "draft-update":
            return cmd_draft_update(args)
        if args.command == "send-new":
            return cmd_send_new(args)
        if args.command == "draft-reply":
            return cmd_draft_reply(args)
        if args.command == "draft-reply-all":
            return cmd_draft_reply_all(args)
        if args.command == "send-reply-all":
            return cmd_send_reply_all(args)
        if args.command == "get-attachment":
            return cmd_get_attachment(args)
        if args.command == "send-with-attachment":
            return cmd_send_with_attachment(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
