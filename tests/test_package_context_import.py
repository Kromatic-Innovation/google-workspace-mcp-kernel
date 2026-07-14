#!/usr/bin/env python3
"""Pin the package-context (mode-a) relative-import branch of the wrappers (#2).

The four Google Workspace wrappers that surface structured auth errors —
Calendar, Docs, Drive, Sheets — carry a dual-mode import::

    try:
        from .google_auth_errors import structured_error   # package context
    except ImportError:
        from google_auth_errors import structured_error     # standalone script

The existing wrapper tests load each wrapper via importlib with ``WRAPPER_DIR``
forced onto ``sys.path``, which exercises only the bare-fallback ``except``
branch. The package-context path a wheel consumer (e.g. athenaeum-adapters)
actually uses — ``import google_workspace_mcp_kernel.google_calendar_wrapper``,
which resolves the ``from .google_auth_errors import structured_error``
``try`` branch — had no automated assertion.

These tests pin exactly that branch: a real package-qualified import (NOT the
importlib+sys.path harness) must succeed, and the imported module must expose
the ``structured_error`` symbol it pulled in via the relative import. Pure
stdlib — no ``mcp``, no ``op``, no network — so it runs in every environment.
"""

from __future__ import annotations

import importlib

import pytest

# The four wrappers whose module bodies run `from .google_auth_errors import
# structured_error` under package context. `google_calendar_wrapper` is the
# criterion named in #2; the other three share the identical dual-mode import.
PACKAGE_CONTEXT_WRAPPERS = [
    "google_calendar_wrapper",
    "google_docs_wrapper",
    "google_drive_wrapper",
    "google_sheets_wrapper",
]


@pytest.mark.parametrize("wrapper", PACKAGE_CONTEXT_WRAPPERS)
def test_package_context_import_succeeds(wrapper: str) -> None:
    """`import google_workspace_mcp_kernel.<wrapper>` resolves the mode-a branch.

    A package-qualified import forces the `from .google_auth_errors import
    structured_error` (`try`) branch; if that relative import ever regressed,
    the import here would raise ImportError.
    """
    module = importlib.import_module(f"google_workspace_mcp_kernel.{wrapper}")

    # The wrapper pulled `structured_error` into its namespace via the relative
    # import — its presence proves the package-context branch executed.
    assert hasattr(module, "structured_error")
    assert callable(module.structured_error)
