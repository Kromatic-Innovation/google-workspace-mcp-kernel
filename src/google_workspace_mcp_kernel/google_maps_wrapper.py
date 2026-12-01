#!/usr/bin/env python3
"""Minimal Google Maps wrapper (Routes API).

Capabilities:
- directions: compute route between origin and destination
- distance: get travel time and distance only

Authenticates the Routes API with the Google Maps API key (env
GOOGLE_MAPS_API_KEY, else 1Password) sent as `X-Goog-Api-Key`. The Google OAuth
user token (same credentials as the calendar/gmail wrappers) is only a fallback
when no key is available: those tokens never carry a Routes scope, so the call
403s with ACCESS_TOKEN_SCOPE_INSUFFICIENT.

Examples:
  python3 scripts/google_maps_wrapper.py directions --origin "123 Main St, NYC" --destination "456 Oak Ave, Brooklyn"
  python3 scripts/google_maps_wrapper.py directions --origin "123 Main St" --destination "456 Oak Ave" --mode transit
  python3 scripts/google_maps_wrapper.py distance --origin "Home address" --destination "Office address"
  python3 scripts/google_maps_wrapper.py distance --origin "Home" --destination "SFO" --departure "2026-04-01T08:00:00-04:00"
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_maps_wrapper`.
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
    # `google_workspace_mcp_kernel.google_maps_wrapper`.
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

OP_MAPS_ITEM = os.environ.get("GOOGLE_MAPS_1PASSWORD_ITEM", "Google Maps API Key")
MAPS_KEY_ENV = "GOOGLE_MAPS_API_KEY"

TOKEN_URL = _google_oauth.TOKEN_URL
ROUTES_API = "https://routes.googleapis.com"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


# Shared OAuth / token-cache / 1Password logic lives in _google_oauth.py (issue #71);
# it resolves the names above/below from this module's globals at call time, so
# monkeypatching a wrapper attribute still takes effect.
log = _google_oauth.make_log("google-maps-wrapper")
die = _google_oauth.die
_normalize_label = _google_oauth.normalize_label
_field = _google_oauth.field
_op_item_fields = _google_oauth.make_op_item_fields(globals(), "op_run")
_load_creds_from_op = _google_oauth.make_load_creds_from_op(globals())
load_creds = _google_oauth.make_load_creds(globals())
refresh_access_token = _google_oauth.make_refresh_access_token(globals())


def _op_read(uri: str) -> str | None:
    """Read a single field via op:// URI. Returns None on failure.

    Used only by :func:`load_maps_api_key`, where an unreadable key correctly
    falls back to OAuth. The OAuth credential load does NOT use it: there a
    swallowed failure would read as "credentials not found" (issue #68).
    """
    try:
        val = op_run(["op", "read", uri]).strip()
        return val or None
    except RuntimeError:
        return None


def load_maps_api_key() -> str | None:
    """Return the Maps API key, or None when none is configured.

    Env `GOOGLE_MAPS_API_KEY` wins; otherwise `op read` of
    `op://<vault>/<GOOGLE_MAPS_1PASSWORD_ITEM>/credential`. The vault/item are
    read at call time so they can be overridden per run. The key is never
    logged.
    """
    env_key = os.environ.get(MAPS_KEY_ENV, "").strip()
    if env_key:
        return env_key
    vault = os.environ.get("GOOGLE_1PASSWORD_VAULT", OP_VAULT)
    item = os.environ.get("GOOGLE_MAPS_1PASSWORD_ITEM", OP_MAPS_ITEM)
    return _op_read(f"op://{vault}/{item}/credential")


def redact(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Strip credentials from an error body before it is logged or raised."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"AIza[0-9A-Za-z_\-]{20,}", "[REDACTED]", text)
    text = re.sub(r"ya29\.[0-9A-Za-z_\-]+", "[REDACTED]", text)
    text = re.sub(r"(?i)(bearer\s+)[0-9A-Za-z._\-]+", r"\1[REDACTED]", text)
    return text


def diagnose_routes_error(code: int, body: str, auth_kind: str) -> str | None:
    """Return a recovery hint for a Routes API HTTP error, or None."""
    if code != 403:
        return None
    lowered = body.lower()
    if "service_disabled" in lowered or "has not been used in project" in lowered:
        return (
            "Routes API is not enabled for the Google Cloud project that owns "
            "this credential; enable routes.googleapis.com and retry."
        )
    if "access_token_scope_insufficient" in lowered or "missing_scope" in lowered:
        return (
            "OAuth token lacks the Routes scope; set GOOGLE_MAPS_API_KEY or "
            "store the Maps key in 1Password."
        )
    return (
        f"Routes API returned 403 (permission denied) using {auth_kind} auth; "
        "check the credential's API restrictions."
    )


def get_access_token() -> str:
    return refresh_access_token()["access_token"]


def cmd_token(_args: argparse.Namespace) -> int:
    """Emit a JSON object with credentials for direct Routes callers.

    With a Maps API key available, emits `{api_key, expires_in, token_type}`
    (no OAuth refresh). Otherwise falls back to the freshly refreshed OAuth
    `{access_token, expires_in, token_type}`. Used by callers that want to talk to the
    Google Routes REST API directly and only need this wrapper for the
    OAuth/1Password handshake (see voltaire/src/maps.ts).
    """
    api_key = load_maps_api_key()
    if api_key:
        # Preferred: the Maps API key. No OAuth refresh needed. Consumers
        # parse this stdout directly; it must never be logged.
        print(json.dumps({"api_key": api_key, "expires_in": 3600, "token_type": "ApiKey"}))
        return 0
    data = refresh_access_token()
    out = {
        "access_token": data["access_token"],
        "expires_in": int(data.get("expires_in", 3600)),
        "token_type": data.get("token_type", "Bearer"),
    }
    print(json.dumps(out))
    return 0


TRAVEL_MODE_MAP = {
    "drive": "DRIVE",
    "transit": "TRANSIT",
    "walk": "WALK",
    "bicycle": "BICYCLE",
    "two_wheeler": "TWO_WHEELER",
}


def compute_routes(
    origin: str,
    destination: str,
    mode: str = "drive",
    departure_time: str | None = None,
) -> dict:
    """Call the Routes API computeRoutes endpoint."""
    api_key = load_maps_api_key()
    if api_key:
        auth_headers = {"X-Goog-Api-Key": api_key}
        secret = api_key
        auth_kind = "API key"
    else:
        log("No Maps API key (GOOGLE_MAPS_API_KEY / 1Password); falling back to OAuth token")
        secret = get_access_token()
        auth_headers = {"Authorization": f"Bearer {secret}"}
        auth_kind = "OAuth"
    travel_mode = TRAVEL_MODE_MAP.get(mode.lower(), "DRIVE")

    payload: dict = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": travel_mode,
        "computeAlternativeRoutes": False,
        "languageCode": "en-US",
        "units": "IMPERIAL",
    }

    if departure_time:
        payload["departureTime"] = departure_time

    # Request specific fields to keep response concise
    field_mask = "routes.duration,routes.distanceMeters,routes.polyline.encodedPolyline,routes.legs.duration,routes.legs.distanceMeters,routes.legs.startLocation,routes.legs.endLocation,routes.legs.steps.navigationInstruction,routes.legs.steps.distanceMeters,routes.legs.steps.staticDuration"

    url = f"{ROUTES_API}/directions/v2:computeRoutes"
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            **auth_headers,
            "Content-Type": "application/json",
            "X-Goog-FieldMask": field_mask,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = redact(e.read().decode(errors="replace"), (secret,))
        hint = diagnose_routes_error(e.code, err_body, auth_kind)
        if hint:
            log(f"{hint} (account {_active_account})")
        raise RuntimeError(f"Routes API error {e.code}: {err_body}" + (f" -- {hint}" if hint else ""))


def cmd_directions(args: argparse.Namespace) -> int:
    """Get full route directions."""
    try:
        result = compute_routes(
            args.origin, args.destination,
            mode=args.mode,
            departure_time=args.departure,
        )
        print(json.dumps(result, indent=2))
        return 0
    except RuntimeError as err:
        return die(str(err))


def cmd_distance(args: argparse.Namespace) -> int:
    """Get travel time and distance only."""
    try:
        result = compute_routes(
            args.origin, args.destination,
            mode=args.mode,
            departure_time=args.departure,
        )
        routes = result.get("routes", [])
        if not routes:
            return die("No route found")

        route = routes[0]
        duration_str = route.get("duration", "0s")
        distance_m = route.get("distanceMeters", 0)

        # Parse duration (e.g., "1234s" -> minutes)
        seconds = int(duration_str.rstrip("s")) if duration_str.endswith("s") else 0
        minutes = seconds // 60

        distance_km = distance_m / 1000
        distance_mi = distance_km * 0.621371

        summary = {
            "origin": args.origin,
            "destination": args.destination,
            "mode": args.mode,
            "duration_seconds": seconds,
            "duration_minutes": minutes,
            "duration_text": f"{minutes} min" if minutes < 60 else f"{minutes // 60}h {minutes % 60}m",
            "distance_meters": distance_m,
            "distance_miles": round(distance_mi, 1),
        }
        if args.departure:
            summary["departure_time"] = args.departure

        print(json.dumps(summary, indent=2))
        return 0
    except RuntimeError as err:
        return die(str(err))


def main() -> int:
    global _active_account
    parser = argparse.ArgumentParser(description="Minimal Google Maps wrapper (Routes API)")
    parser.add_argument(
        "--account", default="1", choices=["1", "2"],
        help="Google account to use (1 = default, 2 = secondary)",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser(
        "token",
        help="Print JSON credentials ({api_key|access_token, expires_in}) for direct REST callers",
    )

    p_dir = sub.add_parser("directions")
    p_dir.add_argument("--origin", required=True)
    p_dir.add_argument("--destination", required=True)
    p_dir.add_argument("--mode", default="drive", choices=["drive", "transit", "walk", "bicycle"])
    p_dir.add_argument("--departure", help="ISO 8601 departure time")

    p_dist = sub.add_parser("distance")
    p_dist.add_argument("--origin", required=True)
    p_dist.add_argument("--destination", required=True)
    p_dist.add_argument("--mode", default="drive", choices=["drive", "transit", "walk", "bicycle"])
    p_dist.add_argument("--departure", help="ISO 8601 departure time")

    args = parser.parse_args()
    _active_account = getattr(args, "account", "1")
    if not args.command:
        parser.print_help()
        return 1

    try:
        if args.command == "token":
            return cmd_token(args)
        return {"directions": cmd_directions, "distance": cmd_distance}[args.command](args)
    except Exception as e:
        # issue #67: a catch-all so any failure reaches the MCP client as
        # structured JSON on stdout, not a traceback on stderr.
        return die(str(e))


if __name__ == "__main__":
    sys.exit(main())
