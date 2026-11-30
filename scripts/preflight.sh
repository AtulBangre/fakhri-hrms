#!/usr/bin/env bash
# ==============================================================================
# Fakhri HRMS - pre-deployment checks
#
# Run before anything is built or switched. Exits non-zero (and the deploy stops,
# leaving the live containers untouched) when the configuration would break the app
# or leave the Face API open to the internet.
#
#   scripts/preflight.sh            # used by deploy_zero_downtime.sh
#   ALLOW_OPEN_FACEAPI=1 ...        # deliberate override (not recommended)
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${ENV_FILE:-${APP_DIR}/.env}"
FAIL=0

fail() { echo "  ✗ $*"; FAIL=1; }
warn() { echo "  ! $*"; }
ok()   { echo "  ✓ $*"; }

# Read KEY=value from .env without executing it (values may contain $ or spaces).
env_value() {
    local key="$1"
    [ -f "$ENV_FILE" ] || return 0
    { grep -E "^${key}=" "$ENV_FILE" || true; } | tail -n 1 | cut -d= -f2- \
        | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

echo ">>> Preflight checks (${ENV_FILE})"

if [ ! -f "$ENV_FILE" ]; then
    fail ".env not found. Copy .env.example to .env and fill it in."
else
    ok ".env present"
fi

# --- WhatsApp: choosing waha needs a key (the app refuses to start otherwise)
PROVIDER="$(env_value HRMS_WHATSAPP_PROVIDER)"
WAHA_KEY="$(env_value HRMS_WAHA_API_KEY)"
if [ "${PROVIDER:-console}" = "waha" ]; then
    if [ -z "$WAHA_KEY" ] || [ "$WAHA_KEY" = "fakhri_hrms_waha_secret" ]; then
        fail "HRMS_WHATSAPP_PROVIDER=waha but HRMS_WAHA_API_KEY is empty or the old public default."
    else
        ok "WhatsApp provider waha with a private key"
    fi
else
    ok "WhatsApp provider: ${PROVIDER:-console}"
fi

# --- Face API: it is routed publicly by Caddy, so it must require a key
SERVICE_KEY="$(env_value FACEAPI_SERVICE_KEY)"
HRMS_KEY="$(env_value HRMS_FACEAPI_KEY)"
AUTH="$(env_value FACEAPI_AUTH_ENABLED)"
if [ "${AUTH:-true}" = "false" ]; then
    if [ "${ALLOW_OPEN_FACEAPI:-0}" = "1" ]; then
        warn "FACEAPI_AUTH_ENABLED=false (override accepted): the Face API is open to anyone who can reach it."
    else
        fail "FACEAPI_AUTH_ENABLED=false while Caddy routes the Face API publicly. Remove that line (default is true)."
    fi
fi
if [ -z "$SERVICE_KEY" ] && [ -z "$HRMS_KEY" ]; then
    if [ "${ALLOW_OPEN_FACEAPI:-0}" = "1" ]; then
        warn "No FACEAPI_SERVICE_KEY: the Face API stays in open (personal) mode (override accepted)."
    else
        fail "FACEAPI_SERVICE_KEY is not set. Add a long random value to .env, e.g.:
      echo \"FACEAPI_SERVICE_KEY=\$(openssl rand -hex 32)\" >> .env"
    fi
else
    ok "Face API key configured (the HRMS uses ${HRMS_KEY:+HRMS_FACEAPI_KEY}${HRMS_KEY:-FACEAPI_SERVICE_KEY})"
fi

# --- Secret key for sessions
if [ -z "$(env_value HRMS_SECRET_KEY)" ]; then
    warn "HRMS_SECRET_KEY not set in .env; the app keeps using data/secret_key.txt (fine if that file persists)."
fi

if [ "$FAIL" -ne 0 ]; then
    echo "❌ Preflight failed. Nothing was changed; the live app is untouched."
    exit 1
fi
echo "✅ Preflight passed."
