#!/usr/bin/env python3
"""Hermetic tests for the self-contained google_reauth flow (issue #63).

Nothing here touches the network, the real browser, the real `op` CLI, or a
live 1Password item: `run_op`, `_token_request`, and `webbrowser.open` are
replaced. The "browser" is a stub that performs the loopback callback itself
against an ephemeral port (PORT is patched to 0).
"""

from __future__ import annotations

import json
import stat
import threading
import time
import urllib.parse
import urllib.request

import pytest

from google_workspace_mcp_kernel import google_reauth as gr

REFRESH = "1//SECRET-REFRESH-TOKEN-VALUE-do-not-leak"
CLIENT_ID = "client-id-abcdefghijklmnop.apps.example"
CLIENT_SECRET = "client-secret-value"


class FakeOp:
    """In-memory stand-in for the `op` CLI. Records argv and stdin."""

    def __init__(self, *, fail_write: bool = False, item_exists: bool = True, corrupt_readback: bool = False):
        self.fail_write = fail_write
        self.item_exists = item_exists
        self.corrupt_readback = corrupt_readback
        self.store: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.stdin: list[str | None] = []

    def __call__(self, args, *, merge_stderr=True, timeout=None, input_text=None):
        self.calls.append(list(args))
        self.stdin.append(input_text)
        if args[:2] == ["op", "read"]:
            path = args[2]
            if path.endswith("/client-id"):
                return CLIENT_ID + "\n"
            if path.endswith("/client-secret"):
                return CLIENT_SECRET + "\n"
            if path.endswith("/refresh-token"):
                if self.corrupt_readback:
                    return "something-else\n"
                return self.store.get("refresh", "") + "\n"
            raise RuntimeError("not found")
        if args[:3] == ["op", "item", "get"]:
            if not self.item_exists:
                raise RuntimeError('"Google OAuth Credentials" isn\'t an item')
            return json.dumps({"title": "x", "fields": [{"label": "refresh-token", "value": "OLD"}]})
        if args[:3] in (["op", "item", "edit"], ["op", "item", "create"]):
            if self.fail_write:
                raise RuntimeError(f"service account lacks write access (token {REFRESH})")
            template = json.loads(input_text)
            self.store["refresh"] = next(
                f["value"] for f in template["fields"] if f["label"] == "refresh-token"
            )
            return ""
        raise AssertionError(f"unexpected op call {args}")


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(gr, "PORT", 0)
    monkeypatch.setenv(gr.FALLBACK_DIR_ENV, str(tmp_path / "fallback"))
    fake = FakeOp()
    monkeypatch.setattr(gr, "run_op", fake)
    return fake


def stub_browser(monkeypatch, *, mutate=None):
    """Replace webbrowser.open with a stub that hits the loopback callback."""

    def fake_open(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        assert q["access_type"] == ["offline"]
        assert q["prompt"] == ["consent"]
        assert q["scope"] == [" ".join(gr.SCOPES)]
        params = {"code": "auth-code", "state": q["state"][0]}
        if mutate:
            params = mutate(params)
        cb = q["redirect_uri"][0] + "?" + urllib.parse.urlencode(params)
        threading.Thread(target=lambda: urllib.request.urlopen(cb, timeout=10).read(), daemon=True).start()
        return True

    monkeypatch.setattr(gr.webbrowser, "open", fake_open)


def stub_google(monkeypatch, *, exchange=None, refresh=None, calls=None):
    exchange = {"refresh_token": REFRESH, "access_token": "acc"} if exchange is None else exchange
    refresh = {"access_token": "acc2", "expires_in": 3599} if refresh is None else refresh

    def fake_token_request(params):
        if calls is not None:
            calls.append(dict(params))
        return exchange if params["grant_type"] == "authorization_code" else refresh

    monkeypatch.setattr(gr, "_token_request", fake_token_request)


def run(capsys, account="1"):
    rc = gr.main(["--account", account])
    out = capsys.readouterr()
    assert REFRESH not in out.out
    assert REFRESH not in out.err
    return rc, out


def test_success_saves_via_stdin_and_verifies(env, monkeypatch, capsys):
    stub_browser(monkeypatch)
    calls = []
    stub_google(monkeypatch, calls=calls)
    rc, out = run(capsys)
    assert rc == 0
    assert env.store["refresh"] == REFRESH
    assert "Verified" in out.out
    # token never in any op argv; it went over stdin
    assert all(REFRESH not in " ".join(c) for c in env.calls)
    assert any(s and REFRESH in s for s in env.stdin)
    assert [c["grant_type"] for c in calls] == ["authorization_code", "refresh_token"]
    assert calls[0]["redirect_uri"].startswith("http://127.0.0.1:")
    assert "EXPIRES" not in out.err


def test_creates_item_when_missing(env, monkeypatch, capsys):
    env.item_exists = False
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == 0
    assert ["op", "item", "create", "--vault", gr.OP_VAULT] in env.calls
    assert "Created" in out.out


def test_failed_save_writes_0600_file_and_hides_token(env, monkeypatch, capsys, tmp_path):
    env.fail_write = True
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    files = list((tmp_path / "fallback").iterdir())
    assert len(files) == 1
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert files[0].read_text().strip() == REFRESH
    assert str(files[0]) in out.err
    assert "DELETE" in out.err
    assert "lacks write access" in out.err  # the op failure is reported clearly
    assert "[REDACTED]" in out.err  # and scrubbed of the token


def test_readback_mismatch_keeps_recoverable_copy(env, monkeypatch, capsys, tmp_path):
    env.corrupt_readback = True
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    assert len(list((tmp_path / "fallback").iterdir())) == 1


def test_state_mismatch_rejected(env, monkeypatch, capsys):
    stub_browser(monkeypatch, mutate=lambda p: {**p, "state": "forged"})
    calls = []
    stub_google(monkeypatch, calls=calls)
    rc, out = run(capsys)
    assert rc == 1
    assert "state mismatch" in out.err
    assert calls == []  # code never exchanged


def test_google_error_callback(env, monkeypatch, capsys):
    stub_browser(monkeypatch, mutate=lambda p: {"error": "access_denied", "state": p["state"]})
    calls = []
    stub_google(monkeypatch, calls=calls)
    rc, out = run(capsys)
    assert rc == 1
    assert "access_denied" in out.err
    assert calls == []


def test_no_refresh_token_returned(env, monkeypatch, capsys):
    stub_browser(monkeypatch)
    stub_google(monkeypatch, exchange={"access_token": "acc"})
    rc, out = run(capsys)
    assert rc == 1
    assert "no refresh token" in out.err
    assert "refresh" not in env.store


def test_expiry_warning_present(env, monkeypatch, capsys):
    stub_browser(monkeypatch)
    stub_google(monkeypatch, refresh={"access_token": "a", "refresh_token_expires_in": 604671})
    rc, out = run(capsys)
    assert rc == 0
    assert "EXPIRES" in out.err
    assert "TESTING" in out.err
    assert "Publish" in out.err


def test_expiry_warning_absent(env, monkeypatch, capsys):
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == 0
    assert "EXPIRES" not in out.err


def test_expiry_warning_date():
    msg = gr._expiry_warning({"refresh_token_expires_in": 604671}, now=0)
    assert "1970-01-07 23:57" in msg


def test_callback_timeout(env, monkeypatch, capsys):
    monkeypatch.setattr(gr.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(gr, "CALLBACK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(gr, "_authorize", lambda cid, _a=gr._authorize: _a(cid, timeout=0.2))
    stub_google(monkeypatch)
    t = time.time()
    rc, out = run(capsys)
    assert rc == 1 and "Timed out" in out.err and time.time() - t < 5


def test_no_external_script_dependency():
    assert not hasattr(gr, "OAUTH_SCRIPT")
