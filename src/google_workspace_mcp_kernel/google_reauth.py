#!/usr/bin/env python3
"""Re-authorize Google OAuth with all required scopes.

Reads client_id/client_secret from 1Password ("Google OAuth Client" in Agent
Tools vault), runs the OAuth loopback browser flow in-process (stdlib only),
and stores the new refresh token in the per-account 1Password item. The token
is never printed and never passed on a command line; see `_save_refresh_token`
for the failure path.

Usage:  python -m google_workspace_mcp_kernel.google_reauth --account <N>

1Password items (Agent Tools vault):
  - "Google OAuth Client"          → client-id, client-secret (shared)
  - "Google OAuth Credentials"     → refresh-token (account 1)
  - "Google OAuth Credentials 2"   → refresh-token (account 2)
"""

import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    # Package-qualified import when installed/imported as
    # `google_workspace_mcp_kernel.google_reauth`.
    from .op_subprocess import run_op
except ImportError:
    # Bare import when run as a standalone script (`python3 <path>.py`) — the
    # script's own directory is on sys.path[0], so the sibling module resolves.
    from op_subprocess import run_op

OP_VAULT = os.environ.get("GOOGLE_1PASSWORD_VAULT", "Agent Tools")
OP_CLIENT_ITEM = os.environ.get("GOOGLE_1PASSWORD_CLIENT", "Google OAuth Client")
OP_CREDS_ITEMS = {
    "1": os.environ.get("GOOGLE_1PASSWORD_ITEM", "Google OAuth Credentials"),
    "2": os.environ.get("GOOGLE_1PASSWORD_ITEM_2", "Google OAuth Credentials 2"),
}

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

HOST = "127.0.0.1"
PORT = 8765
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CALLBACK_TIMEOUT_SECONDS = 300.0
# A save that fails writes the token here (mode 0600, outside any repo).
FALLBACK_DIR_ENV = "GWMK_REAUTH_FALLBACK_DIR"
REFRESH_FIELD = "refresh-token"
EXIT_SAVE_FAILED = 2


def _op_run(args: list[str]) -> str:
    """Run an op CLI command and return stdout.

    Delegates to the shared bounded runner in `op_subprocess` so the timeout
    cannot drift back out of this copy (issue #43). stderr is captured
    separately here, preserving this module's historical error text.
    """
    return run_op(args, merge_stderr=False)


def _op_read(field_path: str) -> str | None:
    """Read a field via op:// URI. Returns None on failure."""
    try:
        return _op_run(["op", "read", field_path]).strip() or None
    except RuntimeError:
        return None


def _load_client_creds() -> tuple[str, str]:
    """Load client_id and client_secret from 1Password."""
    base = f"op://{OP_VAULT}/{OP_CLIENT_ITEM}"
    client_id = _op_read(f"{base}/client-id") or _op_read(f"{base}/client_id")
    client_secret = _op_read(f"{base}/client-secret") or _op_read(f"{base}/client_secret")
    if not client_id or not client_secret:
        # Fall back to the creds item (legacy layout where all 3 fields are together)
        creds_item = OP_CREDS_ITEMS["1"]
        base2 = f"op://{OP_VAULT}/{creds_item}"
        client_id = _op_read(f"{base2}/client-id") or _op_read(f"{base2}/client_id")
        client_secret = _op_read(f"{base2}/client-secret") or _op_read(f"{base2}/client_secret")
    if not client_id or not client_secret:
        print(
            f"ERROR: Could not read client credentials from 1Password.\n"
            f"Expected item '{OP_CLIENT_ITEM}' in vault '{OP_VAULT}' "
            f"with fields 'client-id' and 'client-secret'.",
            file=sys.stderr,
        )
        sys.exit(1)
    return client_id, client_secret


class ReauthError(Exception):
    """A reauth step failed; the message is safe to print (never a token)."""


def _redact(text: str, *secrets_: str) -> str:
    for secret in secrets_:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def _token_request(params: dict[str, str]) -> dict:
    """POST to Google's token endpoint. The single network seam for tests.

    On failure raises ReauthError carrying only Google's `error` /
    `error_description`, never the request or the raw body.
    """
    req = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode(params).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
            detail = f"{body.get('error', 'unknown')}: {body.get('error_description', '')}".strip()
        except (ValueError, OSError):
            detail = f"HTTP {e.code}"
        raise ReauthError(f"Google token endpoint rejected the request ({detail})") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ReauthError(f"Could not reach Google token endpoint: {type(e).__name__}") from None


def _make_callback_handler(expected_path: str = "/callback"):
    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != expected_path:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found")
                return
            params = urllib.parse.parse_qs(parsed.query)
            self.server.auth_response = {k: v[0] for k, v in params.items()}  # type: ignore[attr-defined]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h1>Authorization received.</h1>"
                b"<p>You can close this tab and return to the terminal.</p></body></html>"
            )
            self.server.auth_event.set()  # type: ignore[attr-defined]

        def log_message(self, format, *args):  # noqa: A002
            return

    return CallbackHandler


def _authorize(
    client_id: str,
    *,
    port: int | None = None,
    timeout: float = CALLBACK_TIMEOUT_SECONDS,
) -> tuple[str, str]:
    """Run the loopback consent flow. Returns (code, redirect_uri).

    Raises ReauthError on timeout, Google-reported error, or state mismatch.
    """
    server = ThreadingHTTPServer((HOST, PORT if port is None else port), _make_callback_handler())
    server.auth_response = None  # type: ignore[attr-defined]
    server.auth_event = threading.Event()  # type: ignore[attr-defined]
    redirect_uri = f"http://{HOST}:{server.server_address[1]}/callback"
    state = secrets.token_urlsafe(24)
    auth_url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        print("Open this URL if your browser does not launch:\n")
        print(auth_url)
        print("\nWaiting for Google callback...")
        webbrowser.open(auth_url)
        if not server.auth_event.wait(timeout):  # type: ignore[attr-defined]
            raise ReauthError(f"Timed out after {timeout:g}s waiting for the Google callback.")
    finally:
        server.shutdown()
        server.server_close()

    response = server.auth_response or {}  # type: ignore[attr-defined]
    if "error" in response:
        raise ReauthError(f"Google returned an authorization error: {response['error']}")
    if not hmac.compare_digest(response.get("state", ""), state):
        raise ReauthError("OAuth state mismatch; refusing the callback (possible forged request).")
    code = response.get("code")
    if not code:
        raise ReauthError("Google callback carried no authorization code.")
    return code, redirect_uri


def _expiry_warning(token_response: dict, now: float | None = None) -> str | None:
    """Warn when Google bounds the refresh token's lifetime.

    `refresh_token_expires_in` is only present for apps in Testing mode.
    """
    seconds = token_response.get("refresh_token_expires_in")
    if seconds is None:
        return None
    try:
        seconds = int(seconds)
    except (TypeError, ValueError):
        return None
    when = datetime.fromtimestamp((time.time() if now is None else now) + seconds, tz=timezone.utc)
    days = seconds / 86400
    bar = "!" * 72 + "\n"
    return (
        "\n" + bar +
        f"WARNING: this refresh token EXPIRES on {when:%Y-%m-%d %H:%M} UTC "
        f"(in {days:.1f} days).\n"
        "Google only bounds refresh tokens like this when the OAuth consent screen is in\n"
        "TESTING mode. Publish the Google app (Google Cloud Console -> APIs & Services ->\n"
        "OAuth consent screen -> Publishing status -> Publish app), otherwise this\n"
        "account will break again on that date and need another reauth.\n"
        + bar
    )


def _fallback_path(account: str) -> Path:
    base = Path(os.environ.get(FALLBACK_DIR_ENV) or Path.home() / ".config" / "google-workspace-mcp-kernel")
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base / f"refresh-token-account-{account}-{int(time.time())}.txt"


def _write_fallback(account: str, refresh_token: str) -> Path:
    path = _fallback_path(account)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(refresh_token + "\n")
    os.chmod(path, 0o600)
    return path


def _with_refresh_field(item: dict, refresh_token: str) -> dict:
    """Return the item template with the refresh-token field set."""
    fields = item.setdefault("fields", [])
    for field in fields:
        if REFRESH_FIELD in (field.get("label"), field.get("id")):
            field["value"] = refresh_token
            return item
    fields.append({"label": REFRESH_FIELD, "type": "CONCEALED", "value": refresh_token})
    return item


def _save_refresh_token(account: str, refresh_token: str) -> None:
    """Store the refresh token in the per-account 1Password item.

    The token travels to `op` as a JSON template on STDIN (`op item edit`'s
    supported alternative to `field=value` arguments, which `op item edit
    --help` warns other processes can see), never in argv.

    Raises ReauthError if the save fails; the token is not in the message.
    """
    item_name = OP_CREDS_ITEMS.get(account)
    if not item_name:
        raise ReauthError(f"No 1Password item configured for account {account}")

    try:
        item = json.loads(_op_run(["op", "item", "get", item_name, "--vault", OP_VAULT, "--format", "json"]))
        exists = True
    except RuntimeError as e:
        msg = str(e)
        if "isn't an item" not in msg and "not found" not in msg.lower():
            raise ReauthError(_redact(f"op item get failed: {msg}", refresh_token)) from None
        exists = False
    except ValueError:
        raise ReauthError("op item get returned unparseable JSON") from None

    try:
        if exists:
            template = _with_refresh_field(item, refresh_token)
            _op_run_stdin(["op", "item", "edit", item_name, "--vault", OP_VAULT], json.dumps(template))
            print(f"Updated '{item_name}' in vault '{OP_VAULT}'.")
        else:
            template = _with_refresh_field({"title": item_name, "category": "LOGIN"}, refresh_token)
            _op_run_stdin(["op", "item", "create", "--vault", OP_VAULT], json.dumps(template))
            print(f"Created '{item_name}' in vault '{OP_VAULT}'.")
    except RuntimeError as e:
        action = "update" if exists else "create"
        raise ReauthError(_redact(f"op item {action} failed: {e}", refresh_token)) from None


def _op_run_stdin(args: list[str], input_text: str) -> str:
    return run_op(args, merge_stderr=False, input_text=input_text)


def _verify_saved_token(account: str, refresh_token: str, client_id: str, client_secret: str) -> dict:
    """Read the token back from 1Password and do one refresh exchange.

    Returns Google's refresh response. Raises ReauthError on mismatch/failure.
    """
    item_name = OP_CREDS_ITEMS[account]
    stored = _op_read(f"op://{OP_VAULT}/{item_name}/{REFRESH_FIELD}")
    if not stored or not hmac.compare_digest(stored, refresh_token):
        raise ReauthError(
            "Read-back from 1Password did not match the token just saved "
            "(or the field could not be read)."
        )
    response = _token_request({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": stored,
        "grant_type": "refresh_token",
    })
    if not response.get("access_token"):
        raise ReauthError("Refresh exchange with the saved token returned no access token.")
    return response


def _report_save_failure(account: str, refresh_token: str, reason: str) -> int:
    item_name = OP_CREDS_ITEMS[account]
    print(f"ERROR: could not save the refresh token to 1Password: {reason}", file=sys.stderr)
    try:
        path = _write_fallback(account, refresh_token)
    except OSError as e:
        print(
            f"ERROR: the fallback file could not be written either ({type(e).__name__}). "
            "The new token is LOST; run this command again.",
            file=sys.stderr,
        )
        return EXIT_SAVE_FAILED
    print(
        f"\nThe new refresh token was written to (mode 0600): {path}\n"
        f"To finish: open 1Password, vault '{OP_VAULT}', item '{item_name}', and paste the\n"
        f"file's contents into the '{REFRESH_FIELD}' field (copy with: pbcopy < {path}).\n"
        f"Then DELETE the file: rm {path}",
        file=sys.stderr,
    )
    return EXIT_SAVE_FAILED


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Re-authorize Google OAuth")
    parser.add_argument(
        "--account",
        default="1",
        choices=["1", "2"],
        help="Google account to authorize (1 = default, 2 = secondary)",
    )
    args = parser.parse_args(argv)
    account = args.account

    client_id, client_secret = _load_client_creds()

    print(f"Account: {account}")
    print(f"Client ID: {client_id[:20]}...")
    print(f"Token item: {OP_CREDS_ITEMS[account]}")
    print(f"Scopes: {len(SCOPES)} ({', '.join(s.rsplit('/', 1)[-1] for s in SCOPES)})")
    if account == "2":
        print("Sign in with your SECOND Google account when prompted.")
    print()

    try:
        code, redirect_uri = _authorize(client_id)
        tokens = _token_request({
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        })
    except ReauthError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        print(
            "ERROR: Google returned no refresh token. Revoke this app's access at "
            "https://myaccount.google.com/permissions and run this command again.",
            file=sys.stderr,
        )
        return 1

    try:
        _save_refresh_token(account, refresh_token)
    except ReauthError as e:
        return _report_save_failure(account, refresh_token, str(e))

    try:
        refreshed = _verify_saved_token(account, refresh_token, client_id, client_secret)
    except ReauthError as e:
        print(f"ERROR: saved, but verification failed: {_redact(str(e), refresh_token)}", file=sys.stderr)
        # A read-back mismatch means the stored copy is suspect: keep a recoverable copy.
        if "Read-back" in str(e):
            return _report_save_failure(account, refresh_token, str(e))
        return 1
    print("Verified: token read back from 1Password and refreshed successfully.")

    warning = _expiry_warning(tokens) or _expiry_warning(refreshed)
    if warning:
        print(warning, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
