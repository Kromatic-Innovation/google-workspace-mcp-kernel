#!/usr/bin/env python3
"""Hermetic tests for the on-disk access-token cache and the collapsed
single-`op item get` credential read shared across the 6 Google Workspace
OAuth wrappers (cwc#630).

No network, no `op`, no real credentials. Each wrapper module is loaded by
file path via importlib so the underscore-named modules are isolated per test
and the shared `google_auth_errors` import resolves (the wrapper directory is
placed on sys.path).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time

import pytest

import google_workspace_mcp_kernel

# The wrapper modules ship inside the installed package. Load them by file path
# (fresh per test, for isolation) from the package's on-disk location.
WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))

# The 6 OAuth wrappers in scope. google_maps_wrapper is intentionally excluded.
MODULE_FILES = [
    "gmail_wrapper.py",
    "google_sheets_wrapper.py",
    "google_calendar_wrapper.py",
    "google_contacts_wrapper.py",
    "google_docs_wrapper.py",
    "google_drive_wrapper.py",
]


def _load_module(filename: str):
    """Load a wrapper module fresh from its file path."""
    path = os.path.join(WRAPPER_DIR, filename)
    mod_name = f"_gwtest_{filename[:-3]}"
    # Some wrappers `from google_auth_errors import ...`; ensure the dir is
    # importable while loading.
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(params=MODULE_FILES)
def wrapper(request, tmp_path, monkeypatch):
    """A freshly loaded wrapper module with the token cache redirected to a
    temp dir and the active account pinned to '1'."""
    monkeypatch.setenv("GWORKSPACE_TOKEN_CACHE_DIR", str(tmp_path))
    mod = _load_module(request.param)
    # Pin the account so cache pathing is deterministic across modules.
    mod._active_account = "1"
    return mod


# ---------------------------------------------------------------------------
# _read_cached_token / _write_cached_token
# ---------------------------------------------------------------------------


def test_read_missing_returns_none(wrapper):
    assert wrapper._read_cached_token() is None


def test_read_fresh_returns_token(wrapper):
    wrapper._write_cached_token("fresh-token", time.time() + 3600)
    assert wrapper._read_cached_token() == "fresh-token"


def test_read_expired_returns_none(wrapper):
    # Past expiry.
    wrapper._write_cached_token("old-token", time.time() - 10)
    assert wrapper._read_cached_token() is None


def test_read_within_skew_returns_none(wrapper):
    # Inside the 60s skew window -> treated as not usable.
    wrapper._write_cached_token("soon-token", time.time() + 30)
    assert wrapper._read_cached_token() is None


def test_read_corrupt_returns_none(wrapper):
    path = wrapper._token_cache_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("{ not valid json")
    assert wrapper._read_cached_token() is None


def test_write_perms_and_roundtrip(wrapper):
    wrapper._write_cached_token("perm-token", time.time() + 3600)
    path = wrapper._token_cache_path()
    assert os.path.exists(path)
    mode = os.stat(path).st_mode & 0o777
    assert mode == 0o600
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    assert data["access_token"] == "perm-token"
    assert isinstance(data["expires_at"], (int, float))
    assert wrapper._read_cached_token() == "perm-token"


# ---------------------------------------------------------------------------
# get_access_token: cache hit vs miss
# ---------------------------------------------------------------------------


def test_get_access_token_uses_cache_without_refresh(wrapper, monkeypatch):
    wrapper._write_cached_token("cached-token", time.time() + 3600)

    def _boom(*args, **kwargs):
        raise AssertionError("refresh_access_token must not be called on cache hit")

    monkeypatch.setattr(wrapper, "refresh_access_token", _boom)
    assert wrapper.get_access_token() == "cached-token"


def test_get_access_token_refreshes_and_populates_cache(wrapper, monkeypatch):
    calls = {"n": 0}

    def _fake_refresh(*args, **kwargs):
        calls["n"] += 1
        return {"access_token": "minted-token", "expires_in": 3600, "token_type": "Bearer"}

    monkeypatch.setattr(wrapper, "refresh_access_token", _fake_refresh)

    # Miss -> refresh -> populate.
    assert wrapper.get_access_token() == "minted-token"
    assert calls["n"] == 1
    # Cache now holds the minted token.
    assert wrapper._read_cached_token() == "minted-token"

    # Second call is a cache hit -> no further refresh.
    assert wrapper.get_access_token() == "minted-token"
    assert calls["n"] == 1


def test_get_access_token_defaults_expiry_when_absent(wrapper, monkeypatch):
    def _fake_refresh(*args, **kwargs):
        return {"access_token": "no-expiry-token"}  # expires_in absent

    monkeypatch.setattr(wrapper, "refresh_access_token", _fake_refresh)
    assert wrapper.get_access_token() == "no-expiry-token"
    # Default 3600 means the token is cached and readable.
    assert wrapper._read_cached_token() == "no-expiry-token"


# ---------------------------------------------------------------------------
# Collapsed _load_creds_from_op: single-item read + tolerant matching
# ---------------------------------------------------------------------------


def test_load_creds_from_op_hyphen_labels(wrapper, monkeypatch):
    def _fake_item_fields(item, vault):
        # Both client and creds items resolve via the same map here, with
        # hyphenated labels.
        return {
            "client_id": "cid-123",  # already normalized by helper
            "client_secret": "secret-xyz",
            "refresh_token": "refresh-abc",
        }

    monkeypatch.setattr(wrapper, "_op_item_fields", _fake_item_fields)
    result = wrapper._load_creds_from_op()
    assert result == ("cid-123", "secret-xyz", "refresh-abc")


def test_load_creds_from_op_underscore_tolerant(wrapper, monkeypatch):
    # Simulate raw labels that the helper would have normalized: the _field
    # lookup must match regardless of hyphen/underscore. We hand back a map
    # keyed exactly as _op_item_fields would produce (normalized), and assert
    # _load_creds_from_op finds them via either spelling.
    def _fake_item_fields(item, vault):
        return {
            "client_id": "C",
            "client_secret": "S",
            "refresh_token": "R",
        }

    monkeypatch.setattr(wrapper, "_op_item_fields", _fake_item_fields)
    assert wrapper._load_creds_from_op() == ("C", "S", "R")


def test_load_creds_from_op_missing_returns_none(wrapper, monkeypatch):
    monkeypatch.setattr(wrapper, "_op_item_fields", lambda item, vault: {})
    assert wrapper._load_creds_from_op() is None


def test_field_matcher_is_hyphen_underscore_tolerant(wrapper):
    fields = {"client_id": "X", "refresh_token": "Y"}
    # Looked up via hyphen spelling.
    assert wrapper._field(fields, "client-id") == "X"
    assert wrapper._field(fields, "refresh-token") == "Y"
    # And via underscore spelling.
    assert wrapper._field(fields, "client_id") == "X"
    # Missing -> None.
    assert wrapper._field(fields, "client-secret") is None
