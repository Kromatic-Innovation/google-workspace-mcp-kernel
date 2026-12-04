"""Shared structured error helper for Google API wrappers.

Maps common error patterns to suggested remediation actions so agents
and humans know what to do when something fails.
"""

from __future__ import annotations


def structured_error(error: str) -> dict:
    """Build structured error dict with suggested_action based on error pattern."""
    result: dict[str, str] = {"error": error}

    e_lower = error.lower()

    if "could not be read from 1password" in e_lower and "(`op`) not found" not in e_lower:
        # issue #60: the `op` call failed (timeout, network, sign-in) — the
        # item may well exist. Checked FIRST because the echoed `op`
        # diagnostic can itself contain words the other branches key on:
        # "insufficient" (an `op` permissions error), "1password cli" (the
        # timeout message), or "could not resolve" (DNS).
        # A missing `op` binary still falls through to op_not_found.
        result["error_code"] = "op_read_failed"
        result["suggested_action"] = (
            "1Password could not be read (timeout, no network, or `op` not "
            "signed in). This is not a missing credential — do not re-auth. "
            "Check `op` can reach 1Password, then retry."
        )
    elif "invalid_grant" in e_lower:
        result["error_code"] = "invalid_grant"
        result["suggested_action"] = (
            "Refresh token is stale or revoked. "
            "Run: python -m google_workspace_mcp_kernel.google_reauth --account <N>"
        )
    elif "permission_denied" in e_lower or "insufficient" in e_lower:
        result["error_code"] = "permission_denied"
        result["suggested_action"] = (
            "OAuth token may lack required scopes. "
            "Re-authorize: python -m google_workspace_mcp_kernel.google_reauth --account <N>"
        )
    elif "op: command not found" in e_lower or "1password cli" in e_lower:
        result["error_code"] = "op_not_found"
        result["suggested_action"] = (
            "Install the 1Password CLI: "
            "https://developer.1password.com/docs/cli/get-started/"
        )
    elif "not found in 1password" in e_lower or "could not resolve" in e_lower:
        result["error_code"] = "op_item_missing"
        result["suggested_action"] = (
            "1Password item not found. Check vault 'Agent Tools' has the "
            "expected items (see the README's Auth model section)."
        )
    elif "token refresh failed" in e_lower:
        result["error_code"] = "token_refresh_failed"
        result["suggested_action"] = (
            "OAuth token refresh failed. Check client_id/client_secret in "
            "1Password. Run: python -m google_workspace_mcp_kernel.google_reauth --account <N>"
        )
    elif "credentials not found" in e_lower:
        result["error_code"] = "no_credentials"
        result["suggested_action"] = (
            "No credentials found in 1Password. "
            "Run: python -m google_workspace_mcp_kernel.google_reauth --account <N>"
        )
    elif "delete" in e_lower and "not permitted" in e_lower:
        result["error_code"] = "delete_blocked"
        result["suggested_action"] = (
            "DELETE operations are blocked by policy. "
            "Use move_file to relocate files instead."
        )
    elif e_lower.startswith("draft not found"):
        result["error_code"] = "not_found"
        result["suggested_action"] = (
            "No draft has that ID (it may have been sent or deleted). "
            "List current drafts with gmail_list_drafts."
        )
    else:
        # issue #67: every wrapper error carries an error_code, so a caller
        # can always branch on it; an unmatched pattern is "unclassified".
        result["error_code"] = "unclassified"

    return result
