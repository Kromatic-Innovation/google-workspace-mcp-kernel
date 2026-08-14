#!/usr/bin/env python3
"""Hermetic tests for the unmapped-API-field logging tap destination (#38).

The tap used to append to `~/knowledge/raw/daily-activity/` (athenaeum's raw
intake, which no longer reads it). It now writes to the kernel's own cache
location — `GWORKSPACE_LOG_DIR`, defaulting to `~/.cache/gworkspace` — where
its actual audience is a developer deciding which fields to map next.

No network, no `op`, no real credentials. Wrapper modules are loaded by file
path via importlib, mirroring tests/test_token_cache.py.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys

import pytest

import google_workspace_mcp_kernel

WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))

LOG_FILENAME = "mcp-unmapped-fields.jsonl"

# The two wrappers carrying a _record_unmapped_fields() tap. The calendar
# helper takes an allowlist argument; the contacts helper does not — so each
# case carries the call shape alongside the module and its expected `wrapper`
# field.
TAP_CASES = [
    ("google_calendar_wrapper.py", "calendar"),
    ("google_contacts_wrapper.py", "contacts"),
]


def _load_module(filename: str):
    """Load a wrapper module fresh from its file path."""
    path = os.path.join(WRAPPER_DIR, filename)
    mod_name = f"_gwtaptest_{filename[:-3]}"
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _record(mod, wrapper_name: str, category: str, raw_items: list[dict]) -> None:
    """Call the wrapper's tap, absorbing the calendar/contacts signature split."""
    if wrapper_name == "calendar":
        # An empty allowlist means every non-ignored top-level key is unmapped.
        mod._record_unmapped_fields(category, raw_items, ())
    else:
        mod._record_unmapped_fields(category, raw_items)


@pytest.fixture(params=TAP_CASES, ids=[name for _, name in TAP_CASES])
def tap(request):
    """A freshly loaded wrapper module plus its expected `wrapper` field value."""
    filename, wrapper_name = request.param
    return _load_module(filename), wrapper_name


# ---------------------------------------------------------------------------
# Positive: the tap honors GWORKSPACE_LOG_DIR
# ---------------------------------------------------------------------------


def test_writes_to_gworkspace_log_dir(tap, tmp_path, monkeypatch):
    mod, wrapper_name = tap
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path))

    _record(mod, wrapper_name, "list", [{"brandNewUpstreamField": "v"}])

    log_path = tmp_path / LOG_FILENAME
    assert log_path.exists(), f"{wrapper_name} tap did not write to GWORKSPACE_LOG_DIR"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["wrapper"] == wrapper_name
    assert record["category"] == "list"
    assert record["unmapped_fields"] == ["brandNewUpstreamField"]
    assert record["item_count"] == 1


def test_creates_missing_log_dir(tap, tmp_path, monkeypatch):
    """The dir is created on demand — the tap is no longer implicitly disabled
    on a machine that has never authenticated (#38 decision 3)."""
    mod, wrapper_name = tap
    log_dir = tmp_path / "does" / "not" / "exist" / "yet"
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(log_dir))

    _record(mod, wrapper_name, "search", [{"brandNewUpstreamField": "v"}])

    assert (log_dir / LOG_FILENAME).exists()


def test_no_write_when_nothing_unmapped(tap, tmp_path, monkeypatch):
    mod, wrapper_name = tap
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path))

    _record(mod, wrapper_name, "list", [{"etag": "x"}])  # ignored field only

    assert not (tmp_path / LOG_FILENAME).exists()


# ---------------------------------------------------------------------------
# Negative: nothing lands under the legacy knowledge tree
# ---------------------------------------------------------------------------


def test_does_not_write_under_knowledge_tree(tap, tmp_path, monkeypatch):
    """With HOME faked and the legacy dir PRE-CREATED, the tap must still write
    nothing there.

    The pre-creation is load-bearing: the pre-fix code guarded its write with
    `if not os.path.isdir(log_dir): return`, so against a bare fake HOME the
    old code also wrote nothing and this assertion would pass vacuously.
    Creating the directory first makes the old guard fall through, so this
    fails on pre-fix code and passes on post-fix code.
    """
    mod, wrapper_name = tap
    fake_home = tmp_path / "home"
    legacy_dir = fake_home / "knowledge" / "raw" / "daily-activity"
    legacy_dir.mkdir(parents=True)

    monkeypatch.delenv("KNOWLEDGE_RAW_PATH", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))  # expanduser on Windows
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path / "logs"))

    _record(mod, wrapper_name, "list", [{"brandNewUpstreamField": "v"}])

    assert list(legacy_dir.iterdir()) == [], "tap wrote into the legacy knowledge tree"
    assert not (fake_home / "knowledge" / "raw" / "daily-activity" / LOG_FILENAME).exists()
    # And it did land in the configured location instead.
    assert (tmp_path / "logs" / LOG_FILENAME).exists()


def test_ignores_knowledge_raw_path(tap, tmp_path, monkeypatch):
    """`KNOWLEDGE_RAW_PATH` is no longer read by this repo (it stays in use
    elsewhere — this only stops *this* repo honoring it)."""
    mod, wrapper_name = tap
    knowledge_root = tmp_path / "knowledge-raw"
    (knowledge_root / "daily-activity").mkdir(parents=True)
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(knowledge_root))
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(tmp_path / "logs"))

    _record(mod, wrapper_name, "get", [{"brandNewUpstreamField": "v"}])

    assert not (knowledge_root / "daily-activity" / LOG_FILENAME).exists()
    assert (tmp_path / "logs" / LOG_FILENAME).exists()


# ---------------------------------------------------------------------------
# Default location when GWORKSPACE_LOG_DIR is unset
# ---------------------------------------------------------------------------


def test_defaults_to_gworkspace_cache_dir(tap, tmp_path, monkeypatch):
    mod, wrapper_name = tap
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.delenv("GWORKSPACE_LOG_DIR", raising=False)
    monkeypatch.delenv("KNOWLEDGE_RAW_PATH", raising=False)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    _record(mod, wrapper_name, "list", [{"brandNewUpstreamField": "v"}])

    assert (fake_home / ".cache" / "gworkspace" / LOG_FILENAME).exists()


# ---------------------------------------------------------------------------
# Best-effort: an unwritable destination must not raise
# ---------------------------------------------------------------------------


def test_write_failure_is_swallowed(tap, tmp_path, monkeypatch):
    """A creation/write failure is caught by the same `except OSError` as every
    other IO error in the tap — bookkeeping never blocks a request."""
    mod, wrapper_name = tap
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    # Nesting a dir under a regular file makes makedirs raise OSError.
    monkeypatch.setenv("GWORKSPACE_LOG_DIR", str(blocker / "logs"))

    _record(mod, wrapper_name, "list", [{"brandNewUpstreamField": "v"}])  # must not raise
