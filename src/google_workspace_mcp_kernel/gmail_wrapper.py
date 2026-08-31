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
import email.utils
import json
import mimetypes
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from email import encoders
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.gmail_wrapper`.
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


USER_ID = os.environ.get("GMAIL_USER_ID", "me")
SELF_EMAILS = {s.strip().lower() for s in os.environ.get("GMAIL_SELF_EMAILS", "").split(",") if s.strip()}
GMAIL_API = f"https://gmail.googleapis.com/gmail/v1/users/{USER_ID}"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[gmail-wrapper] {message}", file=sys.stderr, flush=True)


def die(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code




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
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"Token refresh failed ({e.code}): {body}")


def get_access_token() -> str:
    cached = _read_cached_token()
    if cached:
        return cached
    data = refresh_access_token()
    token = data["access_token"]
    _write_cached_token(token, time.time() + int(data.get("expires_in", 3600)))
    return token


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


def draft_new(to: str, subject: str, body: str, body_html: str | None = None) -> dict:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    return api_request("POST", "/drafts", payload={"message": {"raw": b64url(msg.as_bytes())}})


def draft_delete(draft_id: str) -> dict:
    """Permanently delete a draft (Gmail `users.drafts.delete`).

    The API returns an empty 200 body on success; `api_request` already maps an
    empty body to `{}`, so we return a small synthetic confirmation instead of
    that bare dict for a more useful CLI/JSON result.
    """
    api_request("DELETE", f"/drafts/{draft_id}")
    return {"id": draft_id, "deleted": True}


def send_new(to: str, subject: str, body: str, body_html: str | None = None) -> dict:
    msg = EmailMessage()
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    return api_request("POST", "/messages/send", payload={"raw": b64url(msg.as_bytes())})


def draft_reply(message_id: str, body: str) -> dict:
    original = api_request("GET", f"/messages/{message_id}", params={"format": "full"})
    headers = header_map(original)
    to_addr = headers.get("reply-to") or headers.get("from")
    subject = ensure_re_subject(headers.get("subject", "(no subject)"))

    msg = EmailMessage()
    msg["To"] = to_addr
    msg["Subject"] = subject
    if headers.get("message-id"):
        msg["In-Reply-To"] = headers["message-id"]
        msg["References"] = headers["message-id"]
    msg.set_content(body)

    payload = {
        "message": {
            "threadId": original.get("threadId"),
            "raw": b64url(msg.as_bytes()),
        }
    }
    return api_request("POST", "/drafts", payload=payload)


def build_reply_all_message(message_id: str, body: str, allow_self: bool = False, cc: str | None = None, bcc: str | None = None) -> tuple[dict, dict]:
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
    if headers.get("message-id"):
        msg["In-Reply-To"] = headers["message-id"]
        msg["References"] = headers["message-id"]
    msg.set_content(body)

    return original, msg


def draft_reply_all(message_id: str, body: str, allow_self: bool = False, cc: str | None = None, bcc: str | None = None) -> dict:
    original, msg = build_reply_all_message(message_id, body, allow_self=allow_self, cc=cc, bcc=bcc)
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


def cmd_get(args: argparse.Namespace) -> int:
    data = api_request("GET", f"/messages/{args.id}", params={"format": args.format})
    print(json.dumps(data, indent=2))
    return 0


def cmd_thread(args: argparse.Namespace) -> int:
    msg = api_request("GET", f"/messages/{args.id}", params={"format": "metadata"})
    thread = api_request("GET", f"/threads/{msg['threadId']}", params={"format": "metadata"})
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


def cmd_draft_new(args: argparse.Namespace) -> int:
    data = draft_new(args.to, args.subject, args.body, getattr(args, "body_html", None))
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_delete(args: argparse.Namespace) -> int:
    data = draft_delete(args.id)
    print(json.dumps(data, indent=2))
    return 0


def cmd_send_new(args: argparse.Namespace) -> int:
    data = send_new(args.to, args.subject, args.body, getattr(args, "body_html", None))
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_reply(args: argparse.Namespace) -> int:
    data = draft_reply(args.id, args.body)
    print(json.dumps(data, indent=2))
    return 0


def cmd_draft_reply_all(args: argparse.Namespace) -> int:
    data = draft_reply_all(args.id, args.body, allow_self=args.allow_self, cc=args.cc, bcc=args.bcc)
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

    p_label_create = sub.add_parser("label-create")
    p_label_create.add_argument("--name", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("--query", default="")
    p_list.add_argument("--limit", type=int, default=10)

    p_get = sub.add_parser("get")
    p_get.add_argument("--id", required=True)
    p_get.add_argument("--format", default="full", choices=["full", "metadata", "minimal", "raw"])

    for name in ["label-add", "label-remove"]:
        p_mod = sub.add_parser(name)
        p_mod.add_argument("--id", required=True)
        p_mod.add_argument("--labels", nargs="+", required=True)

    p_dn = sub.add_parser("draft-new")
    p_dn.add_argument("--to", required=True)
    p_dn.add_argument("--subject", required=True)
    p_dn.add_argument("--body", required=True)
    p_dn.add_argument("--body-html", dest="body_html", default=None,
                      help="Optional HTML alternative part (stored verbatim; links NOT wrapped)")

    p_dd = sub.add_parser("draft-delete")
    p_dd.add_argument("--id", required=True, help="Draft ID to delete")

    p_sn = sub.add_parser("send-new")
    p_sn.add_argument("--to", required=True)
    p_sn.add_argument("--subject", required=True)
    p_sn.add_argument("--body", required=True)
    p_sn.add_argument("--body-html", dest="body_html", default=None,
                      help="Optional HTML alternative part (stored verbatim; links NOT wrapped)")

    p_dr = sub.add_parser("draft-reply")
    p_dr.add_argument("--id", required=True)
    p_dr.add_argument("--body", required=True)

    p_dra = sub.add_parser("draft-reply-all")
    p_dra.add_argument("--id", required=True)
    p_dra.add_argument("--body", required=True)
    p_dra.add_argument("--allow-self", action="store_true")
    p_dra.add_argument("--cc", default=None, help="Comma-separated CC recipients")
    p_dra.add_argument("--bcc", default=None, help="Comma-separated BCC recipients")

    p_sra = sub.add_parser("send-reply-all")
    p_sra.add_argument("--id", required=True)
    p_sra.add_argument("--body", required=True)
    p_sra.add_argument("--allow-self", action="store_true")
    p_sra.add_argument("--cc", default=None, help="Comma-separated CC recipients")
    p_sra.add_argument("--bcc", default=None, help="Comma-separated BCC recipients")

    p_ga = sub.add_parser("get-attachment")
    p_ga.add_argument("--message-id", required=True)
    p_ga.add_argument("--attachment-id", required=True)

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
        if args.command == "draft-new":
            return cmd_draft_new(args)
        if args.command == "draft-delete":
            return cmd_draft_delete(args)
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
