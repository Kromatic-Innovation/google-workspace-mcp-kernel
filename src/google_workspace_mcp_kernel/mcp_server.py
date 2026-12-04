"""
Google Workspace MCP server for Claude Code and box-claude.

Exposes Google Drive, Gmail, Docs, Sheets, Calendar, Contacts, and Maps tools
via HTTP MCP on port 9848. Each tool shells out to the matching wrapper module
in this package (`python3 <wrapper>.py ...`, see `_run_wrapper`).

Credentials are resolved by the wrappers from 1Password via the `op` CLI
(non-interactively via OP_SERVICE_ACCOUNT_TOKEN); there is no local-file
credential path.

Tool availability is controlled by config.json: every tool is registered,
including write tools (e.g. gmail_create_draft, calendar_create_event,
drive_upload_file, sheets_write), except those listed in `disabled_tools`.
"""

import asyncio
import json
import math
import os
import sys
from pathlib import Path

from mcp.server import MCPServer

# Absolute (not `.op_subprocess`) because some tests load this module by file
# path via importlib.util.spec_from_file_location, which gives the loaded
# module no parent package — a relative import raises "attempted relative
# import with no known parent package" in that mode (see
# tests/test_calendar_list_events_calendarid.py, tests/test_drive_corpora_
# alldrives.py). The absolute form only needs `google_workspace_mcp_kernel`
# importable on sys.path, which it always is wherever this module runs.
from google_workspace_mcp_kernel.op_subprocess import op_timeout_seconds

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# The wrapper modules live alongside this server module inside the
# `google_workspace_mcp_kernel` package. The server shells out to each wrapper
# as a standalone script (`sys.executable <wrapper>.py ...`); the wrappers'
# dual-mode imports resolve their intra-kernel `google_auth_errors` sibling via
# sys.path[0].
KERNEL_DIR = Path(__file__).resolve().parent

DRIVE_WRAPPER = KERNEL_DIR / "google_drive_wrapper.py"
GMAIL_WRAPPER = KERNEL_DIR / "gmail_wrapper.py"
DOCS_WRAPPER = KERNEL_DIR / "google_docs_wrapper.py"
SHEETS_WRAPPER = KERNEL_DIR / "google_sheets_wrapper.py"
CALENDAR_WRAPPER = KERNEL_DIR / "google_calendar_wrapper.py"
CONTACTS_WRAPPER = KERNEL_DIR / "google_contacts_wrapper.py"
MAPS_WRAPPER = KERNEL_DIR / "google_maps_wrapper.py"

# Every wrapper this server shells out to. Used by the startup health assertion
# (#18): a live daemon whose installed package dir was deleted out from under it
# (e.g. by a stray editable `pip install -e .` that removed
# site-packages/google_workspace_mcp_kernel/) keeps its port bound and reports
# healthy to launchctl while EVERY tool call ENOENTs on the vanished wrapper.
_ALL_WRAPPERS = (
    DRIVE_WRAPPER,
    GMAIL_WRAPPER,
    DOCS_WRAPPER,
    SHEETS_WRAPPER,
    CALENDAR_WRAPPER,
    CONTACTS_WRAPPER,
    MAPS_WRAPPER,
)

# The outer bound _run_wrapper enforces on a whole wrapper subprocess (which
# itself calls `op` and Google APIs inside). This USED to be a bare constant
# equal to op_subprocess's own 30s default, which meant the outer wait_for and
# the inner `op` timeout raced on the same clock and the outer one always won
# ties — so op_subprocess.timeout_message()'s cause-naming diagnostic (missing
# OP_SERVICE_ACCOUNT_TOKEN, the #1 non-interactive-caller failure) never
# reached an MCP caller; it was silently replaced by a generic timeout
# (google-workspace-mcp-kernel#49). WRAPPER_TIMEOUT_SLACK_SECONDS exists so the
# inner bound always expires first and its diagnostic gets the chance to
# propagate up through the wrapper's own RuntimeError before we time out.
WRAPPER_TIMEOUT_SLACK_SECONDS = 15.0

WRAPPER_TIMEOUT_ENV_VAR = "GWMK_MCP_WRAPPER_TIMEOUT_SECONDS"


def wrapper_timeout_seconds() -> float:
    """Return the outer per-wrapper timeout, guaranteed to be STRICTLY GREATER
    than the inner `op` bound.

    That strict inequality — not any particular margin — is the invariant #49
    is about: as long as the inner bound expires first, `op`'s cause-naming
    diagnostic gets to propagate instead of being replaced by a generic outer
    timeout. WRAPPER_TIMEOUT_SLACK_SECONDS is the DEFAULT margin, not a floor
    imposed on an operator who names a value: an explicit
    GWMK_MCP_WRAPPER_TIMEOUT_SECONDS anywhere above the op bound is honoured
    unchanged, even if it leaves less than the default slack. Deliberately
    asking for a tighter margin is a legitimate call and costs nothing here —
    the inner exception only has to propagate up one process boundary.

    Falls back to `op_timeout_seconds() + WRAPPER_TIMEOUT_SLACK_SECONDS` when
    the env var is unset, empty, unparseable, or non-finite/non-positive —
    mirroring op_subprocess.op_timeout_seconds()'s tolerant parsing exactly.
    This sits on the serving path, so a bad tunable must not take the daemon
    offline.

    An override at or below the op bound is the one case that IS refused: it
    recreates the exact race this function exists to prevent, so it is clamped
    up to the default floor with a stderr warning rather than honoured.
    """
    floor = op_timeout_seconds() + WRAPPER_TIMEOUT_SLACK_SECONDS
    raw = os.environ.get(WRAPPER_TIMEOUT_ENV_VAR)
    if raw is None or not raw.strip():
        return floor
    try:
        value = float(raw)
    except ValueError:
        return floor
    if not math.isfinite(value) or value <= 0:
        return floor
    if value <= op_timeout_seconds():
        print(
            f"{WRAPPER_TIMEOUT_ENV_VAR}={value:g}s is at or below the current "
            f"`op` timeout ({op_timeout_seconds():g}s), so the outer bound would "
            "preempt `op`'s own diagnostic — the race this bound exists to "
            f"prevent. Clamping to {floor:g}s. A value anywhere ABOVE the `op` "
            "timeout is honoured as given.",
            file=sys.stderr,
        )
        return floor
    return value


def _assert_wrappers_resolvable() -> None:
    """Refuse to serve if the wrapper modules can't be resolved on disk.

    Raises RuntimeError naming the missing files. Called before mcp.run() so a
    broken/editable install fails fast at boot — turning "daemon up but every
    tool call ENOENTs" (which the bound-port/launchctl-loaded check reports as
    healthy) into a loud refuse-to-start that launchctl KeepAlive and the deploy
    guard surface and repair (google-workspace-mcp-kernel#18).
    """
    missing = [str(w) for w in _ALL_WRAPPERS if not w.is_file()]
    if missing:
        raise RuntimeError(
            "google-workspace MCP refusing to start: wrapper modules unresolvable "
            "(broken or editable install — see deploy-guard.sh / #18): "
            + ", ".join(missing)
        )

# ---------------------------------------------------------------------------
# Tool config — load disabled tools from config.json
# ---------------------------------------------------------------------------

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def _load_disabled_tools() -> set[str]:
    """Load the set of disabled tool names from config.json."""
    if not CONFIG_PATH.exists():
        return set()
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
        return set(cfg.get("disabled_tools", []))
    except (json.JSONDecodeError, OSError):
        return set()


DISABLED_TOOLS = _load_disabled_tools()


def _tool_enabled(name: str) -> bool:
    return name not in DISABLED_TOOLS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _run_wrapper(wrapper: Path, args: list[str], account: str = "1") -> str:
    """Run a Python wrapper script and return its stdout."""
    # Use the interpreter running this server (sys.executable) rather than a
    # bare "python3" from PATH: in a pip-installed package the install venv and
    # PATH's python3 can diverge, and the wrappers must run under the same
    # interpreter that resolves the kernel package (#2).
    cmd = [sys.executable, str(wrapper), "--account", account] + args
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    limit = wrapper_timeout_seconds()
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=limit)
    except TimeoutError:
        # asyncio.wait_for cancels the *awaiting task*, not the child process —
        # left alone, proc keeps running after we've given up on it. Same
        # orphan-leak shape issue #43 fixed for `op` itself. Kill and reap with
        # its own bounded wait so an ignored kill(2) can't hang the server.
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except TimeoutError:  # pragma: no cover - kill(2) ignored
            pass
        raise RuntimeError(
            f"Wrapper {wrapper.name} did not respond within {limit:g}s and was "
            "terminated. This bound is deliberately LONGER than the inner `op` "
            f"timeout ({op_timeout_seconds():g}s, GWMK_OP_TIMEOUT_SECONDS) so that "
            "`op`'s own cause-naming diagnostic fires first — so seeing THIS "
            "message instead means the wrapper is blocked somewhere other than "
            f"the credential lookup. Raise {WRAPPER_TIMEOUT_ENV_VAR} only once "
            "you know what the wrapper is actually waiting on."
        )
    if proc.returncode != 0:
        err = stderr.decode(errors="replace").strip()
        out = stdout.decode(errors="replace").strip()
        raise RuntimeError(f"Wrapper error: {_wrapper_error_detail(out, err)}")
    return stdout.decode(errors="replace").strip()


def _wrapper_error_detail(out: str, err: str) -> str:
    """Pick the message to surface for a failed wrapper (issue #67).

    Wrappers write their structured JSON error (``structured_error``) to
    stdout and their ``log()`` lines to stderr, so a JSON object on stdout
    with an ``error`` key is the real error and wins over any stderr noise.
    Otherwise (a crash before the wrapper could print JSON) fall back to
    stderr — usually a traceback — then raw stdout.
    """
    try:
        parsed = json.loads(out) if out else None
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and "error" in parsed:
        detail = str(parsed["error"])
        if parsed.get("error_code"):
            detail = f"{detail} (error_code: {parsed['error_code']})"
        return detail
    return err or out or "(no output)"


async def _run_json(wrapper: Path, args: list[str], account: str = "1") -> dict | list | str:
    """Run a wrapper and parse JSON output."""
    raw = await _run_wrapper(wrapper, args, account)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

# mcp 2.x: host/port are no longer constructor args on MCPServer — they are
# passed to mcp.run(transport="streamable-http", host=..., port=...) in main().
mcp = MCPServer(
    "google-workspace",
    instructions=(
        "Google Workspace tools for Drive, Gmail, Docs, Sheets, Calendar, Contacts, and Maps. "
        "All tools support an optional 'account' parameter: '1' (default/primary) "
        "or '2' (secondary Google account)."
    ),
)

# ---------------------------------------------------------------------------
# Drive tools
# ---------------------------------------------------------------------------

if _tool_enabled("drive_list_files"):
    @mcp.tool()
    async def drive_list_files(
        query: str = "",
        folder_id: str = "",
        drive_id: str = "",
        max_results: int = 20,
        account: str = "1",
    ) -> dict | list | str:
        """List files in Google Drive with optional query filter and folder scope. Supports shared drives.

        Args:
            query: Drive query filter (e.g. "mimeType='application/pdf'")
            folder_id: Parent folder ID to list files from
            drive_id: Shared drive ID to scope listing to a specific shared drive
            max_results: Maximum number of files to return (default: 20)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["list", "--max-results", str(max_results)]
        if query:
            args.extend(["--query", query])
        if folder_id:
            args.extend(["--folder-id", folder_id])
        if drive_id:
            args.extend(["--drive-id", drive_id])
        result = await _run_json(DRIVE_WRAPPER, args, account)
        # Enrich empty responses with query context so consumers can
        # distinguish "nothing found" from "misconfigured query"
        if isinstance(result, dict) and not result.get("files"):
            result["query_info"] = {
                "corpora": "drive" if drive_id else "allDrives",
                "drive_id": drive_id or None,
                "folder_id": folder_id or None,
                "query": query or None,
                "note": "Zero results. If searching a shared drive, verify drive_id is correct.",
            }
        return result

if _tool_enabled("drive_get_file"):
    @mcp.tool()
    async def drive_get_file(file_id: str, account: str = "1") -> dict | list | str:
        """Get file metadata by ID (name, type, size, modified time, etc.).

        Args:
            file_id: Google Drive file ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DRIVE_WRAPPER, ["get", "--id", file_id], account)

if _tool_enabled("drive_read_file"):
    @mcp.tool()
    async def drive_read_file(file_id: str, account: str = "1") -> dict | list | str:
        """Download and read file content by ID. Google Workspace files are auto-exported.

        Args:
            file_id: Google Drive file ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DRIVE_WRAPPER, ["read", "--id", file_id], account)

if _tool_enabled("drive_search_files"):
    @mcp.tool()
    async def drive_search_files(
        query: str, drive_id: str = "", max_results: int = 20, account: str = "1"
    ) -> dict | list | str:
        """Search files in Google Drive by name or content. Supports shared drives.

        Args:
            query: Search query (searches file names and content)
            drive_id: Shared drive ID to scope search to a specific shared drive
            max_results: Maximum number of results (default: 20)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["search", "--query", query, "--max-results", str(max_results)]
        if drive_id:
            args.extend(["--drive-id", drive_id])
        result = await _run_json(DRIVE_WRAPPER, args, account)
        if isinstance(result, dict) and not result.get("files"):
            result["query_info"] = {
                "corpora": "drive" if drive_id else "allDrives",
                "drive_id": drive_id or None,
                "search_query": query,
                "note": "Zero results. If searching a shared drive, verify drive_id is correct.",
            }
        return result

if _tool_enabled("drive_upload_file"):
    @mcp.tool()
    async def drive_upload_file(
        file_path: str, folder_id: str = "", convert: bool = False, account: str = "1"
    ) -> dict | list | str:
        """Upload a file to Google Drive.

        Args:
            file_path: Local file path to upload
            folder_id: Target folder ID (uploads to root if not specified)
            convert: Convert to a native Google format on upload: .xlsx/.xls/.csv/.ods become
                Google Sheets, .docx/.doc/.odt/.txt/.md become Google Docs, .pptx/.ppt/.odp
                become Google Slides. The file name drops the source extension. Any other
                extension is an error and nothing is uploaded.
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["upload", "--file", file_path]
        if folder_id:
            args.extend(["--folder-id", folder_id])
        if convert:
            args.append("--convert")
        return await _run_json(DRIVE_WRAPPER, args, account)

if _tool_enabled("drive_move_file"):
    @mcp.tool()
    async def drive_move_file(
        file_id: str, to_folder_id: str, account: str = "1"
    ) -> dict | list | str:
        """Move a file to a different folder in Google Drive.

        Args:
            file_id: Google Drive file ID to move
            to_folder_id: Destination folder ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            DRIVE_WRAPPER, ["move", "--id", file_id, "--to-folder-id", to_folder_id], account
        )

if _tool_enabled("drive_create_folder"):
    @mcp.tool()
    async def drive_create_folder(
        name: str, parent_id: str = "", account: str = "1"
    ) -> dict | list | str:
        """Create a folder in Google Drive. Returns id, name and webViewLink.

        Args:
            name: Folder name
            parent_id: Parent folder ID (creates in My Drive root if not specified)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["create-folder", f"--name={name}"]
        if parent_id:
            args.append(f"--parent-id={parent_id}")
        return await _run_json(DRIVE_WRAPPER, args, account)

if _tool_enabled("drive_copy_file"):
    @mcp.tool()
    async def drive_copy_file(
        file_id: str, name: str = "", parent_id: str = "", account: str = "1"
    ) -> dict | list | str:
        """Copy a file in Google Drive (e.g. duplicate a template). Returns the
        new file's id, name and webViewLink.

        Args:
            file_id: Google Drive file ID to copy
            name: Name for the copy (Drive names it 'Copy of ...' if not specified)
            parent_id: Folder ID for the copy (same folder as the original if not specified)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["copy", f"--id={file_id}"]
        if name:
            args.append(f"--name={name}")
        if parent_id:
            args.append(f"--parent-id={parent_id}")
        return await _run_json(DRIVE_WRAPPER, args, account)

if _tool_enabled("drive_trash_file"):
    @mcp.tool()
    async def drive_trash_file(file_id: str, account: str = "1") -> dict | list | str:
        """Move a file to the Drive trash (recoverable). There is no permanent
        delete. A file the account cannot edit returns a structured
        permission_denied error.

        Args:
            file_id: Google Drive file ID to trash
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DRIVE_WRAPPER, ["trash", f"--id={file_id}"], account)

if _tool_enabled("drive_list_permissions"):
    @mcp.tool()
    async def drive_list_permissions(file_id: str, account: str = "1") -> dict | list | str:
        """List who a Drive file or folder is shared with. Returns id, type, role,
        emailAddress and domain for each permission.

        Args:
            file_id: Google Drive file ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DRIVE_WRAPPER, ["permissions-list", f"--id={file_id}"], account)

if _tool_enabled("drive_share_file"):
    @mcp.tool()
    async def drive_share_file(
        file_id: str,
        emails: list[str],
        role: str = "reader",
        notify: bool = False,
        message: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """Share a Drive file with specific people by email address.

        Sharing is visible to the recipient and outward-facing: confirm the file,
        the recipients and the role with the user BEFORE calling this.

        Deliberately narrow: one individual-user permission per email. It cannot
        create public / anyone-with-link or domain sharing, cannot grant or
        transfer ownership, and refuses malformed addresses (all before any API
        call; nothing is shared if any entry is refused).

        Args:
            file_id: Google Drive file ID
            emails: Email addresses to share with (individual users only)
            role: 'reader' (default), 'commenter' or 'writer'
            notify: Send Google's notification email to recipients (default False)
            message: Note included in the notification email; only used when notify is True
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["share", f"--id={file_id}", f"--role={role}"]
        for email in emails:
            args.append(f"--email={email}")
        if notify:
            args.append("--notify")
            if message:
                args.append(f"--message={message}")
        return await _run_json(DRIVE_WRAPPER, args, account)


# ---------------------------------------------------------------------------
# Gmail tools (read, drafts and labels — nothing here sends mail)
# ---------------------------------------------------------------------------

if _tool_enabled("gmail_search_messages"):
    @mcp.tool()
    async def gmail_search_messages(
        query: str,
        limit: int = 20,
        account: str = "1",
    ) -> dict | list | str:
        """Search Gmail messages using Gmail search operators.

        Args:
            query: Gmail search query (e.g. 'from:someone@example.com newer_than:7d', 'subject:invoice')
            limit: Maximum number of messages to return (default: 20)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            GMAIL_WRAPPER, ["list", "--query", query, "--limit", str(limit)], account
        )

if _tool_enabled("gmail_get_message"):
    @mcp.tool()
    async def gmail_get_message(
        message_id: str,
        format: str = "full",
        max_body_chars: int = 20000,
        account: str = "1",
    ) -> dict | list | str:
        """Get a single Gmail message by ID with its body decoded.

        With format='full' (the default) returns the summary fields (id,
        threadId, from, to, cc, subject, date, snippet, labelIds) plus
        `body_text` (the text/plain part, or tag-stripped HTML when there is no
        plain part), `truncated`, and `attachments` as
        {filename, mimeType, size, attachmentId}. Any other format returns the
        raw Gmail API payload unchanged.

        Args:
            message_id: Gmail message ID
            format: 'full' (default, decoded), or 'metadata', 'minimal', 'raw' (raw payload)
            max_body_chars: Cap on body_text length; truncated is true when cut (0 = no cap)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            GMAIL_WRAPPER,
            ["get", "--id", message_id, "--format", format, "--max-body-chars", str(max_body_chars)],
            account,
        )

if _tool_enabled("gmail_get_thread"):
    @mcp.tool()
    async def gmail_get_thread(
        message_id: str,
        include_bodies: bool = False,
        max_body_chars: int = 20000,
        account: str = "1",
    ) -> dict | list | str:
        """Get all messages in a Gmail thread by any message ID in the thread.

        Each entry has the summary fields (id, threadId, from, to, cc, subject,
        date, snippet, labelIds). With include_bodies=true each entry also has
        decoded `body_text` and `truncated`.

        Args:
            message_id: Any message ID from the thread
            include_bodies: Add decoded body_text to every message (default: false)
            max_body_chars: Cap on each body_text; truncated is true when cut (0 = no cap)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["thread", "--id", message_id]
        if include_bodies:
            args.extend(["--include-bodies", "--max-body-chars", str(max_body_chars)])
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_list_labels"):
    @mcp.tool()
    async def gmail_list_labels(
        account: str = "1",
    ) -> dict | list | str:
        """List all Gmail labels for the account.

        Args:
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(GMAIL_WRAPPER, ["labels"], account)

if _tool_enabled("gmail_create_draft"):
    @mcp.tool()
    async def gmail_create_draft(
        to: str,
        subject: str,
        body: str,
        body_html: str = "",
        attachments: list[str] | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Create a Gmail draft with a CLEAN body. Uses the Gmail API drafts.create
        endpoint with raw RFC822 MIME, so URLs are stored verbatim and are NOT
        rewritten into google.com/url redirect wrappers (unlike the claude.ai Gmail
        connector's create_draft). Creates a draft only — never sends.

        Args:
            to: Recipient email address(es), comma-separated. Plain addresses only
                (no "Name <addr>" form).
            subject: Subject line.
            body: Plain-text body. URLs are stored exactly as written (clean).
            body_html: Optional HTML alternative part, e.g. with explicit <a href>
                anchors. Stored verbatim — links are not wrapped.
            attachments: Local file paths to attach (content type guessed;
                24 MB total at most). A missing file fails before anything
                is created.
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["draft-new", "--to", to, "--subject", subject, "--body", body]
        if body_html:
            args.extend(["--body-html", body_html])
        args.extend(f"--attachment={path}" for path in attachments or [])
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_draft_reply"):
    @mcp.tool()
    async def gmail_draft_reply(
        message_id: str,
        body: str,
        body_html: str = "",
        attachments: list[str] | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Create a reply draft to one Gmail message, inside that message's thread.
        Creates a draft only — never sends.

        The draft is addressed to the message's Reply-To (or From), gets a "Re:"
        subject, the parent's threadId, In-Reply-To set to the parent's
        Message-ID, and References carrying the parent's whole References chain
        plus its Message-ID, so Gmail and other clients thread it correctly.

        Args:
            message_id: Gmail message ID of the message being replied to.
            body: Plain-text reply body. URLs are stored exactly as written.
            body_html: Optional HTML alternative part. Stored verbatim.
            attachments: Local file paths to attach (24 MB total at most).
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["draft-reply", "--id", message_id, "--body", body]
        if body_html:
            args.extend(["--body-html", body_html])
        args.extend(f"--attachment={path}" for path in attachments or [])
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_draft_reply_all"):
    @mcp.tool()
    async def gmail_draft_reply_all(
        message_id: str,
        body: str,
        cc: str = "",
        bcc: str = "",
        allow_self: bool = False,
        attachments: list[str] | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Create a reply-all draft to one Gmail message, inside that message's
        thread. Creates a draft only — never sends.

        To is the message's Reply-To (or From); Cc is the original To and Cc.
        Your own addresses are dropped unless allow_self is true. Threading
        headers match gmail_draft_reply.

        Args:
            message_id: Gmail message ID of the message being replied to.
            body: Plain-text reply body.
            cc: Extra Cc recipients, comma-separated.
            bcc: Bcc recipients, comma-separated.
            allow_self: Keep your own addresses in To/Cc (default: drop them).
            attachments: Local file paths to attach (24 MB total at most).
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["draft-reply-all", "--id", message_id, "--body", body]
        if cc:
            args.extend(["--cc", cc])
        if bcc:
            args.extend(["--bcc", bcc])
        if allow_self:
            args.append("--allow-self")
        args.extend(f"--attachment={path}" for path in attachments or [])
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_delete_draft"):
    @mcp.tool()
    async def gmail_delete_draft(
        draft_id: str,
        account: str = "1",
    ) -> dict | list | str:
        """Permanently delete one Gmail DRAFT by draft ID.

        Applies to drafts only — it can never delete or trash sent or received
        mail. The draft ID is the `id` returned by the draft tools, not a
        message ID. Returns {id, deleted: true}.

        Args:
            draft_id: Gmail draft ID (e.g. 'r-123...')
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(GMAIL_WRAPPER, ["draft-delete", "--id", draft_id], account)

if _tool_enabled("gmail_create_label"):
    @mcp.tool()
    async def gmail_create_label(
        name: str,
        account: str = "1",
    ) -> dict | list | str:
        """Create a Gmail label. Returns the new label, including its `id`.

        Args:
            name: Label name (use 'Parent/Child' for a nested label)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(GMAIL_WRAPPER, ["label-create", "--name", name], account)

if _tool_enabled("gmail_modify_labels"):
    @mcp.tool()
    async def gmail_modify_labels(
        message_id: str,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Add and remove labels on one Gmail message in a single call.

        Labels are given by name or id, case-insensitively; system labels work
        by name. Archive with remove=["INBOX"]; mark as read with
        remove=["UNREAD"]; star with add=["STARRED"]. An unknown label name is
        an error naming it, and nothing is changed. Returns {id, labelIds}.

        Args:
            message_id: Gmail message ID
            add: Label names or ids to add
            remove: Label names or ids to remove
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["label-modify", "--id", message_id]
        args.extend(f"--add={name}" for name in add or [])
        args.extend(f"--remove={name}" for name in remove or [])
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_list_drafts"):
    @mcp.tool()
    async def gmail_list_drafts(
        query: str = "",
        limit: int = 20,
        account: str = "1",
    ) -> dict | list | str:
        """List Gmail drafts, newest first. Read-only — never sends.

        Returns {draft_id, message_id, threadId, to, subject, snippet} per
        draft. draft_id is what gmail_get_draft, gmail_update_draft and
        gmail_delete_draft take.

        Args:
            query: Gmail search query over drafts (e.g. 'to:alice@example.com')
            limit: Maximum number of drafts (default: 20)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            # --query=... so a query starting with "-" (e.g. "-to:me") is not
            # parsed as a flag.
            GMAIL_WRAPPER, ["draft-list", f"--query={query}", "--limit", str(limit)], account
        )

if _tool_enabled("gmail_get_draft"):
    @mcp.tool()
    async def gmail_get_draft(
        draft_id: str,
        account: str = "1",
    ) -> dict | list | str:
        """Get one Gmail draft with its decoded body. Read-only — never sends.

        Returns draft_id, message_id, threadId, to, cc, bcc, subject, snippet
        and body_text. An unknown draft_id is a not-found error.

        Args:
            draft_id: Gmail draft ID (from gmail_list_drafts)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(GMAIL_WRAPPER, ["draft-get", "--id", draft_id], account)

if _tool_enabled("gmail_update_draft"):
    @mcp.tool()
    async def gmail_update_draft(
        draft_id: str,
        body: str | None = None,
        subject: str | None = None,
        to: str | None = None,
        cc: str | None = None,
        bcc: str | None = None,
        body_html: str | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Replace a Gmail draft's body, subject or recipients in place.
        Updates the draft only — never sends.

        Any field left as None keeps its current value; an empty string clears
        to/cc/bcc/subject. The draft keeps its thread, its reply headers
        (In-Reply-To, References) and its attachments. When you pass body but
        not body_html, an existing HTML part is dropped so Gmail does not keep
        showing the old text; pass body_html to keep one. An unknown draft_id
        is a not-found error.

        Args:
            draft_id: Gmail draft ID (from gmail_list_drafts)
            body: New plain-text body
            subject: New subject
            to: New To recipients, comma-separated
            cc: New Cc recipients, comma-separated
            bcc: New Bcc recipients, comma-separated
            body_html: New HTML alternative part
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["draft-update", "--id", draft_id]
        for flag, value in (
            ("body", body), ("subject", subject), ("to", to),
            ("cc", cc), ("bcc", bcc), ("body-html", body_html),
        ):
            if value is not None:
                args.append(f"--{flag}={value}")
        return await _run_json(GMAIL_WRAPPER, args, account)

if _tool_enabled("gmail_get_attachment"):
    @mcp.tool()
    async def gmail_get_attachment(
        message_id: str,
        attachment_id: str,
        save_dir: str,
        account: str = "1",
    ) -> dict | list | str:
        """Download one Gmail attachment to a local file. Returns {path, size,
        mimeType} — never the raw bytes.

        The file is written into save_dir (created if missing) under its
        original name, with path separators replaced so it cannot land outside
        save_dir. An existing file is never overwritten: a numeric suffix is
        added (report-1.pdf, report-2.pdf, ...). Get attachment_id from
        gmail_get_message's `attachments` list.

        Args:
            message_id: Gmail message ID
            attachment_id: The attachment's attachmentId
            save_dir: Local directory to write the file into
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            GMAIL_WRAPPER,
            ["get-attachment", "--message-id", message_id, "--attachment-id", attachment_id,
             "--save-dir", save_dir],
            account,
        )


# ---------------------------------------------------------------------------
# Docs tools
# ---------------------------------------------------------------------------

if _tool_enabled("docs_get_document"):
    @mcp.tool()
    async def docs_get_document(document_id: str, account: str = "1") -> dict | list | str:
        """Get a Google Doc by ID. Returns title, metadata, and full text content.

        Args:
            document_id: The Google Doc document ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DOCS_WRAPPER, ["get", "--doc-id", document_id], account)

if _tool_enabled("docs_create_document"):
    @mcp.tool()
    async def docs_create_document(
        title: str, body: str = "", account: str = "1"
    ) -> dict | list | str:
        """Create a new Google Doc with a title and optional initial body text.

        Args:
            title: Title for the new document
            body: Initial body text to insert into the document
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["create", "--title", title]
        if body:
            args.extend(["--body", body])
        return await _run_json(DOCS_WRAPPER, args, account)

if _tool_enabled("docs_append_to_document"):
    @mcp.tool()
    async def docs_append_to_document(
        document_id: str, text: str, account: str = "1"
    ) -> dict | list | str:
        """Append text to the end of an existing Google Doc.

        Args:
            document_id: The Google Doc document ID
            text: Text to append to the end of the document
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            DOCS_WRAPPER, ["append", "--doc-id", document_id, "--text", text], account
        )

if _tool_enabled("docs_search_documents"):
    @mcp.tool()
    async def docs_search_documents(
        query: str, limit: int = 10, account: str = "1"
    ) -> dict | list | str:
        """Search for Google Docs by name or content.

        Args:
            query: Search query (matches document name and content)
            limit: Maximum number of results (default: 10)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            DOCS_WRAPPER, ["search", "--query", query, "--limit", str(limit)], account
        )

if _tool_enabled("docs_list_documents"):
    @mcp.tool()
    async def docs_list_documents(limit: int = 10, account: str = "1") -> dict | list | str:
        """List recent Google Docs, ordered by last modified time.

        Args:
            limit: Maximum number of documents to return (default: 10)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(DOCS_WRAPPER, ["list", "--limit", str(limit)], account)

if _tool_enabled("docs_replace_text"):
    @mcp.tool()
    async def docs_replace_text(
        document_id: str,
        find: str,
        replace: str,
        match_case: bool = True,
        account: str = "1",
    ) -> dict | list | str:
        """Replace every match of a string in a Google Doc (one replaceAllText call).

        Returns occurrencesChanged; zero matches is not an error (a warning field is added).

        Args:
            document_id: The Google Doc document ID
            find: Text to find
            replace: Replacement text (may be empty)
            match_case: Case-sensitive match (default: true)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = [
            "replace", f"--doc-id={document_id}", f"--find={find}", f"--replace={replace}",
            "--match-case" if match_case else "--no-match-case",
        ]
        return await _run_json(DOCS_WRAPPER, args, account)

if _tool_enabled("docs_insert_text"):
    @mcp.tool()
    async def docs_insert_text(
        document_id: str,
        text: str,
        index: int | None = None,
        after_heading: str | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Insert text into a Google Doc at a character index or after a heading.

        Exactly one of index or after_heading is required. after_heading adds
        the text as its own NORMAL_TEXT paragraph(s) right after the first
        heading paragraph (HEADING_1..HEADING_6) whose text matches; body
        paragraphs with the same text are ignored. With index, the text is
        inserted exactly as given. An index past
        the document end returns an error naming the end index.

        Args:
            document_id: The Google Doc document ID
            text: Text to insert
            index: Character index to insert at (1 = start of the body)
            after_heading: Heading text to insert after
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["insert", f"--doc-id={document_id}", f"--text={text}"]
        if index is not None:
            args.append(f"--index={index}")
        if after_heading is not None:
            args.append(f"--after-heading={after_heading}")
        return await _run_json(DOCS_WRAPPER, args, account)


# ---------------------------------------------------------------------------
# Sheets tools
# ---------------------------------------------------------------------------

if _tool_enabled("sheets_create"):
    @mcp.tool()
    async def sheets_create(
        title: str, sheets: str = "", account: str = "1"
    ) -> dict | list | str:
        """Create a new Google Sheets spreadsheet.

        Args:
            title: Spreadsheet title
            sheets: Comma-separated sheet tab names (default: Sheet1)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["create", "--title", title]
        if sheets:
            args.extend(["--sheets", sheets])
        return await _run_json(SHEETS_WRAPPER, args, account)

if _tool_enabled("sheets_read"):
    @mcp.tool()
    async def sheets_read(
        spreadsheet_id: str, range: str, account: str = "1"
    ) -> dict | list | str:
        """Read a range of cells from a Google Sheets spreadsheet.

        Args:
            spreadsheet_id: The spreadsheet ID
            range: A1 notation (e.g. "Sheet1!A1:C10")
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER, ["read", "--spreadsheet-id", spreadsheet_id, "--range", range], account
        )

if _tool_enabled("sheets_write"):
    @mcp.tool()
    async def sheets_write(
        spreadsheet_id: str,
        range: str,
        data: str,
        input_option: str = "USER_ENTERED",
        expand_grid: bool = False,
        account: str = "1",
    ) -> dict | list | str:
        """Write data to a range in a Google Sheets spreadsheet.

        Args:
            spreadsheet_id: The spreadsheet ID
            range: A1 notation for top-left cell
            data: JSON array of arrays (e.g. '[["a","b"],[1,2]]')
            input_option: How values are interpreted -- RAW or USER_ENTERED (default)
            expand_grid: If true and the write ends past the grid edge, first append
                exactly the missing rows/columns instead of failing (default false)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = [
            "write",
            "--spreadsheet-id", spreadsheet_id,
            "--range", range,
            "--data", data,
            "--input-option", input_option,
        ]
        if expand_grid:
            args.append("--expand-grid")
        return await _run_json(SHEETS_WRAPPER, args, account)

if _tool_enabled("sheets_append"):
    @mcp.tool()
    async def sheets_append(
        spreadsheet_id: str,
        sheet: str,
        data: str,
        input_option: str = "USER_ENTERED",
        account: str = "1",
    ) -> dict | list | str:
        """Append rows to a sheet tab in a Google Sheets spreadsheet.

        Args:
            spreadsheet_id: The spreadsheet ID
            sheet: Tab name to append to
            data: JSON array of arrays
            input_option: How values are interpreted -- RAW or USER_ENTERED (default)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER,
            [
                "append",
                "--spreadsheet-id", spreadsheet_id,
                "--sheet", sheet,
                "--data", data,
                "--input-option", input_option,
            ],
            account,
        )

if _tool_enabled("sheets_list_tabs"):
    @mcp.tool()
    async def sheets_list_tabs(
        spreadsheet_id: str, account: str = "1"
    ) -> dict | list | str:
        """List all sheet tabs in a Google Sheets spreadsheet.

        Args:
            spreadsheet_id: The spreadsheet ID
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER, ["list-sheets", "--spreadsheet-id", spreadsheet_id], account
        )

if _tool_enabled("sheets_add_tab"):
    @mcp.tool()
    async def sheets_add_tab(
        spreadsheet_id: str, title: str, account: str = "1"
    ) -> dict | list | str:
        """Add a new sheet tab to a Google Sheets spreadsheet.

        Args:
            spreadsheet_id: The spreadsheet ID
            title: New tab name
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER, ["add-sheet", "--spreadsheet-id", spreadsheet_id, "--title", title], account
        )


if _tool_enabled("sheets_insert_dimension"):
    @mcp.tool()
    async def sheets_insert_dimension(
        spreadsheet_id: str,
        sheet: str,
        dimension: str,
        start_index: int,
        count: int = 1,
        inherit_from_before: bool = True,
        account: str = "1",
    ) -> dict | list | str:
        """Insert rows or columns into a sheet tab.

        Args:
            spreadsheet_id: The spreadsheet ID
            sheet: Tab name (or numeric sheetId)
            dimension: ROWS or COLUMNS
            start_index: 0-based index to insert at (column A = 0, row 1 = 0)
            count: Number of rows/columns to insert (default 1)
            inherit_from_before: Copy formatting from the row/column before the
                insert point (default true); false copies from the one after
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = [
            "insert-dimension",
            f"--spreadsheet-id={spreadsheet_id}",
            f"--sheet={sheet}",
            f"--dimension={dimension}",
            f"--start-index={start_index}",
            f"--count={count}",
        ]
        if not inherit_from_before:
            args.append("--no-inherit-from-before")
        return await _run_json(SHEETS_WRAPPER, args, account)

if _tool_enabled("sheets_delete_dimension"):
    @mcp.tool()
    async def sheets_delete_dimension(
        spreadsheet_id: str,
        sheet: str,
        dimension: str,
        start_index: int,
        end_index: int,
        account: str = "1",
    ) -> dict | list | str:
        """Delete rows or columns from a sheet tab (destructive).

        Args:
            spreadsheet_id: The spreadsheet ID
            sheet: Tab name (or numeric sheetId)
            dimension: ROWS or COLUMNS
            start_index: 0-based first index to delete (inclusive)
            end_index: 0-based end index (exclusive); deletes [start, end)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER,
            [
                "delete-dimension",
                f"--spreadsheet-id={spreadsheet_id}",
                f"--sheet={sheet}",
                f"--dimension={dimension}",
                f"--start-index={start_index}",
                f"--end-index={end_index}",
            ],
            account,
        )


if _tool_enabled("sheets_format_range"):
    @mcp.tool()
    async def sheets_format_range(
        spreadsheet_id: str,
        range: str,
        bold: bool | None = None,
        italic: bool | None = None,
        text_color: str | None = None,
        background_color: str | None = None,
        number_format: str | None = None,
        wrap: bool | None = None,
        horizontal_alignment: str | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Format a range of cells. Only the parameters you pass are changed.

        Args:
            spreadsheet_id: The spreadsheet ID
            range: A1 notation with tab name (e.g. "Sheet1!A1:C1" or "'Read me'!A1:B2")
            bold: Bold on/off
            italic: Italic on/off
            text_color: Text color as #RRGGBB
            background_color: Background color as #RRGGBB
            number_format: Number format pattern (e.g. "#,##0.00", "0.0%")
            wrap: true wraps text, false overflows into neighbouring cells
            horizontal_alignment: LEFT, CENTER or RIGHT
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["format-range", f"--spreadsheet-id={spreadsheet_id}", f"--range={range}"]
        if bold is not None:
            args += [f"--bold={str(bold).lower()}"]
        if italic is not None:
            args += [f"--italic={str(italic).lower()}"]
        if text_color is not None:
            args += [f"--text-color={text_color}"]
        if background_color is not None:
            args += [f"--background-color={background_color}"]
        if number_format is not None:
            args += [f"--number-format={number_format}"]
        if wrap is not None:
            args += [f"--wrap={str(wrap).lower()}"]
        if horizontal_alignment is not None:
            args += [f"--horizontal-alignment={horizontal_alignment.upper()}"]
        return await _run_json(SHEETS_WRAPPER, args, account)

if _tool_enabled("sheets_set_dimension_size"):
    @mcp.tool()
    async def sheets_set_dimension_size(
        spreadsheet_id: str,
        sheet: str,
        dimension: str,
        start_index: int,
        end_index: int,
        pixel_size: int,
        account: str = "1",
    ) -> dict | list | str:
        """Set column width or row height (pixels) for a range of columns/rows.

        Args:
            spreadsheet_id: The spreadsheet ID
            sheet: Tab name (or numeric sheetId)
            dimension: COLUMNS (width) or ROWS (height)
            start_index: 0-based first index (inclusive)
            end_index: 0-based end index (exclusive)
            pixel_size: Size in pixels
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            SHEETS_WRAPPER,
            [
                "set-dimension-size",
                f"--spreadsheet-id={spreadsheet_id}",
                f"--sheet={sheet}",
                f"--dimension={dimension}",
                f"--start-index={start_index}",
                f"--end-index={end_index}",
                f"--pixel-size={pixel_size}",
            ],
            account,
        )

if _tool_enabled("sheets_freeze"):
    @mcp.tool()
    async def sheets_freeze(
        spreadsheet_id: str,
        sheet: str,
        rows: int | None = None,
        columns: int | None = None,
        account: str = "1",
    ) -> dict | list | str:
        """Freeze rows and/or columns of a sheet tab (0 unfreezes). Only passed values change.

        Args:
            spreadsheet_id: The spreadsheet ID
            sheet: Tab name (or numeric sheetId)
            rows: Number of rows to freeze
            columns: Number of columns to freeze
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["freeze", f"--spreadsheet-id={spreadsheet_id}", f"--sheet={sheet}"]
        if rows is not None:
            args += [f"--rows={rows}"]
        if columns is not None:
            args += [f"--columns={columns}"]
        return await _run_json(SHEETS_WRAPPER, args, account)


# ---------------------------------------------------------------------------
# Calendar tools
# ---------------------------------------------------------------------------

if _tool_enabled("calendar_list_calendars"):
    @mcp.tool()
    async def calendar_list_calendars(account: str = "1") -> dict | list | str:
        """List all available Google Calendars for the account.

        Args:
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(CALENDAR_WRAPPER, ["calendars"], account)

if _tool_enabled("calendar_list_events"):
    @mcp.tool()
    async def calendar_list_events(
        calendarId: str = "primary",
        days: int = 7,
        time_min: str = "",
        time_max: str = "",
        query: str = "",
        limit: int = 25,
        account: str = "1",
    ) -> dict | list | str:
        """List upcoming events from a Google Calendar.

        Args:
            calendarId: Calendar ID (default: "primary"). Pass a non-primary
                calendar's ID (from calendar_list_calendars) to list its events.
            days: Number of days ahead to list (default: 7)
            time_min: Start time filter (ISO 8601)
            time_max: End time filter (ISO 8601)
            query: Free-text search query to filter events
            limit: Maximum number of events to return (default: 25)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["list", "--calendar", calendarId or "primary", "--days", str(days), "--limit", str(limit)]
        if time_min:
            args.extend(["--time-min", time_min])
        if time_max:
            args.extend(["--time-max", time_max])
        if query:
            args.extend(["--query", query])
        return await _run_json(CALENDAR_WRAPPER, args, account)

if _tool_enabled("calendar_search_events"):
    @mcp.tool()
    async def calendar_search_events(
        query: str,
        calendarId: str = "primary",
        days: int = 30,
        time_min: str = "",
        time_max: str = "",
        limit: int = 25,
        account: str = "1",
    ) -> dict | list | str:
        """Search for events in a Google Calendar by text query.

        Args:
            query: Free-text search query (required)
            calendarId: Calendar ID (default: "primary")
            days: Number of days ahead to search (default: 30)
            time_min: Start time filter (ISO 8601)
            time_max: End time filter (ISO 8601)
            limit: Maximum number of results (default: 25)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = [
            "search", "--calendar", calendarId or "primary", "--query", query,
            "--days", str(days), "--limit", str(limit),
        ]
        if time_min:
            args.extend(["--time-min", time_min])
        if time_max:
            args.extend(["--time-max", time_max])
        return await _run_json(CALENDAR_WRAPPER, args, account)

if _tool_enabled("calendar_get_event"):
    @mcp.tool()
    async def calendar_get_event(
        event_id: str,
        calendarId: str = "primary",
        account: str = "1",
    ) -> dict | list | str:
        """Get full details for a single calendar event including attendee status.

        Args:
            event_id: The event ID
            calendarId: Calendar ID (default: "primary")
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            CALENDAR_WRAPPER, ["get", "--calendar", calendarId or "primary", "--id", event_id], account
        )

if _tool_enabled("calendar_create_event"):
    @mcp.tool()
    async def calendar_create_event(
        summary: str,
        start: str,
        end: str,
        calendarId: str = "primary",
        description: str = "",
        location: str = "",
        show_as_free: bool = False,
        account: str = "1",
    ) -> dict | list | str:
        """Create a new event on a Google Calendar.

        Args:
            summary: Event title
            start: Start time (ISO 8601, e.g. "2026-04-05T10:00:00-04:00")
            end: End time (ISO 8601)
            calendarId: Calendar ID (default: "primary")
            description: Event description
            location: Event location
            show_as_free: If true, show as Free instead of Busy
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["create", "--calendar", calendarId or "primary", "--summary", summary, "--start", start, "--end", end]
        if description:
            args.extend(["--description", description])
        if location:
            args.extend(["--location", location])
        if show_as_free:
            args.append("--free")
        return await _run_json(CALENDAR_WRAPPER, args, account)

if _tool_enabled("calendar_update_event"):
    @mcp.tool()
    async def calendar_update_event(
        event_id: str,
        calendarId: str = "primary",
        summary: str = "",
        description: str = "",
        location: str = "",
        start: str = "",
        end: str = "",
        show_as_free: bool = False,
        show_as_busy: bool = False,
        account: str = "1",
    ) -> dict | list | str:
        """Update an existing calendar event. Only provided fields are changed.

        Args:
            event_id: The event ID to update (required)
            calendarId: Calendar ID (default: "primary")
            summary: Updated event title
            description: Updated event description
            location: Updated location
            start: Updated start time (ISO 8601)
            end: Updated end time (ISO 8601)
            show_as_free: Set visibility to Free
            show_as_busy: Set visibility to Busy
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["update", "--calendar", calendarId or "primary", "--id", event_id]
        if summary:
            args.extend(["--summary", summary])
        if description:
            args.extend(["--description", description])
        if location:
            args.extend(["--location", location])
        if start:
            args.extend(["--start", start])
        if end:
            args.extend(["--end", end])
        if show_as_free:
            args.append("--free")
        if show_as_busy:
            args.append("--busy")
        return await _run_json(CALENDAR_WRAPPER, args, account)

if _tool_enabled("calendar_delete_event"):
    @mcp.tool()
    async def calendar_delete_event(
        event_id: str,
        calendarId: str = "primary",
        account: str = "1",
    ) -> dict | list | str:
        """Delete an event from a Google Calendar.

        Args:
            event_id: The event ID to delete (required)
            calendarId: Calendar ID (default: "primary")
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            CALENDAR_WRAPPER, ["delete", "--calendar", calendarId or "primary", "--id", event_id], account
        )

if _tool_enabled("calendar_respond_to_event"):
    @mcp.tool()
    async def calendar_respond_to_event(
        event_id: str,
        response: str,
        calendar_id: str = "primary",
        comment: str = "",
        notify: bool = True,
        account: str = "1",
    ) -> dict | list | str:
        """RSVP to a calendar invitation as the connected account.

        Only this account's own attendee entry changes; other attendees are
        sent back untouched. Errors if the account is not an attendee.

        Args:
            event_id: The event ID to respond to (required)
            response: 'accepted', 'declined' or 'tentative' (required)
            calendar_id: Calendar ID (default: "primary")
            comment: Optional note sent with the response
            notify: Email the organizer/guests about the response (default: True)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = [
            "respond",
            f"--calendar={calendar_id or 'primary'}",
            f"--id={event_id}",
            f"--response={response}",
        ]
        if comment:
            args.append(f"--comment={comment}")
        if not notify:
            args.append("--no-notify")
        return await _run_json(CALENDAR_WRAPPER, args, account)


# ---------------------------------------------------------------------------
# Contacts tools
# ---------------------------------------------------------------------------

if _tool_enabled("contacts_list"):
    @mcp.tool()
    async def contacts_list(
        page_size: int = 100,
        page_token: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """List contacts from Google Contacts.

        Args:
            page_size: Number of contacts per page (default: 100)
            page_token: Token for next page of results (from a previous list call)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["list", "--page-size", str(page_size)]
        if page_token:
            args.extend(["--page-token", page_token])
        return await _run_json(CONTACTS_WRAPPER, args, account)

if _tool_enabled("contacts_get"):
    @mcp.tool()
    async def contacts_get(
        resource_name: str,
        account: str = "1",
    ) -> dict | list | str:
        """Get a single contact by resource name.

        Args:
            resource_name: Contact resource name (e.g. "people/c123456")
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            CONTACTS_WRAPPER, ["get", "--resource-name", resource_name], account
        )

if _tool_enabled("contacts_search"):
    @mcp.tool()
    async def contacts_search(
        query: str,
        page_size: int = 30,
        account: str = "1",
    ) -> dict | list | str:
        """Search contacts by name, email, phone, or other fields.

        Args:
            query: Search query string
            page_size: Maximum results to return (default: 30)
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            CONTACTS_WRAPPER, ["search", "--query", query, "--page-size", str(page_size)], account
        )

if _tool_enabled("contacts_create"):
    @mcp.tool()
    async def contacts_create(
        given_name: str = "",
        family_name: str = "",
        email: str = "",
        phone: str = "",
        organization: str = "",
        title: str = "",
        notes: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """Create a new contact in Google Contacts.

        Args:
            given_name: First name
            family_name: Last name
            email: Email address
            phone: Phone number
            organization: Company/organization name
            title: Job title
            notes: Notes/biography
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["create"]
        if given_name:
            args.extend(["--given-name", given_name])
        if family_name:
            args.extend(["--family-name", family_name])
        if email:
            args.extend(["--email", email])
        if phone:
            args.extend(["--phone", phone])
        if organization:
            args.extend(["--organization", organization])
        if title:
            args.extend(["--title", title])
        if notes:
            args.extend(["--notes", notes])
        return await _run_json(CONTACTS_WRAPPER, args, account)

if _tool_enabled("contacts_update"):
    @mcp.tool()
    async def contacts_update(
        resource_name: str,
        etag: str,
        given_name: str = "",
        family_name: str = "",
        email: str = "",
        phone: str = "",
        organization: str = "",
        title: str = "",
        notes: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """Update an existing contact. Requires the etag from a get/list call.

        Args:
            resource_name: Contact resource name (e.g. "people/c123456")
            etag: Contact etag (required for concurrency — get it from contacts_get)
            given_name: Updated first name
            family_name: Updated last name
            email: Updated email address
            phone: Updated phone number
            organization: Updated company/organization
            title: Updated job title
            notes: Updated notes
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["update", "--resource-name", resource_name, "--etag", etag]
        if given_name:
            args.extend(["--given-name", given_name])
        if family_name:
            args.extend(["--family-name", family_name])
        if email:
            args.extend(["--email", email])
        if phone:
            args.extend(["--phone", phone])
        if organization:
            args.extend(["--organization", organization])
        if title:
            args.extend(["--title", title])
        if notes:
            args.extend(["--notes", notes])
        return await _run_json(CONTACTS_WRAPPER, args, account)

if _tool_enabled("contacts_delete"):
    @mcp.tool()
    async def contacts_delete(
        resource_name: str,
        account: str = "1",
    ) -> dict | list | str:
        """Delete a contact by resource name.

        Args:
            resource_name: Contact resource name (e.g. "people/c123456")
            account: Google account '1' (primary) or '2' (secondary)
        """
        return await _run_json(
            CONTACTS_WRAPPER, ["delete", "--resource-name", resource_name], account
        )


# ---------------------------------------------------------------------------
# Maps tools
# ---------------------------------------------------------------------------

if _tool_enabled("maps_directions"):
    @mcp.tool()
    async def maps_directions(
        origin: str,
        destination: str,
        mode: str = "drive",
        departure: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """Get full route directions between two locations via Google Maps Routes API.

        Args:
            origin: Starting address or place name
            destination: Destination address or place name
            mode: Travel mode — "drive", "transit", "walk", or "bicycle" (default: "drive")
            departure: Departure time (ISO 8601, optional)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["directions", "--origin", origin, "--destination", destination, "--mode", mode]
        if departure:
            args.extend(["--departure", departure])
        return await _run_json(MAPS_WRAPPER, args, account)

if _tool_enabled("maps_distance"):
    @mcp.tool()
    async def maps_distance(
        origin: str,
        destination: str,
        mode: str = "drive",
        departure: str = "",
        account: str = "1",
    ) -> dict | list | str:
        """Get travel time and distance between two locations (summary only).

        Args:
            origin: Starting address or place name
            destination: Destination address or place name
            mode: Travel mode — "drive", "transit", "walk", or "bicycle" (default: "drive")
            departure: Departure time (ISO 8601, optional)
            account: Google account '1' (primary) or '2' (secondary)
        """
        args = ["distance", "--origin", origin, "--destination", destination, "--mode", mode]
        if departure:
            args.extend(["--departure", departure])
        return await _run_json(MAPS_WRAPPER, args, account)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def main() -> None:
    """Console entry point (`google-workspace-mcp`). Serves the MCPServer app
    over streamable-HTTP (default port 9848, the port start-mcp.sh's daemon serves)."""
    # Fail fast on a broken/editable install rather than serving a daemon whose
    # every tool call ENOENTs on a vanished wrapper dir (#18).
    _assert_wrappers_resolvable()
    mcp.run(transport="streamable-http", host="127.0.0.1", port=9848)


if __name__ == "__main__":
    main()
