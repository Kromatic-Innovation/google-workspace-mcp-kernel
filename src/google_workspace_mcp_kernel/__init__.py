"""google_workspace_mcp_kernel — shared Google Workspace API kernel.

Wrapper modules for Drive, Gmail, Docs, Sheets, Calendar, Contacts, and Maps,
plus an MCP server that exposes them. Import a wrapper directly, e.g.::

    from google_workspace_mcp_kernel import google_contacts_wrapper

The wrappers are pure-stdlib (urllib/json/subprocess) and authenticate against
Google OAuth credentials stored in 1Password (see README.md → Auth model).
"""

__all__ = [
    "gmail_wrapper",
    "google_auth_errors",
    "google_calendar_wrapper",
    "google_contacts_wrapper",
    "google_docs_wrapper",
    "google_drive_wrapper",
    "google_maps_wrapper",
    "google_reauth",
    "google_sheets_wrapper",
    "load_private_config",
]
