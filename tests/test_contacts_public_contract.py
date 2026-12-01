"""Import contract for the contacts wrapper's downstream public surface.

`contact-athenaeum-sync` (and other consumers) import exactly these names from
`google_contacts_wrapper`. The OAuth/token-cache logic now lives in the private
`_google_oauth` module (issue #71); these names must stay importable from the
wrapper with unchanged signatures.
"""

from __future__ import annotations

import inspect

from google_workspace_mcp_kernel import google_contacts_wrapper as gc
from google_workspace_mcp_kernel.google_contacts_wrapper import (
    PEOPLE_API,
    PERSON_FIELDS,
    get_access_token,
    people_request,
)


def test_public_names_are_importable_and_defined():
    assert callable(get_access_token)
    assert callable(people_request)
    assert isinstance(PEOPLE_API, str) and PEOPLE_API.startswith("https://")
    assert isinstance(PERSON_FIELDS, str) and PERSON_FIELDS
    assert gc.get_access_token is get_access_token
    assert gc.people_request is people_request


def test_public_signatures_unchanged():
    gat = inspect.signature(get_access_token)
    assert list(gat.parameters) == ["account"]
    assert gat.parameters["account"].default is None
    assert list(inspect.signature(people_request).parameters) == [
        "method",
        "url",
        "account",
        "params",
        "payload",
    ]
