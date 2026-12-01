"""Hermetic tests for the wrapper error contract (issue #67).

Two halves of one contract:

1. Every wrapper's ``main()`` reports any failure as ONE structured JSON
   object (``structured_error``: ``error`` + ``error_code``) on stdout and
   exits non-zero. gmail, contacts and maps used not to.
2. ``mcp_server._run_wrapper`` surfaces that JSON error, not whatever log
   line the wrapper happened to write to stderr first.

No test touches the network or the 1Password CLI: the wrappers' command
handlers are replaced with one that raises, and ``_run_wrapper`` is driven
against tiny stub scripts in ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys

import pytest

# (module, argv after --account, the handler main() dispatches to)
WRAPPERS = [
    ("gmail_wrapper", ["labels"], "cmd_labels"),
    ("google_calendar_wrapper", ["calendars"], "cmd_calendars"),
    ("google_contacts_wrapper", ["list"], "cmd_list"),
    ("google_docs_wrapper", ["list"], "cmd_list"),
    ("google_drive_wrapper", ["list"], "cmd_list"),
    ("google_maps_wrapper", ["token"], "cmd_token"),
    ("google_sheets_wrapper", ["list-sheets", "--spreadsheet-id", "x"], "cmd_list_sheets"),
]


@pytest.mark.parametrize("module_name,argv,handler", WRAPPERS, ids=[w[0] for w in WRAPPERS])
def test_main_reports_any_exception_as_one_structured_json_object(
    module_name, argv, handler, monkeypatch, capsys
):
    mod = importlib.import_module(f"google_workspace_mcp_kernel.{module_name}")

    def boom(_args):
        raise RuntimeError("forced failure inside the command dispatch")

    monkeypatch.setattr(mod, handler, boom)
    monkeypatch.setattr(sys, "argv", [f"{module_name}.py", "--account", "1", *argv])

    try:
        code = mod.main()
    except SystemExit as exc:  # contacts/sheets exit via sys.exit(1)
        code = exc.code

    assert code not in (0, None), f"{module_name} exited zero on a failure"
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)  # raises if stdout is not exactly one JSON doc
    assert isinstance(payload, dict)
    assert payload["error"] == "forced failure inside the command dispatch"
    assert payload["error_code"]


def test_structured_error_always_carries_an_error_code():
    from google_workspace_mcp_kernel.google_auth_errors import structured_error

    assert structured_error("something nobody classified")["error_code"] == "unclassified"
    # A classified pattern keeps its specific code.
    assert structured_error("invalid_grant: bad")["error_code"] == "invalid_grant"


# --------------------------------------------------------------------------
# _run_wrapper: which output wins on a non-zero exit
# --------------------------------------------------------------------------

def _run(script, tmp_path):
    # mcp_server imports the `mcp` extra at load; skip only these tests where
    # it is absent (CI installs `.[dev]`, so they run there).
    pytest.importorskip("mcp")
    from google_workspace_mcp_kernel import mcp_server

    stub = tmp_path / "stub_wrapper.py"
    stub.write_text(script)

    async def go():
        with pytest.raises(RuntimeError) as excinfo:
            await mcp_server._run_wrapper(stub, [])
        return str(excinfo.value)

    return asyncio.run(go())


def test_json_error_on_stdout_beats_a_stderr_log_line(tmp_path):
    message = _run(
        "import json, sys\n"
        "print('[w] Loaded credentials for account 1 from 1Password', file=sys.stderr)\n"
        "print(json.dumps({'error': 'HTTP 403 X', 'error_code': 'permission_denied'}))\n"
        "sys.exit(1)\n",
        tmp_path,
    )
    assert "HTTP 403 X" in message
    assert "permission_denied" in message
    assert "Loaded credentials" not in message


def test_json_error_without_error_code_is_still_preferred(tmp_path):
    message = _run(
        "import json, sys\n"
        "print('log noise', file=sys.stderr)\n"
        "print(json.dumps({'error': 'plain failure'}))\n"
        "sys.exit(1)\n",
        tmp_path,
    )
    assert "plain failure" in message
    assert "log noise" not in message


def test_non_json_stdout_falls_back_to_stderr_traceback(tmp_path):
    message = _run(
        "import sys\n"
        "print('partial human output')\n"
        "print('Traceback (most recent call last):\\nValueError: kaboom', file=sys.stderr)\n"
        "sys.exit(1)\n",
        tmp_path,
    )
    assert "ValueError: kaboom" in message
    assert "partial human output" not in message


def test_json_without_error_key_falls_back_to_stderr(tmp_path):
    message = _run(
        "import json, sys\n"
        "print(json.dumps({'status': 'half done'}))\n"
        "print('real cause', file=sys.stderr)\n"
        "sys.exit(1)\n",
        tmp_path,
    )
    assert "real cause" in message


def test_stdout_used_when_stderr_empty_and_no_output_otherwise(tmp_path):
    assert "only stdout" in _run("import sys\nprint('only stdout')\nsys.exit(1)\n", tmp_path)
    assert "(no output)" in _run("import sys\nsys.exit(1)\n", tmp_path)
