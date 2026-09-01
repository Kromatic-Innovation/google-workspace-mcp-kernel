#!/usr/bin/env python3
"""Google Contacts wrapper using the People API v1.

Capabilities:
  list           — List contacts (with optional page size)
  get            — Get a single contact by resource name
  search         — Search contacts by query string
  create         — Create a new contact
  update         — Update an existing contact (requires etag)
  set-photo      — Set a contact's photo (non-destructive by default)
  delete-photo   — Delete a contact's photo
  delete         — Delete a contact by resource name

Uses the same Google OAuth credentials as gmail/calendar/sheets wrappers.
Supports --account flag for multi-account (1 = default, 2 = secondary).

Examples:
  python3 scripts/google_contacts_wrapper.py list
  python3 scripts/google_contacts_wrapper.py list --page-size 50
  python3 scripts/google_contacts_wrapper.py get --resource-name "people/c123456"
  python3 scripts/google_contacts_wrapper.py search --query "Alice"
  python3 scripts/google_contacts_wrapper.py create --given-name "Alice" --family-name "Smith" --email "alice@example.com"
  python3 scripts/google_contacts_wrapper.py update --resource-name "people/c123456" --etag "abc" --email "new@example.com"
  python3 scripts/google_contacts_wrapper.py update --resource-name "people/c123456" --remove-email "old@example.com"
  python3 scripts/google_contacts_wrapper.py update --resource-name "people/c123456" --add-email "extra@example.com"
  python3 scripts/google_contacts_wrapper.py set-photo --resource-name "people/c123456" --photo-file "./alice.jpg"
  python3 scripts/google_contacts_wrapper.py set-photo --resource-name "people/c123456" --photo-file "./alice.jpg" --replace
  python3 scripts/google_contacts_wrapper.py delete-photo --resource-name "people/c123456"
  python3 scripts/google_contacts_wrapper.py delete --resource-name "people/c123456"
  python3 scripts/google_contacts_wrapper.py list --account 2
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_contacts_wrapper`.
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
PEOPLE_API = "https://people.googleapis.com/v1"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"

# Drop-by-default allowlist against the People API. Plus _format_contact()
# below applies a SECOND projection on the response. Any field not requested
# here (interests, relations, events, imClients, genders, etc.) is silently
# absent. If a downstream caller starts needing one, ADD it here rather than
# diagnosing "missing field" downstream. See google_drive_wrapper.cmd_list
# for the broader audit (voltaire#178 follow-up).
PERSON_FIELDS = (
    "names,emailAddresses,phoneNumbers,organizations,addresses,"
    "biographies,birthdays,urls,userDefined,photos"
)


def log(message: str) -> None:
    print(f"[google-contacts-wrapper] {message}", file=sys.stderr, flush=True)


# Fields _format_contact() actively reads from the People API response.
# Anything outside this set + the explicit ignore set is "unmapped" — the
# voltaire#181 Option 4 tap surfaces it via the local sidecar log under
# `GWORKSPACE_LOG_DIR` so future contributors see upstream API additions
# without needing to redeploy code first.
_CONTACTS_FORMAT_READS = frozenset(
    {
        "resourceName",
        "etag",
        "names",
        "emailAddresses",
        "phoneNumbers",
        "organizations",
        "addresses",
        "biographies",
        "photos",
    }
)
# People API metadata + currently-fetched-but-unused fields. Listed here
# explicitly so the tap doesn't fire on them. `birthdays`/`urls`/`userDefined`
# are intentionally fetched (PERSON_FIELDS) but discarded by _format_contact —
# acceptable today; tap stays quiet so we only see TRULY new fields.
# `photos` was moved OUT of this set (issue #41) — it is now actively read
# (presence only, not the payload) by _format_contact, so it belongs in
# _CONTACTS_FORMAT_READS instead. `coverPhotos` STAYS here: Google treats it
# as a distinct concept and no consumer has asked for it (issue #41 out of
# scope).
_CONTACTS_IGNORE = frozenset(
    {
        "metadata",
        "memberships",
        "coverPhotos",
        "birthdays",
        "urls",
        "userDefined",
    }
)


def _record_unmapped_fields(category: str, raw_items: list[dict]) -> None:
    """voltaire#181 Option 4: hybrid logging tap.

    Walks `raw_items` (unprojected People API resources) and collects any
    top-level field name NOT in `_CONTACTS_FORMAT_READS` AND NOT in
    `_CONTACTS_IGNORE`. Writes one JSONL line per detection to
    `mcp-unmapped-fields.jsonl` under `GWORKSPACE_LOG_DIR` (default
    `~/.cache/gworkspace`).

    Best-effort: any IO error is logged to stderr and swallowed.
    """
    union: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        union |= set(item.keys()) - _CONTACTS_FORMAT_READS - _CONTACTS_IGNORE
    if not union:
        return
    log_dir = os.environ.get("GWORKSPACE_LOG_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "gworkspace"
    )
    log_path = os.path.join(log_dir, "mcp-unmapped-fields.jsonl")
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "wrapper": "contacts",
        "category": category,
        "unmapped_fields": sorted(union),
        "item_count": len(raw_items),
    }
    try:
        os.makedirs(log_dir, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        log(f"unmapped fields detected ({category}): {sorted(union)}")
    except OSError as err:
        log(f"  ! unmapped-fields tap write failed: {err}")


# ---------------------------------------------------------------------------
# Credential loading (shared pattern with other wrappers)
# ---------------------------------------------------------------------------


def _op_item_json(item_title: str) -> dict:
    try:
        raw = _op_run(["op", "item", "get", item_title, "--format", "json"])
        return json.loads(raw)
    except RuntimeError as first_error:
        try:
            items = json.loads(_op_run(["op", "item", "list", "--format", "json"]))
            match = next((i for i in items if i.get("title") == item_title), None)
            if match:
                raw = _op_run(["op", "item", "get", match["id"], "--format", "json"])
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


def _token_cache_path(account: str | None = None) -> str:
    # `_active_account` is the default; an explicit argument always wins. The
    # global must be resolved at call time (not baked into the signature as a
    # def-time default), because `main()` reassigns it at runtime.
    account = account if account is not None else _active_account
    base = os.environ.get("GWORKSPACE_TOKEN_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "gworkspace"
    )
    return os.path.join(base, f"token-acct{account}.json")


def _read_cached_token(account: str | None = None) -> str | None:
    """Return a cached access token if present and not within 60s of expiry."""
    try:
        with open(_token_cache_path(account), encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("access_token")
        expires_at = data.get("expires_at")
        if (
            token
            and isinstance(expires_at, (int, float))
            and expires_at > time.time() + 60
        ):
            return token
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def _write_cached_token(
    access_token: str, expires_at: float, account: str | None = None
) -> None:
    """Atomically persist the access token with 0600 perms. Best-effort."""
    path = _token_cache_path(account)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=os.path.dirname(path), prefix=".token-", suffix=".tmp"
        )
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


def _load_creds_from_env(account: str | None = None) -> tuple[str, str, str] | None:
    """Load creds from env vars when the caller has pre-resolved them.

    Lets a launchd wrapper resolve credentials once via `op read` with retry
    and export them, so this wrapper (often invoked dozens of times per run)
    doesn't re-shell out to op on every call. Avoids the 2026-05-11 failure
    where one transient op blip during a propagate run aborted the whole job.
    """
    account = account if account is not None else _active_account
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
    refresh_var = (
        "GOOGLE_OAUTH_REFRESH_TOKEN"
        if account == "1"
        else f"GOOGLE_OAUTH_REFRESH_TOKEN_{account}"
    )
    refresh_token = os.environ.get(refresh_var)
    if client_id and client_secret and refresh_token:
        return client_id, client_secret, refresh_token
    return None


def _load_creds_from_op(account: str | None = None) -> tuple[str, str, str] | None:
    """Try loading credentials from 1Password (primary source).

    Collapses the per-field `op read` calls to one `op item get` per item.
    """
    account = account if account is not None else _active_account
    creds_item = OP_CREDS_ITEMS.get(account, OP_CREDS_ITEMS["1"])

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


def load_creds(account: str | None = None) -> tuple[str, str, str]:
    """Load OAuth credentials from env vars (preferred) or 1Password."""
    account = account if account is not None else _active_account
    result = _load_creds_from_env(account)
    if result:
        log(f"Loaded credentials for account {account} from env")
        return result
    result = _load_creds_from_op(account)
    if result:
        log(f"Loaded credentials for account {account} from 1Password")
        return result
    raise RuntimeError(
        f"Google OAuth credentials not found in 1Password. "
        f"Expected '{OP_CLIENT_ITEM}' (client-id, client-secret) and "
        f"'{OP_CREDS_ITEMS.get(account)}' (refresh-token) in vault '{OP_VAULT}'. "
        f"Run google_reauth.py to set up."
    )


def refresh_access_token(account: str | None = None) -> dict:
    """Exchange the refresh token for an access token. Returns the full
    token response (`access_token`, `expires_in`, `token_type`, ...).
    """
    account = account if account is not None else _active_account
    client_id, client_secret, refresh_token = load_creds(account)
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


def get_access_token(account: str | None = None) -> str:
    account = account if account is not None else _active_account
    cached = _read_cached_token(account)
    if cached:
        return cached
    data = refresh_access_token(account)
    token = data["access_token"]
    _write_cached_token(token, time.time() + int(data.get("expires_in", 3600)), account)
    return token


# ---------------------------------------------------------------------------
# People API helpers
# ---------------------------------------------------------------------------


def people_request(
    method: str,
    url: str,
    account: str = "1",
    params: dict | None = None,
    payload: dict | None = None,
) -> dict | list:
    """Make an authenticated request to the People API."""
    token = get_access_token(account)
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
                    f"People API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with: https://www.googleapis.com/auth/contacts"
                )
            else:
                log(
                    f"People API returned 403 (permission denied) for account {_active_account}. "
                    "The contact may not be accessible with this Google account."
                )
        raise RuntimeError(f"People API error ({e.code}): {err_body}")


def _primary_user_photo(photos: list[dict]) -> dict | None:
    """Return the caller's own photo, or None if the contact has none.

    Google returns a DEFAULT avatar placeholder for contacts with no
    user-set photo — a `photos` entry with `default: true`. Presence must
    mean "user set a photo", not "Google gave us a placeholder", so default
    entries are filtered out here before anything downstream sees them.
    Among the (rare) multiple non-default entries, prefer the one metadata
    marks primary, else the first.
    """
    user_photos = [p for p in photos if not p.get("default")]
    if not user_photos:
        return None
    for p in user_photos:
        if p.get("metadata", {}).get("primary"):
            return p
    return user_photos[0]


def _has_user_photo(photos: list[dict]) -> bool:
    """True if `photos` contains a user-set photo (not Google's default)."""
    return _primary_user_photo(photos) is not None


def _format_contact(person: dict) -> dict:
    """Extract a clean contact summary from a People API person resource."""
    names = person.get("names", [])
    emails = person.get("emailAddresses", [])
    phones = person.get("phoneNumbers", [])
    orgs = person.get("organizations", [])
    addresses = person.get("addresses", [])
    bios = person.get("biographies", [])
    photo = _primary_user_photo(person.get("photos", []))

    return {
        "resourceName": person.get("resourceName", ""),
        "etag": person.get("etag", ""),
        "name": names[0].get("displayName", "") if names else "",
        "givenName": names[0].get("givenName", "") if names else "",
        "familyName": names[0].get("familyName", "") if names else "",
        "emails": [e.get("value", "") for e in emails],
        "phones": [p.get("value", "") for p in phones],
        "organizations": [
            {"name": o.get("name", ""), "title": o.get("title", "")} for o in orgs
        ],
        "addresses": [a.get("formattedValue", "") for a in addresses],
        "notes": bios[0].get("value", "") if bios else "",
        "hasPhoto": photo is not None,
        "photoUrl": photo.get("url", "") if photo else "",
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_list(args: argparse.Namespace) -> None:
    """List contacts."""
    params = {
        "personFields": PERSON_FIELDS,
        "pageSize": str(args.page_size),
        "sortOrder": "LAST_MODIFIED_DESCENDING",
    }
    if args.page_token:
        params["pageToken"] = args.page_token

    result = people_request(
        "GET",
        f"{PEOPLE_API}/people/me/connections",
        account=args.account,
        params=params,
    )
    connections = result.get("connections", [])
    _record_unmapped_fields("list", connections)
    output = {
        "contacts": [_format_contact(c) for c in connections],
        "totalItems": result.get("totalItems", 0),
        "nextPageToken": result.get("nextPageToken"),
    }
    print(json.dumps(output, indent=2))


def cmd_get(args: argparse.Namespace) -> None:
    """Get a single contact."""
    result = people_request(
        "GET",
        f"{PEOPLE_API}/{args.resource_name}",
        account=args.account,
        params={"personFields": PERSON_FIELDS},
    )
    _record_unmapped_fields("get", [result])
    print(json.dumps(_format_contact(result), indent=2))


def cmd_search(args: argparse.Namespace) -> None:
    """Search contacts."""
    params = {
        "query": args.query,
        "readMask": PERSON_FIELDS,
        "pageSize": str(args.page_size),
    }
    result = people_request(
        "GET",
        f"{PEOPLE_API}/people:searchContacts",
        account=args.account,
        params=params,
    )
    results = result.get("results", [])
    persons = [r.get("person", {}) for r in results]
    _record_unmapped_fields("search", persons)
    contacts = [_format_contact(p) for p in persons]
    print(json.dumps({"contacts": contacts}, indent=2))


def cmd_create(args: argparse.Namespace) -> None:
    """Create a new contact."""
    person: dict = {"names": [], "emailAddresses": [], "phoneNumbers": []}

    if args.given_name or args.family_name:
        name: dict = {}
        if args.given_name:
            name["givenName"] = args.given_name
        if args.family_name:
            name["familyName"] = args.family_name
        person["names"] = [name]

    if args.email:
        person["emailAddresses"] = [{"value": args.email}]

    if args.phone:
        person["phoneNumbers"] = [{"value": args.phone}]

    if args.organization:
        org: dict = {"name": args.organization}
        if args.title:
            org["title"] = args.title
        person["organizations"] = [org]

    if args.notes:
        person["biographies"] = [{"value": args.notes}]

    result = people_request(
        "POST",
        f"{PEOPLE_API}/people:createContact",
        account=args.account,
        payload=person,
    )
    print(json.dumps(_format_contact(result), indent=2))


# Settable EmailAddress sub-fields (People API). `metadata` and `formattedType`
# are output-only; echoing them back on a write is at best ignored and at worst
# rejected, so a read-modify-write must project the kept entries down to these.
_EMAIL_SETTABLE_FIELDS = ("value", "type", "displayName")


def _normalize_email(value: str) -> str:
    """Case-insensitive, whitespace-trimmed key for matching an address.

    Email addresses are effectively case-insensitive for identity purposes, and
    the People API stores them verbatim, so match on the normalized form rather
    than requiring the caller to reproduce Google's exact casing.
    """
    return (value or "").strip().lower()


def _sanitize_email_entry(entry: dict) -> dict:
    """Project a People API EmailAddress down to its settable sub-fields.

    Preserves the caller-visible label/type/displayName so a read-modify-write
    that drops ONE address doesn't strip the labels off the survivors.
    """
    return {k: entry[k] for k in _EMAIL_SETTABLE_FIELDS if k in entry}


def _apply_email_mutations(
    current: list[dict], add: list[str], remove: list[str]
) -> tuple[list[dict], bool]:
    """Read-modify-write the emailAddresses list, preserving untouched entries.

    Removes every entry whose value matches any `remove` address (case-insensitive;
    absent addresses are silently ignored — a no-op, not an error), then appends
    each `add` address that isn't already present. Returns the new (sanitized)
    list and whether it differs from `current`.
    """
    remove_keys = {_normalize_email(r) for r in remove}
    kept = [
        _sanitize_email_entry(e)
        for e in current
        if _normalize_email(e.get("value", "")) not in remove_keys
    ]
    present = {_normalize_email(e.get("value", "")) for e in kept}
    for addr in add:
        key = _normalize_email(addr)
        if key and key not in present:
            kept.append({"value": addr})
            present.add(key)
    before = [_sanitize_email_entry(e) for e in current]
    return kept, kept != before


def cmd_update(args: argparse.Namespace) -> None:
    """Update an existing contact."""
    update_fields = []
    person: dict = {}

    if args.given_name is not None or args.family_name is not None:
        name: dict = {}
        if args.given_name is not None:
            name["givenName"] = args.given_name
        if args.family_name is not None:
            name["familyName"] = args.family_name
        person["names"] = [name]
        update_fields.append("names")

    # --- email ---------------------------------------------------------------
    # Three mutually-constrained ways to touch the address list:
    #   --email X            replace the ENTIRE list with [X] (or clear if "")
    #   --add-email / --remove-email   address-level read-modify-write that
    #                        preserves every other address on the contact.
    # Replace-all and address-level mutation contradict each other; reject the
    # combination rather than silently letting one win.
    email_mutate = bool(args.add_email or args.remove_email)
    if args.email is not None and email_mutate:
        raise RuntimeError(
            "--email (replace-all) cannot be combined with --add-email/--remove-email. "
            "Use --email to set the whole list, or --add-email/--remove-email to change "
            "individual addresses while keeping the rest."
        )

    # etag: a plain field update trusts the caller-supplied --etag; an
    # address-level mutation must read the contact first, so it uses the FRESH
    # etag returned by that read (proper optimistic-concurrency read-modify-write).
    etag = args.etag

    if args.email is not None:
        # Replace-all. An empty string clears the list to [] rather than writing
        # a blank-valued address (the old [{"value": ""}] footgun, issue #22).
        person["emailAddresses"] = [{"value": args.email}] if args.email else []
        update_fields.append("emailAddresses")

    if email_mutate:
        # Read-modify-write: fetch the current list + a fresh etag, mutate, and
        # write back the FULL surviving list under the emailAddresses mask.
        existing = people_request(
            "GET",
            f"{PEOPLE_API}/{args.resource_name}",
            account=args.account,
            params={"personFields": "emailAddresses"},
        )
        etag = existing.get("etag") or args.etag
        new_emails, changed = _apply_email_mutations(
            existing.get("emailAddresses", []),
            args.add_email or [],
            args.remove_email or [],
        )
        if changed:
            person["emailAddresses"] = new_emails
            update_fields.append("emailAddresses")

    if args.phone is not None:
        person["phoneNumbers"] = [{"value": args.phone}]
        update_fields.append("phoneNumbers")

    if args.organization is not None:
        org: dict = {"name": args.organization}
        if args.title is not None:
            org["title"] = args.title
        person["organizations"] = [org]
        update_fields.append("organizations")

    if args.notes is not None:
        person["biographies"] = [{"value": args.notes}]
        update_fields.append("biographies")

    if not update_fields:
        if email_mutate:
            # A remove-absent / add-already-present with nothing else to change
            # is a legitimate no-op, not an error. Report the current contact.
            current = people_request(
                "GET",
                f"{PEOPLE_API}/{args.resource_name}",
                account=args.account,
                params={"personFields": PERSON_FIELDS},
            )
            print(json.dumps(_format_contact(current), indent=2))
            return
        raise RuntimeError("No fields to update. Provide at least one field.")

    if not etag:
        raise RuntimeError(
            "Update requires --etag (obtain it from a prior get/list) for "
            "concurrency-safe writes."
        )
    person["etag"] = etag

    result = people_request(
        "PATCH",
        f"{PEOPLE_API}/{args.resource_name}:updateContact",
        account=args.account,
        params={
            "updatePersonFields": ",".join(update_fields),
            "personFields": PERSON_FIELDS,
        },
        payload=person,
    )
    print(json.dumps(_format_contact(result), indent=2))


def cmd_set_photo(args: argparse.Namespace) -> None:
    """Set a contact's photo.

    Non-destructive by default (issue #41 AC2): refuses when the contact
    already has a user-set photo, mirroring the --add-email vs --email
    (replace-all) distinction. Google's own default placeholder avatar does
    not count as "already has a photo" — see _primary_user_photo. Pass
    --replace to explicitly opt into overwriting an existing photo.
    """
    # Read the file (and fail on a bad local path) BEFORE spending an API call
    # on the presence check — a typo'd --photo-file should fail fast with a
    # clear local error, not a confusing round-trip to the People API.
    with open(args.photo_file, "rb") as f:
        photo_bytes = f.read()

    if not args.replace:
        existing = people_request(
            "GET",
            f"{PEOPLE_API}/{args.resource_name}",
            account=args.account,
            params={"personFields": "photos"},
        )
        if _has_user_photo(existing.get("photos", [])):
            raise RuntimeError(
                f"{args.resource_name} already has a photo. Pass --replace to "
                "overwrite it (non-destructive by default)."
            )

    # PATCH, not POST — Google's People API discovery document
    # (https://people.googleapis.com/$discovery/rest?version=v1) lists
    # updateContactPhoto's httpMethod as PATCH. Confirmed against the live
    # discovery doc, not just the prose reference page.
    result = people_request(
        "PATCH",
        f"{PEOPLE_API}/{args.resource_name}:updateContactPhoto",
        account=args.account,
        payload={
            "photoBytes": base64.b64encode(photo_bytes).decode("ascii"),
            "personFields": PERSON_FIELDS,
        },
    )
    print(json.dumps(_format_contact(result.get("person", {})), indent=2))


def cmd_delete_photo(args: argparse.Namespace) -> None:
    """Delete a contact's photo.

    Not gated by the non-destructive-by-default rule (AC2 concerns
    updateContactPhoto silently REPLACING a photo the caller didn't ask to
    touch; an explicit delete-photo invocation is already the caller's
    intent). personFields is a query parameter here (unlike
    updateContactPhoto) and the request body must be empty — see the People
    API reference for deleteContactPhoto.
    """
    result = people_request(
        "DELETE",
        f"{PEOPLE_API}/{args.resource_name}:deleteContactPhoto",
        account=args.account,
        params={"personFields": PERSON_FIELDS},
    )
    print(json.dumps(_format_contact(result.get("person", {})), indent=2))


def cmd_delete(args: argparse.Namespace) -> None:
    """Delete a contact."""
    people_request(
        "DELETE",
        f"{PEOPLE_API}/{args.resource_name}:deleteContact",
        account=args.account,
    )
    print(json.dumps({"deleted": args.resource_name}))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Construct the argument parser (extracted from main() so the CLI wiring
    is unit-testable without invoking commands)."""
    parser = argparse.ArgumentParser(
        description="Google Contacts wrapper (People API v1)"
    )
    parser.add_argument(
        "--account",
        default="1",
        choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # list
    p_list = sub.add_parser("list", help="List contacts")
    p_list.add_argument(
        "--page-size", type=int, default=100, help="Number of contacts per page"
    )
    p_list.add_argument("--page-token", help="Token for next page of results")

    # get
    p_get = sub.add_parser("get", help="Get a single contact")
    p_get.add_argument(
        "--resource-name", required=True, help='Resource name (e.g. "people/c123456")'
    )

    # search
    p_search = sub.add_parser("search", help="Search contacts")
    p_search.add_argument("--query", required=True, help="Search query string")
    p_search.add_argument(
        "--page-size", type=int, default=30, help="Max results to return"
    )

    # create
    p_create = sub.add_parser("create", help="Create a new contact")
    p_create.add_argument("--given-name", help="First name")
    p_create.add_argument("--family-name", help="Last name")
    p_create.add_argument("--email", help="Email address")
    p_create.add_argument("--phone", help="Phone number")
    p_create.add_argument("--organization", help="Organization/company name")
    p_create.add_argument("--title", help="Job title")
    p_create.add_argument("--notes", help="Notes/biography")

    # update
    p_update = sub.add_parser(
        "update",
        help="Update an existing contact",
        description=(
            "Update an existing contact.\n\n"
            "Email addresses can be changed three ways:\n"
            "  --email X            REPLACE-ALL: discards every existing address "
            'and sets the list to exactly [X]. --email "" clears all addresses. '
            "This is destructive to any other addresses on the contact.\n"
            "  --add-email X        Add X, keeping every existing address "
            "(no-op if already present). Repeatable.\n"
            "  --remove-email X     Remove exactly X, keeping every other address "
            "(no-op, not an error, if absent). Repeatable.\n"
            "--email cannot be combined with --add-email/--remove-email. The "
            "address-level flags read the contact first, so they refresh the etag "
            "automatically; --etag is required only for plain field updates."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_update.add_argument(
        "--resource-name", required=True, help='Resource name (e.g. "people/c123456")'
    )
    p_update.add_argument(
        "--etag",
        help="Contact etag (from get/list; required for plain field updates. "
        "Not required for --add-email/--remove-email, which read a fresh etag.)",
    )
    p_update.add_argument("--given-name", help="Updated first name")
    p_update.add_argument("--family-name", help="Updated last name")
    p_update.add_argument(
        "--email",
        help="REPLACE-ALL the email list with this single address (destructive: "
        'discards any other addresses). Use "" to clear all. For non-destructive '
        "changes use --add-email/--remove-email.",
    )
    p_update.add_argument(
        "--add-email",
        action="append",
        metavar="ADDR",
        help="Add an email address, preserving existing ones (repeatable).",
    )
    p_update.add_argument(
        "--remove-email",
        action="append",
        metavar="ADDR",
        help="Remove an email address, preserving the others (repeatable; "
        "no-op if absent).",
    )
    p_update.add_argument("--phone", help="Updated phone")
    p_update.add_argument("--organization", help="Updated organization")
    p_update.add_argument("--title", help="Updated job title")
    p_update.add_argument("--notes", help="Updated notes")

    # set-photo
    p_set_photo = sub.add_parser(
        "set-photo",
        help="Set a contact's photo (non-destructive by default)",
        description=(
            "Set a contact's photo from a local image file.\n\n"
            "Non-destructive by default: refuses if the contact already has "
            "a user-set photo (Google's default placeholder avatar doesn't "
            "count as 'has a photo'). Pass --replace to explicitly opt into "
            "overwriting an existing photo — mirrors the --add-email vs "
            "--email (replace-all) distinction."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_set_photo.add_argument(
        "--resource-name", required=True, help='Resource name (e.g. "people/c123456")'
    )
    p_set_photo.add_argument(
        "--photo-file",
        required=True,
        help="Path to a local image file (e.g. JPEG/PNG) to upload as the contact's photo",
    )
    p_set_photo.add_argument(
        "--replace",
        action="store_true",
        help="Explicit opt-in to overwrite an existing photo (default: refuse if one is present)",
    )

    # delete-photo
    p_delete_photo = sub.add_parser("delete-photo", help="Delete a contact's photo")
    p_delete_photo.add_argument(
        "--resource-name", required=True, help='Resource name (e.g. "people/c123456")'
    )

    # delete
    p_delete = sub.add_parser("delete", help="Delete a contact")
    p_delete.add_argument(
        "--resource-name", required=True, help='Resource name (e.g. "people/c123456")'
    )

    return parser


def main() -> None:
    global _active_account
    parser = build_parser()
    args = parser.parse_args()
    _active_account = getattr(args, "account", "1")

    try:
        {
            "list": cmd_list,
            "get": cmd_get,
            "search": cmd_search,
            "create": cmd_create,
            "update": cmd_update,
            "set-photo": cmd_set_photo,
            "delete-photo": cmd_delete_photo,
            "delete": cmd_delete,
        }[args.command](args)
    except Exception as e:
        log(f"Error: {e}")
        print(json.dumps({"error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
