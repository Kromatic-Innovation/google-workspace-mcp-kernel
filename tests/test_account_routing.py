#!/usr/bin/env python3
"""Regression tests for per-account routing in google_contacts_wrapper
(issue #24).

Before the fix, ``get_access_token(account)`` silently ignored its ``account``
argument when the module was imported as a library: the token-cache key and the
credential loaders read the module-global ``_active_account`` (only ever
assigned in ``main()``), so every in-process call for account ``"2"`` minted and
returned an **account-1** token. These tests pin the corrected behaviour — an
explicit ``account`` argument always wins, and ``_active_account`` is only the
default — and are fully hermetic: monkeypatched credential sources and a
monkeypatched token/People endpoint, no live Google calls, no ``op``, no network.
"""

from __future__ import annotations

import io
import json
import sys
import time
import urllib.error
import urllib.parse

import pytest

from google_workspace_mcp_kernel import google_contacts_wrapper as mod


class _FakeResp:
    """Minimal context-manager stand-in for a urllib response."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _tmp_cache(tmp_path, monkeypatch):
    """Redirect the token cache to a temp dir and pin the active account to '1'
    (its default) so every test proves the *explicit argument* wins, not the
    global."""
    monkeypatch.setenv("GWORKSPACE_TOKEN_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "_active_account", "1")
    return tmp_path


def _fake_load_creds(account=None):
    """Account-keyed credential source: distinct refresh token per account."""
    account = account if account is not None else mod._active_account
    return ("cid", "secret", f"refresh-{account}")


def _token_echo_urlopen(req, timeout=30):
    """Token endpoint that echoes the refresh token back as the access token so
    different credentials produce demonstrably different tokens."""
    assert req.full_url == mod.TOKEN_URL
    refresh = urllib.parse.parse_qs(req.data.decode())["refresh_token"][0]
    return _FakeResp(
        json.dumps(
            {"access_token": f"access-{refresh}", "expires_in": 3600, "token_type": "Bearer"}
        ).encode()
    )


# ---------------------------------------------------------------------------
# AC1: get_access_token("1") vs get_access_token("2") resolve different creds
#      with _active_account left at its default.
# ---------------------------------------------------------------------------


def test_get_access_token_routes_by_argument_not_global(monkeypatch):
    monkeypatch.setattr(mod, "load_creds", _fake_load_creds)
    monkeypatch.setattr(mod.urllib.request, "urlopen", _token_echo_urlopen)

    # _active_account is pinned to "1" by the fixture; the explicit arg must win.
    t1 = mod.get_access_token("1")
    t2 = mod.get_access_token("2")

    assert t1 != t2
    assert t1 == "access-refresh-1"
    assert t2 == "access-refresh-2"


def test_get_access_token_in_process_accounts_do_not_share_token(monkeypatch):
    """The exact reported symptom: in-process, the two accounts returned the
    same token object. They must now differ."""
    monkeypatch.setattr(mod, "load_creds", _fake_load_creds)
    monkeypatch.setattr(mod.urllib.request, "urlopen", _token_echo_urlopen)
    assert mod.get_access_token("1") != mod.get_access_token("2")


# ---------------------------------------------------------------------------
# AC2: per-account token cache slots are distinct.
# ---------------------------------------------------------------------------


def test_token_cache_path_is_per_account():
    assert mod._token_cache_path("1") != mod._token_cache_path("2")


def test_cached_token_is_not_cross_read_between_accounts():
    mod._write_cached_token("tok-2", time.time() + 3600, "2")
    # A read for account "1" must not see account "2"'s token.
    assert mod._read_cached_token("1") is None
    assert mod._read_cached_token("2") == "tok-2"


# ---------------------------------------------------------------------------
# AC3: _load_creds_from_env selects the right refresh-token env var by argument,
#      regardless of _active_account.
# ---------------------------------------------------------------------------


def test_load_creds_from_env_selects_var_by_argument(monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN", "rt1")
    monkeypatch.setenv("GOOGLE_OAUTH_REFRESH_TOKEN_2", "rt2")

    assert mod._load_creds_from_env("2") == ("cid", "secret", "rt2")
    assert mod._load_creds_from_env("1") == ("cid", "secret", "rt1")

    # Flip the global; the explicit argument must still win.
    monkeypatch.setattr(mod, "_active_account", "2")
    assert mod._load_creds_from_env("1") == ("cid", "secret", "rt1")
    assert mod._load_creds_from_env("2") == ("cid", "secret", "rt2")


# ---------------------------------------------------------------------------
# AC4: _load_creds_from_op selects the account-2 1Password item by argument,
#      regardless of _active_account. `op` is never invoked.
# ---------------------------------------------------------------------------


def test_load_creds_from_op_selects_item_by_argument(monkeypatch):
    seen: list[str] = []

    def _fake_item_fields(item, vault):
        seen.append(item)
        if item == mod.OP_CREDS_ITEMS["2"]:
            return {"client_id": "c2", "client_secret": "s2", "refresh_token": "r2"}
        if item == mod.OP_CREDS_ITEMS["1"]:
            return {"client_id": "c1", "client_secret": "s1", "refresh_token": "r1"}
        return {}  # OP_CLIENT_ITEM -> fall back to creds item for client id/secret

    monkeypatch.setattr(mod, "_op_item_fields", _fake_item_fields)

    # _active_account pinned to "1" by fixture; ask for account "2".
    assert mod._load_creds_from_op("2") == ("c2", "s2", "r2")
    assert mod.OP_CREDS_ITEMS["2"] in seen
    assert mod.OP_CREDS_ITEMS["1"] not in seen


# ---------------------------------------------------------------------------
# AC5: end-to-end regression — a People API that only accepts an account-2
#      bearer returns 200 for a get_access_token("2")-authenticated request,
#      and 404 for the account-1 control (the exact reported shape).
# ---------------------------------------------------------------------------


def test_people_request_routes_account_2_end_to_end(monkeypatch):
    monkeypatch.setattr(mod, "load_creds", _fake_load_creds)

    def _urlopen(req, timeout=30):
        if req.full_url == mod.TOKEN_URL:
            refresh = urllib.parse.parse_qs(req.data.decode())["refresh_token"][0]
            return _FakeResp(
                json.dumps({"access_token": f"bearer-{refresh}", "expires_in": 3600}).encode()
            )
        # People API: only the account-2 bearer is recognized.
        if req.headers.get("Authorization") == "Bearer bearer-refresh-2":
            return _FakeResp(
                json.dumps(
                    {"resourceName": "people/c1", "names": [{"displayName": "Acct2 Person"}]}
                ).encode()
            )
        raise urllib.error.HTTPError(
            req.full_url,
            404,
            "Not Found",
            {},
            io.BytesIO(b'{"error":{"code":404,"status":"NOT_FOUND"}}'),
        )

    monkeypatch.setattr(mod.urllib.request, "urlopen", _urlopen)

    # Account "2" is accepted (today, pre-fix, this 404s).
    result = mod.people_request("GET", f"{mod.PEOPLE_API}/people/c1", account="2")
    assert result["resourceName"] == "people/c1"

    # Account "1" control: the same resource 404s (mirrors evidence (C)).
    with pytest.raises(RuntimeError, match="404"):
        mod.people_request("GET", f"{mod.PEOPLE_API}/people/c1", account="1")


# ---------------------------------------------------------------------------
# AC6: CLI path unchanged — main() with --account 2 resolves account-2 creds.
# ---------------------------------------------------------------------------


def test_cli_main_account_2_resolves_account_2_credentials(monkeypatch):
    seen: dict[str, str] = {}

    def _rec_load_creds(account=None):
        account = account if account is not None else mod._active_account
        seen["account"] = account
        return ("cid", "secret", f"refresh-{account}")

    def _urlopen(req, timeout=30):
        if req.full_url == mod.TOKEN_URL:
            refresh = urllib.parse.parse_qs(req.data.decode())["refresh_token"][0]
            return _FakeResp(
                json.dumps({"access_token": f"bearer-{refresh}", "expires_in": 3600}).encode()
            )
        return _FakeResp(
            json.dumps(
                {"resourceName": "people/c1", "names": [{"displayName": "X"}]}
            ).encode()
        )

    monkeypatch.setattr(mod, "load_creds", _rec_load_creds)
    monkeypatch.setattr(mod.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(
        sys, "argv", ["prog", "--account", "2", "get", "--resource-name", "people/c1"]
    )

    mod.main()  # succeeds (no sys.exit on the success path)

    assert seen["account"] == "2"
    # main() sets the global from --account, keeping the CLI path backward compatible.
    assert mod._active_account == "2"
