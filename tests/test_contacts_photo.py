#!/usr/bin/env python3
"""Hermetic tests for contact-photo write + presence read (#41).

No network, no `op`, no real credentials. `people_request` is monkeypatched.
Wrapper module is loaded by file path via importlib, mirroring
tests/test_contacts_update_email.py.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import sys

import pytest

import google_workspace_mcp_kernel

WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))


def _load_wrapper():
    path = os.path.join(WRAPPER_DIR, "google_contacts_wrapper.py")
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location("_gwtest_contacts_photo", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


NO_PHOTO = {
    "resourceName": "people/c1",
    "etag": "ETAG-1",
    "photos": [],
}

DEFAULT_AVATAR_ONLY = {
    "resourceName": "people/c2",
    "etag": "ETAG-2",
    "photos": [
        {
            "url": "https://example.com/default-avatar.png",
            "default": True,
            "metadata": {"primary": True, "source": {"type": "PROFILE"}},
        }
    ],
}

USER_PHOTO = {
    "resourceName": "people/c3",
    "etag": "ETAG-3",
    "photos": [
        {
            "url": "https://example.com/alice.jpg",
            "metadata": {"primary": True, "source": {"type": "CONTACT"}},
        }
    ],
}


class _FakePeople:
    """Dispatches GET / PATCH(:updateContactPhoto) / DELETE(:deleteContactPhoto) and records calls."""

    def __init__(self, get_person):
        self.get_person = get_person
        self.calls = []
        self.photo_payload = None

    def __call__(self, method, url, account="1", params=None, payload=None):
        self.calls.append((method, url, params, payload))
        if method == "GET":
            return dict(self.get_person)
        if method == "PATCH" and url.endswith(":updateContactPhoto"):
            self.photo_payload = payload
            person = dict(self.get_person)
            person["photos"] = [
                {"url": "https://example.com/new.jpg", "metadata": {"primary": True}}
            ]
            return {"person": person}
        if method == "DELETE" and url.endswith(":deleteContactPhoto"):
            person = dict(self.get_person)
            person["photos"] = []
            return {"person": person}
        raise AssertionError(f"unexpected call: {method} {url}")


def _ns(**over):
    base = dict(
        account="1",
        resource_name="people/c1",
        photo_file="",
        replace=False,
    )
    base.update(over)
    return argparse.Namespace(**base)


def _install(monkeypatch, get_person):
    mod = _load_wrapper()
    fake = _FakePeople(get_person)
    monkeypatch.setattr(mod, "people_request", fake)
    return mod, fake


def assert_request(call, *, method, url_suffix, params, payload_subset=None):
    """Pin the FULL 4-tuple `_FakePeople` records (method, url, params,
    payload) rather than a subset of it.

    retro finding F5 (2026-09-01): a test that only asserts part of a
    structured external request can't tell a correct call apart from a
    wrong-verb/wrong-param one -- it only pins the dimension the last bug
    happened to occupy. PR #41's tests checked url + payload but not verb,
    so a POST-for-PATCH bug passed; PR #47's fix-up test then checked verb +
    url but not params, so the next mutation (params) would have passed
    too. Always assert all four fields for a real API call.
    """
    actual_method, actual_url, actual_params, actual_payload = call
    assert actual_method == method
    assert actual_url.endswith(url_suffix)
    assert actual_params == params
    if payload_subset is not None:
        for key, value in payload_subset.items():
            assert actual_payload[key] == value


# ---------------------------------------------------------------------------
# AC: photo set on a contact with none
# ---------------------------------------------------------------------------


def test_set_photo_on_contact_with_none(tmp_path, monkeypatch, capsys):
    mod, fake = _install(monkeypatch, get_person=NO_PHOTO)
    photo_path = tmp_path / "alice.jpg"
    photo_path.write_bytes(b"fake-jpeg-bytes")

    mod.cmd_set_photo(_ns(resource_name="people/c1", photo_file=str(photo_path)))

    assert fake.photo_payload is not None
    assert (
        fake.photo_payload["photoBytes"]
        == base64.b64encode(b"fake-jpeg-bytes").decode()
    )
    out = json.loads(capsys.readouterr().out)
    assert out["hasPhoto"] is True


def test_set_photo_uses_patch_not_post(tmp_path, monkeypatch):
    """Regression test: updateContactPhoto's httpMethod is PATCH per Google's
    People API discovery document, not POST. The fake dispatcher only
    recognizes PATCH for :updateContactPhoto (see _FakePeople.__call__), so a
    wrong verb here raises AssertionError instead of silently succeeding.

    Pins the FULL request tuple (retro finding F5, 2026-09-01), not just the
    verb -- see `assert_request`'s docstring for why a partial assertion
    isn't enough.
    """
    mod, fake = _install(monkeypatch, get_person=NO_PHOTO)
    photo_path = tmp_path / "alice.jpg"
    photo_path.write_bytes(b"bytes")

    mod.cmd_set_photo(_ns(resource_name="people/c1", photo_file=str(photo_path)))

    update_calls = [c for c in fake.calls if c[1].endswith(":updateContactPhoto")]
    assert len(update_calls) == 1
    # params must stay None/absent -- updateContactPhoto has NO personFields
    # query parameter. Verified against the LIVE People API discovery doc
    # (https://people.googleapis.com/$discovery/rest?version=v1):
    # updateContactPhoto is httpMethod PATCH, takes UpdateContactPhotoRequest
    # as a request BODY, and declares no query parameters at all. Sentry
    # posted a HIGH finding on PR #47 claiming personFields belongs in the
    # query string here -- that claim is false; deleteContactPhoto (below)
    # is the one with a personFields query param and no body. If a future
    # agent "fixes" this by moving personFields into params, this assertion
    # must fail.
    assert_request(
        update_calls[0],
        method="PATCH",
        url_suffix=":updateContactPhoto",
        params=None,
        payload_subset={
            "personFields": mod.PERSON_FIELDS,
            "photoBytes": base64.b64encode(b"bytes").decode(),
        },
    )


def test_set_photo_allowed_when_only_default_avatar_present(tmp_path, monkeypatch):
    """A Google default-avatar placeholder does NOT count as 'has a photo',
    so the non-destructive refusal must not trigger."""
    mod, fake = _install(monkeypatch, get_person=DEFAULT_AVATAR_ONLY)
    photo_path = tmp_path / "alice.jpg"
    photo_path.write_bytes(b"bytes")

    mod.cmd_set_photo(_ns(resource_name="people/c2", photo_file=str(photo_path)))

    assert fake.photo_payload is not None, "write must proceed over a default avatar"


# ---------------------------------------------------------------------------
# AC: refusal (and explicit opt-in override) when one exists
# ---------------------------------------------------------------------------


def test_set_photo_refuses_when_photo_present(tmp_path, monkeypatch):
    mod, fake = _install(monkeypatch, get_person=USER_PHOTO)
    photo_path = tmp_path / "alice.jpg"
    photo_path.write_bytes(b"bytes")

    with pytest.raises(RuntimeError, match="already has a photo"):
        mod.cmd_set_photo(_ns(resource_name="people/c3", photo_file=str(photo_path)))

    assert fake.photo_payload is None, "must not write when refusing"


def test_set_photo_replace_flag_overrides_refusal(tmp_path, monkeypatch):
    mod, fake = _install(monkeypatch, get_person=USER_PHOTO)
    photo_path = tmp_path / "alice.jpg"
    photo_path.write_bytes(b"bytes")

    mod.cmd_set_photo(
        _ns(resource_name="people/c3", photo_file=str(photo_path), replace=True)
    )

    assert fake.photo_payload is not None, "--replace must allow the overwrite"
    # --replace must skip the presence-check GET entirely.
    assert not any(call[0] == "GET" for call in fake.calls)


def test_set_photo_reads_local_file_before_the_presence_check_get(
    tmp_path, monkeypatch
):
    """A bad --photo-file path must fail locally, before any API call."""
    mod, fake = _install(monkeypatch, get_person=USER_PHOTO)

    with pytest.raises(OSError):
        mod.cmd_set_photo(
            _ns(resource_name="people/c3", photo_file=str(tmp_path / "missing.jpg"))
        )

    assert fake.calls == [], "must not call the People API on a bad local path"


# ---------------------------------------------------------------------------
# delete-photo
# ---------------------------------------------------------------------------


def test_delete_photo(monkeypatch, capsys):
    mod, fake = _install(monkeypatch, get_person=USER_PHOTO)

    mod.cmd_delete_photo(_ns(resource_name="people/c3"))

    assert_request(
        fake.calls[0],
        method="DELETE",
        url_suffix=":deleteContactPhoto",
        params={"personFields": mod.PERSON_FIELDS},
    )
    out = json.loads(capsys.readouterr().out)
    assert out["hasPhoto"] is False


# ---------------------------------------------------------------------------
# AC: presence check on both states (+ the Google-default-avatar case)
# ---------------------------------------------------------------------------


def test_format_contact_reports_no_photo():
    mod = _load_wrapper()
    formatted = mod._format_contact(NO_PHOTO)
    assert formatted["hasPhoto"] is False
    assert formatted["photoUrl"] == ""


def test_format_contact_reports_photo_present():
    mod = _load_wrapper()
    formatted = mod._format_contact(USER_PHOTO)
    assert formatted["hasPhoto"] is True
    assert formatted["photoUrl"] == "https://example.com/alice.jpg"


def test_format_contact_default_avatar_reads_as_no_photo():
    """The core AC4 case: Google's default placeholder must read as absent."""
    mod = _load_wrapper()
    formatted = mod._format_contact(DEFAULT_AVATAR_ONLY)
    assert formatted["hasPhoto"] is False
    assert formatted["photoUrl"] == ""


# ---------------------------------------------------------------------------
# AC: coverPhotos still does not trip the unmapped-field tap
# ---------------------------------------------------------------------------


def test_cover_photos_does_not_trip_unmapped_tap(tmp_path, monkeypatch):
    mod = _load_wrapper()
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path))

    mod._record_unmapped_fields(
        "get",
        [{"resourceName": "people/c1", "coverPhotos": [{"url": "https://x"}]}],
    )

    log_path = tmp_path / "mcp-unmapped-fields.jsonl"
    assert not log_path.exists(), "coverPhotos must stay in _CONTACTS_IGNORE"


def test_photos_field_itself_does_not_trip_unmapped_tap(tmp_path, monkeypatch):
    """photos is now actively read, so it must be in _CONTACTS_FORMAT_READS,
    not merely absent from _CONTACTS_IGNORE."""
    mod = _load_wrapper()
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path))

    mod._record_unmapped_fields(
        "get",
        [{"resourceName": "people/c1", "photos": [{"url": "https://x"}]}],
    )

    log_path = tmp_path / "mcp-unmapped-fields.jsonl"
    assert not log_path.exists()
