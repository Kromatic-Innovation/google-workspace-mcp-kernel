#!/usr/bin/env python3
"""Hermetic tests for Maps API-key auth, 403 diagnosis and the `token` command.

No network, no `op`, no real credentials: urlopen and the op helper are stubbed.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from google_workspace_mcp_kernel import google_maps_wrapper as gm

FAKE_KEY = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKEFAKE12345"


class _Resp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(body.encode()))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("GOOGLE_MAPS_API_KEY", "GOOGLE_MAPS_1PASSWORD_ITEM", "GOOGLE_1PASSWORD_VAULT"):
        monkeypatch.delenv(var, raising=False)


def _capture(monkeypatch, response=None, error=None):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        if error:
            raise error
        return response or _Resp({"routes": []})

    monkeypatch.setattr(gm.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_env_key_sent_as_api_key_header(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_KEY)
    monkeypatch.setattr(gm, "get_access_token", lambda: pytest.fail("OAuth must not be used"))
    monkeypatch.setattr(gm, "_op_read", lambda uri: pytest.fail("op must not be read"))
    seen = _capture(monkeypatch)
    gm.compute_routes("A", "B", mode="walk")
    assert seen["headers"]["x-goog-api-key"] == FAKE_KEY
    assert "authorization" not in seen["headers"]


def test_op_key_read_uses_default_and_overridden_uri(monkeypatch):
    uris = []
    monkeypatch.setattr(gm, "_op_read", lambda uri: uris.append(uri) or FAKE_KEY)
    assert gm.load_maps_api_key() == FAKE_KEY
    monkeypatch.setenv("GOOGLE_1PASSWORD_VAULT", "V")
    monkeypatch.setenv("GOOGLE_MAPS_1PASSWORD_ITEM", "I")
    gm.load_maps_api_key()
    assert uris == [
        "op://Agent Tools/Google Maps API Key/credential",
        "op://V/I/credential",
    ]


def test_falls_back_to_oauth_bearer_when_no_key(monkeypatch):
    monkeypatch.setattr(gm, "_op_read", lambda uri: None)
    monkeypatch.setattr(gm, "get_access_token", lambda: "tok-oauth")
    seen = _capture(monkeypatch)
    gm.compute_routes("A", "B")
    assert seen["headers"]["authorization"] == "Bearer tok-oauth"
    assert "x-goog-api-key" not in seen["headers"]


SCOPE_BODY = json.dumps(
    {"error": {"code": 403, "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}
)
DISABLED_BODY = json.dumps(
    {"error": {"code": 403, "status": "PERMISSION_DENIED",
               "details": [{"reason": "SERVICE_DISABLED"}],
               "message": "Routes API has not been used in project 123 before"}}
)


def test_scope_insufficient_diagnosis(monkeypatch):
    monkeypatch.setattr(gm, "_op_read", lambda uri: None)
    monkeypatch.setattr(gm, "get_access_token", lambda: "tok-oauth")
    _capture(monkeypatch, error=_http_error(403, SCOPE_BODY))
    with pytest.raises(RuntimeError) as exc:
        gm.compute_routes("A", "B")
    msg = str(exc.value)
    assert "OAuth token lacks the Routes scope; set GOOGLE_MAPS_API_KEY or store the Maps key in 1Password" in msg
    assert "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in msg  # body kept
    assert "not enabled" not in msg


def test_service_disabled_diagnosis_is_distinct(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_KEY)
    _capture(monkeypatch, error=_http_error(403, DISABLED_BODY))
    with pytest.raises(RuntimeError) as exc:
        gm.compute_routes("A", "B")
    msg = str(exc.value)
    assert "not enabled" in msg and "SERVICE_DISABLED" in msg
    assert "lacks the Routes scope" not in msg


def test_missing_scope_alias(monkeypatch):
    assert "lacks the Routes scope" in gm.diagnose_routes_error(403, "missing_scope", "OAuth")
    assert gm.diagnose_routes_error(500, "boom", "OAuth") is None


def test_error_body_redacts_key_and_token(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_KEY)
    body = f"denied for key={FAKE_KEY} bearer ya29.abcDEF_123-xyz and AIza{'B' * 30}"
    _capture(monkeypatch, error=_http_error(400, body))
    with pytest.raises(RuntimeError) as exc:
        gm.compute_routes("A", "B")
    msg = str(exc.value)
    assert FAKE_KEY not in msg
    assert "ya29" not in msg
    assert "AIza" not in msg
    assert "[REDACTED]" in msg


def test_token_command_emits_api_key_without_oauth(monkeypatch, capsys):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", FAKE_KEY)
    monkeypatch.setattr(gm, "refresh_access_token", lambda: pytest.fail("no OAuth refresh"))
    assert gm.cmd_token(None) == 0  # type: ignore[arg-type]
    out = json.loads(capsys.readouterr().out)
    assert out["api_key"] == FAKE_KEY
    assert "access_token" not in out


def test_token_command_falls_back_to_oauth(monkeypatch, capsys):
    monkeypatch.setattr(gm, "_op_read", lambda uri: None)
    monkeypatch.setattr(gm, "refresh_access_token", lambda: {"access_token": "tok", "expires_in": 100})
    assert gm.cmd_token(None) == 0  # type: ignore[arg-type]
    out = json.loads(capsys.readouterr().out)
    assert out["access_token"] == "tok" and "api_key" not in out
