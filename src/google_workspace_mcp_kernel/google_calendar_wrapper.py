#!/usr/bin/env python3
"""Minimal Google Calendar wrapper.

Capabilities:
- list calendars
- list events
- search events (free-text)
- create events
- update events
- delete events
- get event (full detail with attendee status and counter-proposals)

Secrets are loaded from a 1Password item via `op item get ... --format json`.
Expected custom fields in the item:
- client_id
- client_secret
- refresh_token

Defaults:
- item id/title: set via GOOGLE_1PASSWORD_ITEM env var
- calendar id: primary

Examples:
  python3 scripts/google_calendar_wrapper.py calendars
  python3 scripts/google_calendar_wrapper.py list --calendar primary --days 7
  python3 scripts/google_calendar_wrapper.py search --query 'standup' --days 30
  python3 scripts/google_calendar_wrapper.py create --summary 'Demo' --start '2026-03-23T10:00:00-04:00' --end '2026-03-23T10:30:00-04:00'
  python3 scripts/google_calendar_wrapper.py update --id EVENT_ID --summary 'Updated title'
  python3 scripts/google_calendar_wrapper.py delete --id EVENT_ID
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_calendar_wrapper`.
    from .google_auth_errors import structured_error
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from google_auth_errors import structured_error

OP_VAULT = os.environ.get("GOOGLE_1PASSWORD_VAULT", "Agent Tools")
OP_CLIENT_ITEM = os.environ.get("GOOGLE_1PASSWORD_CLIENT", "Google OAuth Client")
OP_CREDS_ITEMS = {
    "1": os.environ.get("GOOGLE_1PASSWORD_ITEM", "Google OAuth Credentials"),
    "2": os.environ.get("GOOGLE_1PASSWORD_ITEM_2", "Google OAuth Credentials 2"),
}


DEFAULT_CALENDAR = os.environ.get("GOOGLE_CALENDAR_ID", "primary")
CAL_API = "https://www.googleapis.com/calendar/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[google-calendar-wrapper] {message}", file=sys.stderr, flush=True)


def _record_unmapped_fields(category: str, raw_items: list[dict], allowlist) -> None:
    """voltaire#181 Option 4: hybrid logging tap.

    Walks `raw_items` (the unprojected API response items) and collects any
    top-level field name that is NOT in the projection allowlist AND NOT in
    the explicit ignore list. Writes one JSONL line per (category, field-set)
    detection to `~/knowledge/raw/daily-activity/mcp-unmapped-fields.jsonl`
    so a future briefing/retro consumer can surface upstream API additions
    without needing to redeploy code first.

    Best-effort: any IO error is logged to stderr and swallowed — bookkeeping
    must not block downstream processing. Skips gracefully when the
    daily-activity dir doesn't exist.
    """
    union: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        union |= set(item.keys()) - set(allowlist) - _CALENDAR_IGNORE
    if not union:
        return
    raw_root = os.environ.get("KNOWLEDGE_RAW_PATH") or os.path.join(
        os.path.expanduser("~"), "knowledge", "raw"
    )
    log_dir = os.path.join(raw_root, "daily-activity")
    if not os.path.isdir(log_dir):
        return
    log_path = os.path.join(log_dir, "mcp-unmapped-fields.jsonl")
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "wrapper": "calendar",
        "category": category,
        "unmapped_fields": sorted(union),
        "item_count": len(raw_items),
    }
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        log(f"unmapped fields detected ({category}): {sorted(union)}")
    except OSError as err:
        log(f"  ! unmapped-fields tap write failed: {err}")


def die(message: str, code: int = 1) -> int:
    print(json.dumps(structured_error(message)), file=sys.stdout)
    return code


def op_run(args: list[str]) -> str:
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        raise RuntimeError("1Password CLI (`op`) not found.")
    except subprocess.CalledProcessError as e:
        raise RuntimeError(e.output.strip())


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


def cmd_token(_args: argparse.Namespace) -> int:
    """Emit a JSON object with the freshly refreshed access token and its
    `expires_in` (seconds). Used by callers that want to talk to the
    Google Calendar REST API directly and only need this wrapper for the
    OAuth/1Password handshake (see voltaire/src/calendar.ts).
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
    url = CAL_API + path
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
                    f"Calendar API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://www.googleapis.com/auth/calendar"
                )
            else:
                log(
                    f"Calendar API returned 403 (permission denied) for account {_active_account}. "
                    "The calendar may not be shared with this Google account."
                )
        raise RuntimeError(f"Calendar API error {e.code}: {body}")


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def calendar_path(calendar_id: str, suffix: str = "") -> str:
    return f"/calendars/{urllib.parse.quote(calendar_id, safe='')}{suffix}"


_CALENDAR_KEEP_BASE = (
    "id",
    "status",
    "summary",
    "description",
    "location",
    "htmlLink",
    "created",
    "updated",
    "start",
    "end",
    "transparency",
    "colorId",
    "attendees",
    "organizer",
    # Google Workspace tags working-location / out-of-office / focus-time
    # events here. Voltaire's isTravelOnly() filter (#178 follow-up)
    # uses this to drop "All day - Office" / "All day - Home" entries
    # that are NOT real meetings.
    "eventType",
    "workingLocationProperties",
    # Same shape applies to Out-of-office / focus-time event metadata —
    # passing them through lets downstream consumers reason about
    # auto-decline behaviour without a follow-up `calendar_get_event`.
    "outOfOfficeProperties",
    "focusTimeProperties",
)
_CALENDAR_KEEP_FULL = _CALENDAR_KEEP_BASE + (
    "recurringEventId",
    "visibility",
    "iCalUID",
    "conferenceData",
    "extendedProperties",
)
# Google API top-level fields that we knowingly ignore — listing them here
# excludes them from the unmapped-fields tap (voltaire#181 Option 4) so
# only TRULY new fields surface in the warning channel.
_CALENDAR_IGNORE = frozenset(
    {
        "kind",
        "etag",
        "creator",
        "sequence",
        "iCalUID",
        "reminders",
        "guestsCanInviteOthers",
        "guestsCanModify",
        "guestsCanSeeOtherGuests",
        "anyoneCanAddSelf",
        "privateCopy",
        "endTimeUnspecified",
        "originalStartTime",
        "hangoutLink",
        "source",
        "attachments",
        "eventType",  # already in keep list when present
    }
)


def clean_event(event: dict, full: bool = False) -> dict:
    keep = list(_CALENDAR_KEEP_FULL if full else _CALENDAR_KEEP_BASE)
    result = {k: event.get(k) for k in keep if k in event}
    # Enrich attendees with counter-proposal info when present
    if "attendees" in result and full:
        for att in result["attendees"]:
            orig = next((a for a in event.get("attendees", [])
                         if a.get("email") == att.get("email")), {})
            if "proposedNewTime" in orig:
                att["proposedNewTime"] = orig["proposedNewTime"]
    return result


def cmd_get_event(args: argparse.Namespace) -> int:
    """Get a single event by ID with full detail (attendees, counter-proposals)."""
    event_path = calendar_path(args.calendar, f"/events/{urllib.parse.quote(args.id, safe='')}")
    data = api_request("GET", event_path)
    _record_unmapped_fields("get_event", [data], _CALENDAR_KEEP_FULL)
    print(json.dumps(clean_event(data, full=True), indent=2))
    return 0


def cmd_calendars(_args: argparse.Namespace) -> int:
    data = api_request("GET", "/users/me/calendarList")
    out = []
    for c in data.get("items", []):
        out.append({"id": c.get("id"), "summary": c.get("summary"), "primary": c.get("primary", False)})
    print(json.dumps(out, indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    params: dict[str, str] = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "timeMin": args.time_min or iso_utc(now),
        "maxResults": str(args.limit),
    }
    if args.time_max:
        params["timeMax"] = args.time_max
    elif args.days:
        params["timeMax"] = iso_utc(now + timedelta(days=args.days))
    if getattr(args, "query", None):
        params["q"] = args.query
    data = api_request("GET", calendar_path(args.calendar, "/events"), params=params)
    raw_items = data.get("items", [])
    _record_unmapped_fields("list", raw_items, _CALENDAR_KEEP_BASE)
    print(json.dumps([clean_event(e) for e in raw_items], indent=2))
    return 0


def event_payload(args: argparse.Namespace, base: dict | None = None) -> dict:
    payload = dict(base or {})
    if args.summary is not None:
        payload["summary"] = args.summary
    if args.description is not None:
        payload["description"] = args.description
    if args.location is not None:
        payload["location"] = args.location
    if args.start is not None:
        payload["start"] = {"dateTime": args.start}
    if args.end is not None:
        payload["end"] = {"dateTime": args.end}
    if getattr(args, "free", False):
        payload["transparency"] = "transparent"
    elif getattr(args, "busy", False):
        payload["transparency"] = "opaque"
    color = getattr(args, "color", None)
    if color is not None:
        payload["colorId"] = str(color)
    if getattr(args, "no_reminders", False):
        # Suppress default popup/email reminders. Empty overrides + useDefault=false
        # tells Google Calendar to attach no reminders at all.
        payload["reminders"] = {"useDefault": False, "overrides": []}
    return payload


def cmd_create(args: argparse.Namespace) -> int:
    if not args.start or not args.end or not args.summary:
        return die("create requires --summary, --start, and --end")
    payload = event_payload(args)
    data = api_request("POST", calendar_path(args.calendar, "/events"), payload=payload)
    print(json.dumps(clean_event(data), indent=2))
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    original = api_request("GET", calendar_path(args.calendar, f"/events/{urllib.parse.quote(args.id, safe='')}"))
    payload = event_payload(args, base=original)
    data = api_request("PUT", calendar_path(args.calendar, f"/events/{urllib.parse.quote(args.id, safe='')}"), payload=payload)
    print(json.dumps(clean_event(data), indent=2))
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    api_request("DELETE", calendar_path(args.calendar, f"/events/{urllib.parse.quote(args.id, safe='')}"))
    print(json.dumps({"deleted": True, "event_id": args.id}))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    params: dict[str, str] = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "q": args.query,
        "timeMin": args.time_min or iso_utc(now),
        "maxResults": str(args.limit),
    }
    if args.time_max:
        params["timeMax"] = args.time_max
    elif args.days:
        params["timeMax"] = iso_utc(now + timedelta(days=args.days))
    data = api_request("GET", calendar_path(args.calendar, "/events"), params=params)
    raw_items = data.get("items", [])
    _record_unmapped_fields("search", raw_items, _CALENDAR_KEEP_BASE)
    print(json.dumps([clean_event(e) for e in raw_items], indent=2))
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Minimal Google Calendar wrapper")
    p.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("calendars")

    sub.add_parser(
        "token",
        help="Print a JSON {access_token, expires_in} for direct REST callers",
    )

    p_list = sub.add_parser("list")
    p_list.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_list.add_argument("--days", type=int, default=7)
    p_list.add_argument("--time-min")
    p_list.add_argument("--time-max")
    p_list.add_argument("--limit", type=int, default=25)
    p_list.add_argument("--query", help="Free-text search query")

    p_search = sub.add_parser("search")
    p_search.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_search.add_argument("--query", required=True, help="Free-text search query")
    p_search.add_argument("--days", type=int, default=30)
    p_search.add_argument("--time-min")
    p_search.add_argument("--time-max")
    p_search.add_argument("--limit", type=int, default=25)

    p_create = sub.add_parser("create")
    p_create.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_create.add_argument("--summary")
    p_create.add_argument("--description")
    p_create.add_argument("--location")
    p_create.add_argument("--start")
    p_create.add_argument("--end")
    p_create.add_argument("--free", action="store_true", help="Show as Free")
    p_create.add_argument("--busy", action="store_true", help="Show as Busy (default)")
    p_create.add_argument(
        "--color",
        help="Google Calendar colorId (1-11). 5 = Banana, 11 = Tomato.",
    )
    p_create.add_argument(
        "--no-reminders",
        action="store_true",
        help="Suppress default reminders (sets reminders.useDefault=false, overrides=[]).",
    )

    p_update = sub.add_parser("update")
    p_update.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_update.add_argument("--id", required=True)
    p_update.add_argument("--summary")
    p_update.add_argument("--description")
    p_update.add_argument("--location")
    p_update.add_argument("--start")
    p_update.add_argument("--end")
    p_update.add_argument("--free", action="store_true", help="Show as Free")
    p_update.add_argument("--busy", action="store_true", help="Show as Busy")
    p_update.add_argument(
        "--color",
        help="Google Calendar colorId (1-11). Pass empty string to clear.",
    )
    p_update.add_argument(
        "--no-reminders",
        action="store_true",
        help="Suppress default reminders (sets reminders.useDefault=false, overrides=[]).",
    )

    p_delete = sub.add_parser("delete")
    p_delete.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_delete.add_argument("--id", required=True)

    p_get = sub.add_parser("get")
    p_get.add_argument("--calendar", default=DEFAULT_CALENDAR)
    p_get.add_argument("--id", required=True, help="Event ID to retrieve")

    return p


def main() -> int:
    global _active_account
    args = parser().parse_args()
    _active_account = getattr(args, "account", "1")
    try:
        if args.command == "calendars":
            return cmd_calendars(args)
        if args.command == "token":
            return cmd_token(args)
        if args.command == "list":
            return cmd_list(args)
        if args.command == "create":
            return cmd_create(args)
        if args.command == "update":
            return cmd_update(args)
        if args.command == "delete":
            return cmd_delete(args)
        if args.command == "search":
            return cmd_search(args)
        if args.command == "get":
            return cmd_get_event(args)
        return die("Unknown command")
    except Exception as e:
        return die(str(e))


if __name__ == "__main__":
    raise SystemExit(main())
