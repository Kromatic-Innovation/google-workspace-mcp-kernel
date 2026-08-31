#!/usr/bin/env python3
"""Minimal Google Maps wrapper (Routes API).

Capabilities:
- directions: compute route between origin and destination
- distance: get travel time and distance only

Uses the same Google OAuth credentials as calendar/gmail wrappers.
Secrets loaded from 1Password.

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
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_maps_wrapper`.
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

TOKEN_URL = "https://oauth2.googleapis.com/token"
ROUTES_API = "https://routes.googleapis.com"

# Module-level account override (set by --account flag before commands run)
_active_account: str = "1"


def log(message: str) -> None:
    print(f"[google-maps-wrapper] {message}", file=sys.stderr, flush=True)


def die(message: str, code: int = 1) -> int:
    print(json.dumps({"error": message}), file=sys.stdout)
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


def _load_creds_from_op() -> tuple[str, str, str] | None:
    """Try loading credentials from 1Password (primary source)."""
    creds_item = OP_CREDS_ITEMS.get(_active_account, OP_CREDS_ITEMS["1"])
    client_base = f"op://{OP_VAULT}/{OP_CLIENT_ITEM}"
    creds_base = f"op://{OP_VAULT}/{creds_item}"

    client_id = _op_read(f"{client_base}/client-id") or _op_read(f"{client_base}/client_id")
    client_secret = _op_read(f"{client_base}/client-secret") or _op_read(f"{client_base}/client_secret")
    if not client_id or not client_secret:
        client_id = _op_read(f"{creds_base}/client-id") or _op_read(f"{creds_base}/client_id")
        client_secret = _op_read(f"{creds_base}/client-secret") or _op_read(f"{creds_base}/client_secret")

    refresh_token = _op_read(f"{creds_base}/refresh-token") or _op_read(f"{creds_base}/refresh_token")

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
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        raise RuntimeError(f"Token refresh failed ({e.code}): {err_body}")


def get_access_token() -> str:
    return refresh_access_token()["access_token"]


def cmd_token(_args: argparse.Namespace) -> int:
    """Emit a JSON object with the freshly refreshed access token and its
    `expires_in` (seconds). Used by callers that want to talk to the
    Google Routes REST API directly and only need this wrapper for the
    OAuth/1Password handshake (see voltaire/src/maps.ts).
    """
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
    token = get_access_token()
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
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-Goog-FieldMask": field_mask,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        if e.code == 403:
            if "missing_scope" in err_body.lower():
                log(
                    f"Routes API returned 403 (missing scope) for account {_active_account}. "
                    "Re-authorize with the appropriate Routes API scope."
                )
            else:
                log(
                    f"Routes API returned 403 (permission denied) for account {_active_account}. "
                    "The Routes API may not be enabled for this project."
                )
        raise RuntimeError(f"Routes API error {e.code}: {err_body}")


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
            print(json.dumps({"error": "No route found"}))
            return 1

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
        help="Print a JSON {access_token, expires_in} for direct REST callers",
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

    if args.command == "token":
        return cmd_token(args)
    return {"directions": cmd_directions, "distance": cmd_distance}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
