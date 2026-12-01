"""A failed 1Password read must not be reported as "credentials not found" (issue #60).

`_op_item_fields()` used to swallow every `op item get` failure and return an
empty field map, so a timeout, a network drop or an `op` auth failure reached
the caller as "Google OAuth credentials not found in 1Password ... Run
google_reauth.py to set up." These tests stub each wrapper's `op` runner and
assert the two cases now produce two different messages.

Hermetic: no `op`, no network, no real credentials.
"""

from __future__ import annotations

import importlib
import json
import sys

import pytest

from google_workspace_mcp_kernel import google_auth_errors, op_subprocess
from google_workspace_mcp_kernel.op_subprocess import OpCommandError, OpItemReadError

# (module, name of its `op` runner attribute)
WRAPPERS = [
    pytest.param("gmail_wrapper", "op_run", id="gmail"),
    pytest.param("google_calendar_wrapper", "op_run", id="calendar"),
    pytest.param("google_contacts_wrapper", "_op_run", id="contacts"),
    pytest.param("google_docs_wrapper", "op_run", id="docs"),
    pytest.param("google_drive_wrapper", "op_run", id="drive"),
    pytest.param("google_sheets_wrapper", "_op_run", id="sheets"),
    # issue #68: #60 missed maps' OAuth fallback.
    pytest.param("google_maps_wrapper", "op_run", id="maps"),
]

REAUTH_ADVICE = "Run google_reauth.py to set up."
SECRET = "s3cr3t-refresh-token-value"


@pytest.fixture(autouse=True)
def _no_env_creds(monkeypatch):
    # The contacts wrapper prefers pre-resolved env creds; make sure the
    # 1Password path is the one under test.
    for var in (
        "GOOGLE_OAUTH_CLIENT_ID",
        "GOOGLE_OAUTH_CLIENT_SECRET",
        "GOOGLE_OAUTH_REFRESH_TOKEN",
        "GOOGLE_OAUTH_REFRESH_TOKEN_2",
    ):
        monkeypatch.delenv(var, raising=False)


def _load(name: str):
    mod = importlib.import_module(f"google_workspace_mcp_kernel.{name}")
    mod._active_account = "1"
    return mod


def _item_json(fields: dict[str, str]) -> str:
    return json.dumps({"title": "x", "fields": [{"label": k, "value": v} for k, v in fields.items()]})


def _raise(exc: Exception):
    def _runner(args):
        raise exc

    return _runner


# --------------------------------------------------------------------------
# AC3: the two cases, by stubbing `_op_run`, produce two different messages.
# --------------------------------------------------------------------------


def test_contacts_read_failure_message():
    mod = _load("google_contacts_wrapper")
    stderr = '[ERROR] 2026/10/19 03:00:01 dial tcp: lookup my.1password.com: no such host'
    orig = mod._op_run
    mod._op_run = _raise(RuntimeError(stderr))
    try:
        with pytest.raises(OpItemReadError) as excinfo:
            mod.load_creds("1")
    finally:
        mod._op_run = orig
    msg = str(excinfo.value)
    assert "could not be read from 1Password" in msg
    assert "no such host" in msg  # carries the underlying `op` diagnostic
    assert "not a missing credential" in msg
    assert "google_reauth" not in msg  # AC2: no re-auth advice on a read failure
    assert "credentials not found" not in msg


def test_contacts_fields_absent_message():
    mod = _load("google_contacts_wrapper")
    orig = mod._op_run
    mod._op_run = lambda args: _item_json({"username": "someone"})
    try:
        with pytest.raises(RuntimeError) as excinfo:
            mod.load_creds("1")
    finally:
        mod._op_run = orig
    assert not isinstance(excinfo.value, OpItemReadError)
    msg = str(excinfo.value)
    assert "Google OAuth credentials not found in 1Password" in msg
    assert REAUTH_ADVICE in msg  # AC2: re-auth advice only in the fields-absent case
    assert "could not be read" not in msg


# --------------------------------------------------------------------------
# AC4: every sibling wrapper sharing the loader shape gets the same split.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name, runner", WRAPPERS)
def test_every_wrapper_read_failure(name, runner, monkeypatch):
    mod = _load(name)
    monkeypatch.setattr(mod, runner, _raise(OpCommandError("[ERROR] You are not currently signed in.", 1)))
    with pytest.raises(OpItemReadError) as excinfo:
        mod.load_creds()
    msg = str(excinfo.value)
    assert "could not be read from 1Password" in msg
    assert "exited with status 1" in msg  # exit status carried
    assert "not currently signed in" in msg  # stderr carried
    assert "google_reauth" not in msg


@pytest.mark.parametrize("name, runner", WRAPPERS)
def test_every_wrapper_fields_absent(name, runner, monkeypatch):
    mod = _load(name)
    monkeypatch.setattr(mod, runner, lambda args: _item_json({}))
    with pytest.raises(RuntimeError) as excinfo:
        mod.load_creds()
    assert not isinstance(excinfo.value, OpItemReadError)
    assert REAUTH_ADVICE in str(excinfo.value)


@pytest.mark.parametrize("name, runner", WRAPPERS)
def test_every_wrapper_success_unchanged(name, runner, monkeypatch):
    mod = _load(name)
    monkeypatch.setattr(
        mod,
        runner,
        lambda args: _item_json({"client-id": "C", "client_secret": "S", "refresh-token": "R"}),
    )
    assert mod.load_creds() == ("C", "S", "R")


# --------------------------------------------------------------------------
# Failure shapes: timeout, unparseable output, partial failure.
# --------------------------------------------------------------------------


def test_timeout_is_a_read_failure():
    msg = op_subprocess.timeout_message(["op", "item", "get", "x"], 30.0)
    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.read_op_item_fields("Item", "Vault", _raise(RuntimeError(msg)))
    out = str(excinfo.value)
    assert "did not respond within 30s" in out
    assert "could not be read from 1Password" in out
    assert "google_reauth" not in out
    # The full actionable timeout diagnostic survives the length bound.
    assert "removes the desktop-app container read" in out
    # ...and it classifies as a read failure, not "install the 1Password CLI".
    assert google_auth_errors.structured_error(out)["error_code"] == "op_read_failed"


def test_unparseable_output_is_a_read_failure_and_not_echoed():
    garbage = '{"fields": [{"label": "refresh-token", "value": "' + SECRET + '"'  # truncated JSON
    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.read_op_item_fields("Item", "Vault", lambda args: garbage)
    assert "not valid JSON" in str(excinfo.value)
    assert SECRET not in str(excinfo.value)


def test_non_object_json_is_a_read_failure():
    with pytest.raises(OpItemReadError):
        op_subprocess.read_op_item_fields("Item", "Vault", lambda args: "[]")


def test_long_op_output_is_bounded():
    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.read_op_item_fields("Item", "Vault", _raise(RuntimeError("x" * 5000)))
    assert len(str(excinfo.value)) < 2000


def test_read_failure_that_costs_no_field_is_ignored():
    # The client item cannot be read, but the creds item carries client
    # id/secret as well as the refresh token — the old fallback still works.
    def read(item):
        if item == "Client":
            raise OpItemReadError(item, "V", "`op item get` exited with status 1: boom")
        return {"client_id": "C", "client_secret": "S", "refresh_token": "R"}

    assert op_subprocess.resolve_oauth_creds(read, "Client", "Creds") == ("C", "S", "R")


def test_read_failure_that_may_explain_a_missing_field_raises():
    def read(item):
        if item == "Creds":
            raise OpItemReadError(item, "V", "`op item get` exited with status 1: boom")
        return {"client_id": "C", "client_secret": "S"}

    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.resolve_oauth_creds(read, "Client", "Creds")
    assert "'Creds'" in str(excinfo.value)


def test_both_items_failing_names_both():
    def read(item):
        raise OpItemReadError(item, "V", f"failed for {item}")

    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.resolve_oauth_creds(read, "Client", "Creds")
    msg = str(excinfo.value)
    assert "failed for Client" in msg and "failed for Creds" in msg


def test_read_error_message_never_contains_field_values():
    # A read error carries only the `op` diagnostic, never an item value.
    exc = OpItemReadError("Item", "Vault", "`op item get` exited with status 1: denied")
    assert SECRET not in str(exc)
    assert exc.item == "Item" and exc.vault == "Vault"


# --------------------------------------------------------------------------
# run_op carries the exit status; structured_error classifies both cases.
# --------------------------------------------------------------------------


def test_run_op_nonzero_exit_carries_returncode():
    with pytest.raises(OpCommandError) as excinfo:
        op_subprocess.run_op([sys.executable, "-c", "import sys; print('nope'); sys.exit(3)"])
    assert excinfo.value.returncode == 3
    assert str(excinfo.value) == "nope"  # message unchanged from before
    assert isinstance(excinfo.value, RuntimeError)  # existing callers still catch it


def test_structured_error_classifies_read_failure():
    exc = OpItemReadError("Item", "Vault", "`op item get` failed: could not resolve host")
    out = google_auth_errors.structured_error(str(exc))
    assert out["error_code"] == "op_read_failed"
    assert "google_reauth" not in out["suggested_action"]


def test_structured_error_missing_op_binary_is_still_op_not_found():
    with pytest.raises(OpItemReadError) as excinfo:
        op_subprocess.read_op_item_fields("Item", "Vault", _raise(RuntimeError("1Password CLI (`op`) not found.")))
    assert google_auth_errors.structured_error(str(excinfo.value))["error_code"] == "op_not_found"


def test_structured_error_still_classifies_fields_absent():
    msg = (
        "Google OAuth credentials not found in 1Password. Expected 'A' (client-id, "
        "client-secret) and 'B' (refresh-token) in vault 'V'. Run google_reauth.py to set up."
    )
    assert google_auth_errors.structured_error(msg)["error_code"] == "op_item_missing"


# --------------------------------------------------------------------------
# PR review (Seer): a genuinely missing item is a missing credential, and the
# echoed `op` text cannot hijack an OAuth-specific classification.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "op_output",
    [
        '[ERROR] 2026/10/19 03:00:01 "Google OAuth Credentials" isn\'t an item in the "Agent Tools" vault. '
        "Specify the item with its UUID, name, or domain.",
        '[ERROR] 2026/10/19 03:00:01 "Agent Tools" isn\'t a vault in this account.',
    ],
)
@pytest.mark.parametrize("name, runner", WRAPPERS)
def test_missing_item_keeps_reauth_advice(name, runner, op_output, monkeypatch):
    mod = _load(name)
    monkeypatch.setattr(mod, runner, _raise(OpCommandError(op_output, 1)))
    with pytest.raises(RuntimeError) as excinfo:
        mod.load_creds()
    assert not isinstance(excinfo.value, OpItemReadError)
    assert REAUTH_ADVICE in str(excinfo.value)


def test_op_permission_text_does_not_hijack_classification():
    exc = OpItemReadError("Item", "Vault", "`op item get` exited with status 1: insufficient permissions")
    assert google_auth_errors.structured_error(str(exc))["error_code"] == "op_read_failed"


# --------------------------------------------------------------------------
# issue #68: maps' OAuth fallback (no Maps API key) gets the same split.
# --------------------------------------------------------------------------


def test_maps_read_failure_is_not_reported_as_missing_credentials(monkeypatch):
    mod = _load("google_maps_wrapper")
    monkeypatch.setattr(mod, "op_run", _raise(OpCommandError("[ERROR] op timed out reaching 1Password", 1)))
    with pytest.raises(OpItemReadError) as excinfo:
        mod.load_creds()
    msg = str(excinfo.value)
    assert "could not be read from 1Password" in msg
    assert "google_reauth" not in msg
    assert "credentials not found" not in msg
    assert google_auth_errors.structured_error(msg)["error_code"] == "op_read_failed"


def test_maps_missing_item_keeps_reauth_advice(monkeypatch):
    mod = _load("google_maps_wrapper")
    missing = '[ERROR] "Google OAuth Credentials" isn\'t an item in the "Agent Tools" vault.'
    monkeypatch.setattr(mod, "op_run", _raise(OpCommandError(missing, 1)))
    with pytest.raises(RuntimeError) as excinfo:
        mod.load_creds()
    assert not isinstance(excinfo.value, OpItemReadError)
    assert REAUTH_ADVICE in str(excinfo.value)
