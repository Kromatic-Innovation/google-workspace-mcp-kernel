#!/usr/bin/env bash
# =============================================================================
# Migrate Google OAuth credentials from local file to 1Password Agent Tools vault.
#
# Reads client_id, client_secret, refresh_token from the local creds file
# and creates/updates a "Google OAuth Credentials" item in the Agent Tools vault.
#
# Prerequisites:
#   - op CLI installed and authenticated
#   - OP_SERVICE_ACCOUNT_TOKEN set (or interactive op session)
#   - Local creds file at ~/.config/nanoclaw/secrets/google-gmail.json
#     or ~/.openclaw/secrets/google-gmail.json
#
# Usage:
#   ./migrate-creds-to-op.sh           # Migrate and verify
#   ./migrate-creds-to-op.sh --dry-run # Show what would be stored (no write)
# =============================================================================

set -euo pipefail

ITEM_NAME="Google OAuth Credentials"
VAULT="Agent Tools"
DRY_RUN=false

[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=true

# ── Load OP_SERVICE_ACCOUNT_TOKEN from Keychain if not set ──────────────────

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]]; then
  OP_SERVICE_ACCOUNT_TOKEN="$(security find-generic-password -s op-box-claude -a service-account-token -w 2>/dev/null)" || true
  export OP_SERVICE_ACCOUNT_TOKEN
fi

if [[ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]]; then
  echo "ERROR: OP_SERVICE_ACCOUNT_TOKEN not available."
  echo "Set it via env var or store in Keychain: security add-generic-password -s op-box-claude -a service-account-token -w '<token>'"
  exit 1
fi

# ── Find local creds file ──────────────────────────────────────────────────

CREDS_FILE=""
for candidate in \
  "$HOME/.config/nanoclaw/secrets/google-gmail.json" \
  "$HOME/.openclaw/secrets/google-gmail.json"; do
  if [[ -f "$candidate" ]]; then
    CREDS_FILE="$candidate"
    break
  fi
done

if [[ -z "$CREDS_FILE" ]]; then
  echo "ERROR: No local creds file found."
  echo "Checked: ~/.config/nanoclaw/secrets/google-gmail.json, ~/.openclaw/secrets/google-gmail.json"
  exit 1
fi

echo "Source: $CREDS_FILE"

# ── Extract fields (without exposing values in logs) ───────────────────────

CLIENT_ID="$(python3 -c "import json; print(json.load(open('$CREDS_FILE'))['client_id'])")"
CLIENT_SECRET="$(python3 -c "import json; print(json.load(open('$CREDS_FILE'))['client_secret'])")"
REFRESH_TOKEN="$(python3 -c "import json; print(json.load(open('$CREDS_FILE'))['refresh_token'])")"

if [[ -z "$CLIENT_ID" || -z "$CLIENT_SECRET" || -z "$REFRESH_TOKEN" ]]; then
  echo "ERROR: Missing required fields in creds file."
  exit 1
fi

echo "Fields found: client_id (${#CLIENT_ID} chars), client_secret (${#CLIENT_SECRET} chars), refresh_token (${#REFRESH_TOKEN} chars)"

if [[ "$DRY_RUN" == true ]]; then
  echo "[DRY RUN] Would create/update '$ITEM_NAME' in vault '$VAULT' with 3 fields."
  exit 0
fi

# ── Create or update the 1Password item ────────────────────────────────────

# Check if item already exists
if op item get "$ITEM_NAME" --vault "$VAULT" &>/dev/null; then
  echo "Updating existing item '$ITEM_NAME'..."
  op item edit "$ITEM_NAME" --vault "$VAULT" \
    "client_id=$CLIENT_ID" \
    "client_secret=$CLIENT_SECRET" \
    "refresh_token=$REFRESH_TOKEN" \
    >/dev/null
else
  echo "Creating new item '$ITEM_NAME' in vault '$VAULT'..."
  op item create --category login --vault "$VAULT" \
    --title "$ITEM_NAME" \
    "client_id=$CLIENT_ID" \
    "client_secret=$CLIENT_SECRET" \
    "refresh_token=$REFRESH_TOKEN" \
    >/dev/null
fi

echo "Done. Verifying..."

# ── Verify ─────────────────────────────────────────────────────────────────

VERIFY_ID="$(op read "op://$VAULT/$ITEM_NAME/client_id" 2>/dev/null)" || true
if [[ "${VERIFY_ID:0:10}" == "${CLIENT_ID:0:10}" ]]; then
  echo "Verified: op://$VAULT/$ITEM_NAME/client_id matches."
  echo ""
  echo "You can now optionally remove the local creds file:"
  echo "  rm $CREDS_FILE"
  echo ""
  echo "The wrappers will use 1Password as primary source."
else
  echo "WARNING: Verification failed. Check the item manually:"
  echo "  op item get '$ITEM_NAME' --vault '$VAULT'"
fi
