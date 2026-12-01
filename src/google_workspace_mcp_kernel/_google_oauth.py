"""Shared OAuth / token-cache / 1Password helpers for the Google wrappers.

Private module (issue #71). The seven ``*_wrapper.py`` files used to each carry
a copy of this boilerplate; the single definition now lives here.

Laziness contract
-----------------
Tests (and ``main()``) monkeypatch *wrapper* module attributes -- ``op_run`` /
``_op_run``, ``_op_item_fields``, ``refresh_access_token``, ``load_creds``,
``_active_account``, ``log``, ``_token_cache_path`` ... -- and expect the shared
logic to see the patched value. So the ``make_*`` factories below take the
wrapper's ``globals()`` dict (``ns``) and resolve every wrapper-owned name from
it *at call time*, never at import. A wrapper binds the results with plain
assignments (no ``def``), e.g.::

    load_creds = _google_oauth.make_load_creds(globals())

``account_param=True`` reproduces the contacts wrapper's public signatures
(``fn(..., account=None)``, an explicit argument beats ``_active_account``);
the default reproduces the other wrappers' no-argument signatures.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    # Package-qualified import when imported as
    # `google_workspace_mcp_kernel._google_oauth`.
    from .google_auth_errors import structured_error
    from .op_subprocess import read_op_item_fields, resolve_oauth_creds
except ImportError:
    # Bare import when a wrapper runs as a standalone script (`python3 <path>.py`):
    # the script's own directory is on sys.path[0].
    from google_auth_errors import structured_error
    from op_subprocess import read_op_item_fields, resolve_oauth_creds

OP_VAULT = os.environ.get("GOOGLE_1PASSWORD_VAULT", "Agent Tools")
OP_CLIENT_ITEM = os.environ.get("GOOGLE_1PASSWORD_CLIENT", "Google OAuth Client")
OP_CREDS_ITEMS = {
    "1": os.environ.get("GOOGLE_1PASSWORD_ITEM", "Google OAuth Credentials"),
    "2": os.environ.get("GOOGLE_1PASSWORD_ITEM_2", "Google OAuth Credentials 2"),
}
TOKEN_URL = "https://oauth2.googleapis.com/token"


# ---------------------------------------------------------------------------
# Plain helpers (no wrapper state)
# ---------------------------------------------------------------------------


def make_log(prefix: str):
    """Return a ``log(message)`` that writes ``[<prefix>] message`` to stderr."""

    def log(message: str) -> None:
        print(f"[{prefix}] {message}", file=sys.stderr, flush=True)

    return log


def die(message: str, code: int = 1) -> int:
    print(json.dumps(structured_error(message)), file=sys.stdout)
    return code


def normalize_label(label: str) -> str:
    return label.strip().lower().replace("-", "_")


def field(fields: dict[str, str], *names: str) -> str | None:
    """Hyphen/underscore-tolerant lookup against a normalized field map."""
    for name in names:
        val = fields.get(normalize_label(name))
        if val:
            return val
    return None


def token_cache_path_for(account: str) -> str:
    base = os.environ.get("GWORKSPACE_TOKEN_CACHE_DIR") or os.path.join(
        os.path.expanduser("~"), ".cache", "gworkspace"
    )
    return os.path.join(base, f"token-acct{account}.json")


def read_cached_token_at(path: str) -> str | None:
    """Return a cached access token if present and not within 60s of expiry."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("access_token")
        expires_at = data.get("expires_at")
        if token and isinstance(expires_at, (int, float)) and expires_at > time.time() + 60:
            return token
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def write_cached_token_at(path: str, access_token: str, expires_at: float) -> None:
    """Atomically persist the access token with 0600 perms. Best-effort."""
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


def exchange_refresh_token(token_url: str, creds: tuple[str, str, str]) -> dict:
    """Exchange the refresh token for an access token. Returns the full
    token response (`access_token`, `expires_in`, `token_type`, ...).
    """
    client_id, client_secret, refresh_token = creds
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode()
    req = urllib.request.Request(
        token_url,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")
        raise RuntimeError(f"Token refresh failed ({e.code}): {err_body}")


def _acct(ns: dict, account: str | None) -> str:
    # `_active_account` must be resolved at call time (main() reassigns it).
    return account if account is not None else ns["_active_account"]


# ---------------------------------------------------------------------------
# Factories: bind the shared logic to one wrapper's namespace (`globals()`)
# ---------------------------------------------------------------------------


def make_op_item_fields(ns: dict, runner_name: str):
    """``_op_item_fields(item, vault)``; the `op` runner (``op_run`` or
    ``_op_run``, per wrapper) is looked up in ``ns`` per call."""

    def _op_item_fields(item: str, vault: str) -> dict[str, str]:
        """Read one 1Password item via a single `op item get --format json` and
        return a {normalized_label: value} map.

        Raises OpItemReadError when the item could not be read (non-zero `op`
        exit, timeout, or unparseable output) — never an empty map, which would be
        indistinguishable from an item that lacks the fields (issues #60, #68).
        """
        return read_op_item_fields(item, vault, ns[runner_name])

    return _op_item_fields


def make_token_cache(ns: dict, account_param: bool = False):
    """Return ``(_token_cache_path, _read_cached_token, _write_cached_token)``."""
    if account_param:

        def _token_cache_path(account: str | None = None) -> str:
            return token_cache_path_for(_acct(ns, account))

        def _read_cached_token(account: str | None = None) -> str | None:
            return read_cached_token_at(ns["_token_cache_path"](account))

        def _write_cached_token(access_token: str, expires_at: float, account: str | None = None) -> None:
            write_cached_token_at(ns["_token_cache_path"](account), access_token, expires_at)

    else:

        def _token_cache_path() -> str:
            return token_cache_path_for(ns["_active_account"])

        def _read_cached_token() -> str | None:
            return read_cached_token_at(ns["_token_cache_path"]())

        def _write_cached_token(access_token: str, expires_at: float) -> None:
            write_cached_token_at(ns["_token_cache_path"](), access_token, expires_at)

    return _token_cache_path, _read_cached_token, _write_cached_token


def _load_creds_from_op_impl(ns: dict, account: str) -> tuple[str, str, str] | None:
    creds_items = ns["OP_CREDS_ITEMS"]
    creds_item = creds_items.get(account, creds_items["1"])
    # Raises OpItemReadError when a missing field may be explained by an item
    # that could not be read; returns None only when the fields are absent.
    return resolve_oauth_creds(
        lambda item: ns["_op_item_fields"](item, ns["OP_VAULT"]), ns["OP_CLIENT_ITEM"], creds_item
    )


def make_load_creds_from_op(ns: dict, account_param: bool = False):
    if account_param:

        def _load_creds_from_op(account: str | None = None) -> tuple[str, str, str] | None:
            """Try loading credentials from 1Password (primary source).

            Collapses the per-field `op read` calls to one `op item get` per item.
            """
            return _load_creds_from_op_impl(ns, _acct(ns, account))

    else:

        def _load_creds_from_op() -> tuple[str, str, str] | None:
            """Try loading credentials from 1Password (primary source).

            Collapses the per-field `op read` calls to one `op item get` per item.
            """
            return _load_creds_from_op_impl(ns, ns["_active_account"])

    return _load_creds_from_op


def _not_found(ns: dict, account: str) -> RuntimeError:
    return RuntimeError(
        f"Google OAuth credentials not found in 1Password. "
        f"Expected '{ns['OP_CLIENT_ITEM']}' (client-id, client-secret) and "
        f"'{ns['OP_CREDS_ITEMS'].get(account)}' (refresh-token) in vault '{ns['OP_VAULT']}'. "
        f"Run google_reauth.py to set up."
    )


def make_load_creds(ns: dict, account_param: bool = False):
    """``load_creds``. ``account_param=True`` is the contacts variant: it takes
    ``account=None`` and tries wrapper-owned ``_load_creds_from_env`` first."""
    if account_param:

        def load_creds(account: str | None = None) -> tuple[str, str, str]:
            """Load OAuth credentials from env vars (preferred) or 1Password."""
            account = _acct(ns, account)
            result = ns["_load_creds_from_env"](account)
            if result:
                ns["log"](f"Loaded credentials for account {account} from env")
                return result
            result = ns["_load_creds_from_op"](account)
            if result:
                ns["log"](f"Loaded credentials for account {account} from 1Password")
                return result
            raise _not_found(ns, account)

    else:

        def load_creds() -> tuple[str, str, str]:
            """Load OAuth credentials from 1Password."""
            result = ns["_load_creds_from_op"]()
            if result:
                ns["log"](f"Loaded credentials for account {ns['_active_account']} from 1Password")
                return result
            raise _not_found(ns, ns["_active_account"])

    return load_creds


def make_refresh_access_token(ns: dict, account_param: bool = False):
    if account_param:

        def refresh_access_token(account: str | None = None) -> dict:
            """Exchange the refresh token for an access token. Returns the full
            token response (`access_token`, `expires_in`, `token_type`, ...).
            """
            account = _acct(ns, account)
            return exchange_refresh_token(ns["TOKEN_URL"], ns["load_creds"](account))

    else:

        def refresh_access_token() -> dict:
            """Exchange the refresh token for an access token. Returns the full
            token response (`access_token`, `expires_in`, `token_type`, ...).
            """
            return exchange_refresh_token(ns["TOKEN_URL"], ns["load_creds"]())

    return refresh_access_token


def make_get_access_token(ns: dict, account_param: bool = False):
    """Cached ``get_access_token`` (cache hit -> zero `op` shell-outs)."""
    if account_param:

        def get_access_token(account: str | None = None) -> str:
            account = _acct(ns, account)
            cached = ns["_read_cached_token"](account)
            if cached:
                return cached
            data = ns["refresh_access_token"](account)
            token = data["access_token"]
            ns["_write_cached_token"](token, time.time() + int(data.get("expires_in", 3600)), account)
            return token

    else:

        def get_access_token() -> str:
            cached = ns["_read_cached_token"]()
            if cached:
                return cached
            data = ns["refresh_access_token"]()
            token = data["access_token"]
            ns["_write_cached_token"](token, time.time() + int(data.get("expires_in", 3600)))
            return token

    return get_access_token
