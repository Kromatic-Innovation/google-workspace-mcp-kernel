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
import urllib.error
import urllib.parse
import urllib.request

import pytest

from google_workspace_mcp_kernel import google_reauth as gr

REFRESH = "1//SECRET-REFRESH-TOKEN-VALUE-do-not-leak"
CLIENT_ID = "client-id-abcdefghijklmnop.apps.example"
CLIENT_SECRET = "client-secret-value"


class FakeOp:
    """In-memory stand-in for the `op` CLI. Records argv and stdin."""

    def __init__(self, *, fail_write: bool = False, item_exists: bool = True, corrupt_readback: bool = False,
                 fail_readback: bool = False, get_error: str | None = None, item: dict | None = None):
        self.fail_readback = fail_readback
        self.get_error = get_error
        self.item = item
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
            if path.endswith("/refresh-token") or path.endswith("/refresh_token"):
                if self.fail_readback:
                    raise RuntimeError("read denied")
                if self.corrupt_readback:
                    return "something-else\n"
                return self.store.get("refresh", "") + "\n"
            raise RuntimeError("not found")
        if args[:3] == ["op", "item", "get"]:
            if self.get_error:
                raise RuntimeError(self.get_error)
            if not self.item_exists:
                raise RuntimeError('"Google OAuth Credentials" isn\'t an item')
            return json.dumps(self.item or {"title": "x", "fields": [{"label": "refresh-token", "value": "OLD"}]})
        if args[:3] in (["op", "item", "edit"], ["op", "item", "create"]):
            if self.fail_write:
                raise RuntimeError(f"service account lacks write access (token {REFRESH})")
            template = json.loads(input_text)
            self.template = template
            self.store["refresh"] = next(
                f["value"] for f in template["fields"] if f["label"] in ("refresh-token", "refresh_token")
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
        def hit():
            try:
                urllib.request.urlopen(cb, timeout=10).read()
            except OSError:  # incl. HTTPError 400 / server already shut down
                pass

        threading.Thread(target=hit, daemon=True).start()
        return True

    monkeypatch.setattr(gr.webbrowser, "open", fake_open)


def stub_google(monkeypatch, *, exchange=None, refresh=None, calls=None, refresh_error=None):
    exchange = {"refresh_token": REFRESH, "access_token": "acc"} if exchange is None else exchange
    refresh = {"access_token": "acc2", "expires_in": 3599} if refresh is None else refresh

    def fake_token_request(params):
        if calls is not None:
            calls.append(dict(params))
        if params["grant_type"] == "refresh_token" and refresh_error:
            raise gr.ReauthError(refresh_error)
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


def test_readback_mismatch_is_a_failed_save_with_fallback(env, monkeypatch, capsys, tmp_path):
    env.corrupt_readback = True
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    assert "did not match" in out.err
    assert len(list((tmp_path / "fallback").iterdir())) == 1
    assert "Verified" not in out.out


def test_readback_read_failure_is_unconfirmed_not_failed(env, monkeypatch, capsys, tmp_path):
    env.fail_readback = True
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_UNCONFIRMED
    assert "could not confirm" in out.err
    assert "NOT confirmed saved" not in out.err and "could not save" not in out.err
    assert "Verified" not in out.out
    assert not (tmp_path / "fallback").exists()  # no fallback file
    assert env.store["refresh"] == REFRESH  # it WAS saved


def test_refresh_exchange_failure_leaves_1password_untouched(env, monkeypatch, capsys, tmp_path):
    stub_browser(monkeypatch)
    stub_google(monkeypatch, refresh_error="Google token endpoint rejected the request (invalid_grant)")
    rc, out = run(capsys)
    assert rc == 1
    assert "NOT modified" in out.err
    assert not [c for c in env.calls if c[:3] in (["op", "item", "get"], ["op", "item", "edit"], ["op", "item", "create"])]
    assert env.store == {}
    assert not (tmp_path / "fallback").exists()


def test_exchange_happens_before_save(env, monkeypatch, capsys):
    order = []
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    inner = gr._token_request
    monkeypatch.setattr(gr, "_token_request", lambda p: (order.append(p["grant_type"]), inner(p))[1])
    orig_save = gr._save_refresh_token
    monkeypatch.setattr(gr, "_save_refresh_token", lambda a, t: (order.append("save"), orig_save(a, t))[1])
    rc, _ = run(capsys)
    assert rc == 0
    assert order == ["authorization_code", "refresh_token", "save"]


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyError("x"), KeyboardInterrupt()])
def test_unexpected_exception_after_token_exists_writes_fallback(env, monkeypatch, capsys, tmp_path, exc):
    stub_browser(monkeypatch)
    stub_google(monkeypatch)

    def explode(account, token):
        raise exc

    monkeypatch.setattr(gr, "_save_refresh_token", explode)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    files = list((tmp_path / "fallback").iterdir())
    assert len(files) == 1 and files[0].read_text().strip() == REFRESH
    assert str(files[0]) in out.err


def test_malformed_item_json_writes_fallback(env, monkeypatch, capsys, tmp_path):
    env.item = None
    orig = env.__call__
    def bad_get(args, **kw):
        if args[:3] == ["op", "item", "get"]:
            return "not json{"
        return orig(args, **kw)
    monkeypatch.setattr(gr, "run_op", bad_get)
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    assert len(list((tmp_path / "fallback").iterdir())) == 1


def test_fallback_write_failure_reports_lost_token(env, monkeypatch, capsys):
    env.fail_write = True
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    def nope(account, token):
        raise OSError("disk full")
    monkeypatch.setattr(gr, "_write_fallback", nope)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    assert "LOST" in out.err


@pytest.mark.parametrize(
    "msg",
    ["[ERROR] permission denied: service account cannot read this vault", "item not found", "1Password CLI (`op`) not found."],
)
def test_only_isnt_an_item_creates(env, monkeypatch, capsys, msg, tmp_path):
    env.get_error = msg
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == gr.EXIT_SAVE_FAILED
    assert not [c for c in env.calls if c[:3] in (["op", "item", "create"], ["op", "item", "edit"])]
    assert len(list((tmp_path / "fallback").iterdir())) == 1


def test_legacy_underscore_field_updated_and_other_fields_survive(env, monkeypatch, capsys):
    env.item = {
        "title": "x",
        "fields": [
            {"label": "client_id", "value": "keep-id"},
            {"label": "refresh_token", "value": "OLD"},
            {"label": "notes", "value": "keep-notes"},
        ],
    }
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, out = run(capsys)
    assert rc == 0
    by_label = {f["label"]: f["value"] for f in env.template["fields"]}
    assert by_label == {"client_id": "keep-id", "refresh_token": REFRESH, "notes": "keep-notes"}


def test_missing_field_is_appended(env, monkeypatch, capsys):
    env.item = {"title": "x", "fields": [{"label": "other", "value": "keep"}]}
    stub_browser(monkeypatch)
    stub_google(monkeypatch)
    rc, _ = run(capsys)
    assert rc == 0
    by_label = {f["label"]: f["value"] for f in env.template["fields"]}
    assert by_label == {"other": "keep", "refresh-token": REFRESH}


def test_state_mismatch_never_exchanged(env, monkeypatch, capsys):
    # A forged callback is answered 400 and ignored; with nothing valid ever
    # arriving, the wait times out and the code is never exchanged.
    monkeypatch.setattr(gr, "CALLBACK_TIMEOUT_SECONDS", 0.5)
    stub_browser(monkeypatch, mutate=lambda p: {**p, "state": "forged"})
    calls = []
    stub_google(monkeypatch, calls=calls)
    rc, out = run(capsys)
    assert rc == 1
    assert "Timed out" in out.err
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


def _http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:  # server already shut down after the first valid response
        return None


def test_bad_requests_do_not_end_the_wait_and_first_valid_wins(monkeypatch):
    statuses = []

    def fake_open(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        base = q["redirect_uri"][0]
        good = urllib.parse.urlencode({"code": "the-code", "state": q["state"][0]})

        def drive():
            statuses.append(_http_get(base.replace("/callback", "/favicon.ico")))
            statuses.append(_http_get(base + "?code=evil"))  # no state
            statuses.append(_http_get(base + "?code=evil&state=wrong"))
            statuses.append(_http_get(base + "?error=x&state=" + urllib.parse.quote("é\u2603")))  # non-ASCII
            statuses.append(_http_get(base + "?" + good))
            statuses.append(_http_get(base + "?code=second&state=" + q["state"][0]))  # after the first

        threading.Thread(target=drive, daemon=True).start()
        return True

    monkeypatch.setattr(gr.webbrowser, "open", fake_open)
    code, _ = gr._authorize("cid", port=0, timeout=10)
    assert code == "the-code"
    time.sleep(0.2)
    assert statuses[:5] == [404, 400, 400, 400, 200]


def test_state_compare_handles_non_ascii():
    assert gr._state_matches("é\u2603", "abc") is False
    assert gr._state_matches(None, "abc") is False
    assert gr._state_matches("abc", "abc") is True


def test_error_value_is_sanitized(monkeypatch):
    def fake_open(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        evil = urllib.parse.quote("bad\x1b[31m\nINJECT")
        cb = q["redirect_uri"][0] + f"?error={evil}&state={q['state'][0]}"
        threading.Thread(target=lambda: _http_get(cb), daemon=True).start()

    monkeypatch.setattr(gr.webbrowser, "open", fake_open)
    with pytest.raises(gr.ReauthError) as ei:
        gr._authorize("cid", port=0, timeout=10)
    assert "\x1b" not in str(ei.value).replace("\\x1b", "") and "\n" not in str(ei.value)


def test_callback_timeout_uses_module_default(monkeypatch):
    monkeypatch.setattr(gr.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(gr, "CALLBACK_TIMEOUT_SECONDS", 0.2)
    t = time.time()
    with pytest.raises(gr.ReauthError, match="Timed out"):
        gr._authorize("cid", port=0)
    assert time.time() - t < 5


def test_busy_port_is_a_clear_error():
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        with pytest.raises(gr.ReauthError, match="Could not listen"):
            gr._authorize("cid", port=s.getsockname()[1])
    finally:
        s.close()


def test_no_external_script_dependency():
    assert not hasattr(gr, "OAUTH_SCRIPT")
