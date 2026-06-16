#!/usr/bin/env bash
# Local read-only smoke test against the live Toss Securities API.
#
# Credentials are read from the macOS keychain at runtime — never hardcoded,
# never committed. This wrapper carries no secrets itself; it only fetches them
# from the keychain at run time and exports them for the Python smoke script.
#
# One-time keychain setup (already done on this machine):
#   security add-generic-password -s tossinvest-client-id     -a "$USER" -w 'YOUR_ID'
#   security add-generic-password -s tossinvest-client-secret -a "$USER" -w 'YOUR_SECRET'
#
# Usage:
#   ./scripts/smoke_live.sh
set -euo pipefail

PYTHON=/Users/suhjae/Developer/tossinvest-py/.venv/bin/python
SMOKE=/Users/suhjae/Developer/tossinvest-py/scripts/smoke_live.py

read_secret() {
  security find-generic-password -s "$1" -w 2>/dev/null || {
    echo "error: keychain item '$1' not found (see setup notes in this script)" >&2
    exit 1
  }
}

TOSSINVEST_CLIENT_ID="$(read_secret tossinvest-client-id)"
TOSSINVEST_CLIENT_SECRET="$(read_secret tossinvest-client-secret)"
export TOSSINVEST_CLIENT_ID TOSSINVEST_CLIENT_SECRET

echo "smoke: credentials loaded from keychain (client_id ${#TOSSINVEST_CLIENT_ID} chars)" >&2
exec "$PYTHON" "$SMOKE" "$@"
