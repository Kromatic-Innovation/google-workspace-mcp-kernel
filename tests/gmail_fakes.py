"""Shared hermetic helpers for the gmail_wrapper tests.

No network, no `op`: tests load the wrapper module from the package dir and
replace its `api_request` with a recorder that serves canned responses.
"""

from __future__ import annotations

import base64
import email
import email.policy
import importlib.util
import os
import sys

import google_workspace_mcp_kernel

WRAPPER_DIR = os.path.dirname(os.path.abspath(google_workspace_mcp_kernel.__file__))


def load_wrapper(name: str = "_gwtest_gmail"):
    path = os.path.join(WRAPPER_DIR, "gmail_wrapper.py")
    if WRAPPER_DIR not in sys.path:
        sys.path.insert(0, WRAPPER_DIR)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_server(name: str = "_gwtest_mcp_server"):
    path = os.path.join(WRAPPER_DIR, "mcp_server.py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeApi:
    """Records every api_request call and answers from a route table.

    `routes` maps (METHOD, path) to a response dict, or to a callable taking
    (params, payload) and returning one. An unrouted call fails the test.
    """

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[dict] = []

    def __call__(self, method, path, params=None, payload=None):
        self.calls.append({"method": method, "path": path, "params": params, "payload": payload})
        key = (method, path)
        if key not in self.routes:
            raise AssertionError(f"unexpected api_request {method} {path}")
        resp = self.routes[key]
        return resp(params, payload) if callable(resp) else resp

    def calls_to(self, method, path):
        return [c for c in self.calls if c["method"] == method and c["path"] == path]


def parse_raw(raw: str) -> email.message.EmailMessage:
    """Decode a Gmail base64url `raw` field back into an EmailMessage."""
    padded = raw + "=" * (-len(raw) % 4)
    return email.message_from_bytes(base64.urlsafe_b64decode(padded), policy=email.policy.default)


def gmail_message(msg_id: str, thread_id: str, headers: dict[str, str], **extra) -> dict:
    """A Gmail API message resource with the given headers (format=full shape)."""
    payload = {"headers": [{"name": k, "value": v} for k, v in headers.items()]}
    payload.update(extra.pop("payload", {}))
    return {"id": msg_id, "threadId": thread_id, "payload": payload, **extra}


def load_server_with_disabled(tmp_dir, disabled: list[str], name: str):
    """Load a copy of mcp_server.py whose sibling config.json disables `disabled`.

    CONFIG_PATH is resolved next to the module file, so a copy in `tmp_dir`
    reads the temp config. Proves a tool's registration really sits behind
    `_tool_enabled(...)` rather than only checking the helper.
    """
    import json
    import shutil

    shutil.copy(os.path.join(WRAPPER_DIR, "mcp_server.py"), os.path.join(tmp_dir, "mcp_server.py"))
    with open(os.path.join(tmp_dir, "config.json"), "w") as f:
        json.dump({"disabled_tools": disabled}, f)
    spec = importlib.util.spec_from_file_location(name, os.path.join(tmp_dir, "mcp_server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
