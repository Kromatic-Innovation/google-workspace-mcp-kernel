#!/usr/bin/env python3
"""Hermetic tests for the contacts `update` address-level email mutation (#22).

No network, no `op`, no real credentials. `people_request` is monkeypatched so
we assert the exact PATCH payload AND the `updatePersonFields` field-mask — the
field mask is the thing the original bug got wrong (it sent a single-element
list under the emailAddresses mask, which the People API treats as a
replace-all deletion of every other address), so the assertions target it
directly rather than only checking the CLI wiring.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import sys

import pytest

import google_workspace_mcp_kernel

WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))


def _load_wrapper():
    path = os.path.join(WRAPPER_DIR, "google_contacts_wrapper.py")
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location("_gwtest_contacts_update_email", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# A contact carrying three addresses, each with a label + output-only fields
# (metadata, formattedType) that a read-modify-write must NOT echo back.
THREE_EMAILS = {
    "resourceName": "people/c1",
    "etag": "FRESH-ETAG",
    "emailAddresses": [
        {"value": "work@example.com", "type": "work", "formattedType": "Work",
         "metadata": {"primary": True, "source": {"type": "CONTACT"}}},
        {"value": "personal@example.com", "type": "home", "formattedType": "Home",
         "metadata": {"source": {"type": "CONTACT"}}},
        {"value": "old@example.com", "metadata": {"source": {"type": "CONTACT"}}},
    ],
}


class _FakePeople:
    """Dispatches GET (returns a canned person) / PATCH (records + echoes)."""

    def __init__(self, get_person):
        self.get_person = get_person
        self.calls = []  # (method, url, params, payload)
        self.patch_payload = None
        self.patch_params = None

    def __call__(self, method, url, account="1", params=None, payload=None):
        self.calls.append((method, url, params, payload))
        if method == "GET":
            return dict(self.get_person)
        if method == "PATCH":
            self.patch_payload = payload
            self.patch_params = params
            # Echo the written person back (People API returns the updated resource).
            return {"resourceName": "people/c1", "etag": "NEW", **(payload or {})}
        if method == "DELETE":
            return {}
        raise AssertionError(f"unexpected method {method}")


def _ns(**over):
    base = dict(
        account="1", resource_name="people/c1", etag=None,
        given_name=None, family_name=None, email=None, add_email=None,
        remove_email=None, phone=None, organization=None, title=None, notes=None,
    )
    base.update(over)
    return argparse.Namespace(**base)


def _install(monkeypatch, get_person=THREE_EMAILS):
    mod = _load_wrapper()
    fake = _FakePeople(get_person)
    monkeypatch.setattr(mod, "people_request", fake)
    return mod, fake


# --- AC: --remove-email drops one, preserves the rest (3+ address contact) ---

def test_remove_email_preserves_others(monkeypatch, capsys):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["old@example.com"]))

    assert fake.patch_payload is not None, "a PATCH must be issued"
    values = [e["value"] for e in fake.patch_payload["emailAddresses"]]
    assert values == ["work@example.com", "personal@example.com"]
    # The whole surviving list is sent under the emailAddresses mask (this is the
    # field-mask semantics the original bug got wrong).
    assert "emailAddresses" in fake.patch_params["updatePersonFields"].split(",")


def test_remove_email_refreshes_etag_from_read(monkeypatch):
    """Read-modify-write carries the FRESH etag from the GET, not the stale one."""
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["old@example.com"], etag="STALE"))
    assert fake.patch_payload["etag"] == "FRESH-ETAG"


def test_remove_email_preserves_labels_strips_output_only(monkeypatch):
    """Survivors keep their type/displayName but shed metadata/formattedType."""
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["old@example.com"]))
    work = fake.patch_payload["emailAddresses"][0]
    assert work == {"value": "work@example.com", "type": "work"}
    assert "metadata" not in work and "formattedType" not in work


# --- AC: removing the last address yields [] (never a blank-valued entry) -----

def test_remove_last_email_yields_empty_list(monkeypatch):
    single = {"resourceName": "people/c1", "etag": "E",
              "emailAddresses": [{"value": "only@example.com"}]}
    mod, fake = _install(monkeypatch, get_person=single)
    mod.cmd_update(_ns(remove_email=["only@example.com"]))
    assert fake.patch_payload["emailAddresses"] == []
    assert "emailAddresses" in fake.patch_params["updatePersonFields"].split(",")


# --- AC: removing an absent address is a no-op, not an error ------------------

def test_remove_absent_email_is_noop(monkeypatch, capsys):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["nobody@example.com"]))
    # No PATCH; the only writes-side call is the GET(s).
    assert all(c[0] == "GET" for c in fake.calls)
    assert fake.patch_payload is None
    # It still succeeds and prints the current contact.
    out = capsys.readouterr().out
    assert '"resourceName": "people/c1"' in out


def test_remove_absent_email_case_insensitive_match(monkeypatch):
    """Matching is case-insensitive: OLD@ removes old@."""
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["OLD@EXAMPLE.COM"]))
    values = [e["value"] for e in fake.patch_payload["emailAddresses"]]
    assert "old@example.com" not in values
    assert len(values) == 2


# --- --add-email preserves existing, skips duplicates ------------------------

def test_add_email_appends_preserving_existing(monkeypatch):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(add_email=["extra@example.com"]))
    values = [e["value"] for e in fake.patch_payload["emailAddresses"]]
    assert values == ["work@example.com", "personal@example.com",
                      "old@example.com", "extra@example.com"]


def test_add_existing_email_is_noop(monkeypatch):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(add_email=["WORK@example.com"]))  # already present (CI)
    assert fake.patch_payload is None
    assert all(c[0] == "GET" for c in fake.calls)


def test_add_and_remove_combined(monkeypatch):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(remove_email=["old@example.com"], add_email=["new@example.com"]))
    values = [e["value"] for e in fake.patch_payload["emailAddresses"]]
    assert values == ["work@example.com", "personal@example.com", "new@example.com"]


# --- existing --email replace-all callers unaffected -------------------------

def test_email_replace_all_still_replaces(monkeypatch):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(email="solo@example.com", etag="E"))
    assert fake.patch_payload["emailAddresses"] == [{"value": "solo@example.com"}]
    # Replace-all does NOT read first — no GET.
    assert [c[0] for c in fake.calls] == ["PATCH"]
    assert fake.patch_payload["etag"] == "E"


def test_email_empty_clears_list(monkeypatch):
    """--email "" clears to [] instead of writing [{"value": ""}] (defect 2)."""
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(email="", etag="E"))
    assert fake.patch_payload["emailAddresses"] == []
    assert "emailAddresses" in fake.patch_params["updatePersonFields"].split(",")


def test_email_and_add_email_are_mutually_exclusive(monkeypatch):
    mod, fake = _install(monkeypatch)
    with pytest.raises(RuntimeError, match="cannot be combined"):
        mod.cmd_update(_ns(email="x@example.com", add_email=["y@example.com"]))


# --- combined field + address-level: only changed fields hit the mask --------

def test_name_update_with_absent_remove_updates_only_name(monkeypatch):
    mod, fake = _install(monkeypatch)
    mod.cmd_update(_ns(given_name="Alice", remove_email=["nobody@example.com"]))
    mask = fake.patch_params["updatePersonFields"].split(",")
    assert "names" in mask
    assert "emailAddresses" not in mask
    # Fresh etag from the RMW read is used for the name write.
    assert fake.patch_payload["etag"] == "FRESH-ETAG"


# --- plain field update still requires an etag -------------------------------

def test_plain_update_without_etag_errors(monkeypatch):
    mod, fake = _install(monkeypatch)
    with pytest.raises(RuntimeError, match="requires --etag"):
        mod.cmd_update(_ns(given_name="Bob"))


# --- CLI wiring: new flags parse (repeatable) --------------------------------

def test_subparser_registers_email_mutation_flags():
    mod = _load_wrapper()
    args = mod.build_parser().parse_args([
        "update", "--resource-name", "people/c1",
        "--remove-email", "a@x.com", "--remove-email", "b@x.com",
        "--add-email", "c@x.com",
    ])
    assert args.remove_email == ["a@x.com", "b@x.com"]
    assert args.add_email == ["c@x.com"]
    assert args.etag is None  # no longer required at the argparse layer
