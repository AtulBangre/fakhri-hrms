#!/usr/bin/env bash
# ==============================================================================
# Fakhri HRMS - Blue-Green Zero-Downtime Deployment Script
#
# How it works:
# 1. Pulls latest code from git and runs preflight checks
# 2. Pulls pre-built image from GHCR (no heavy on-VM docker build by default)
# 3. Starts the inactive slot (api-blue or api-green) via Docker Compose
# 4. Waits until the new slot passes /api/health ("database":"ok")
# 5. Atomically updates deploy/active_upstream.caddy, validates, and reloads Caddy
# 6. Drains in-flight requests (10s) and stops the old slot to free RAM
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "$APP_DIR"

CADDY_CONTAINER="${CADDY_CONTAINER:-fakhri-hrms-caddy-1}"
UPSTREAM_FILE="${APP_DIR}/deploy/active_upstream.caddy"
DRAIN_SECONDS="${DRAIN_SECONDS:-10}"
SWITCHED=0
PREV_UPSTREAM=""
TARGET=""

write_upstream() {
    local target="$1"
    # Overwrite in place so the single-file Docker bind mount keeps the same inode.
    cat > "$UPSTREAM_FILE" <<EOF
(api_ask) {
	ask http://${target}:8100/internal/caddy-allow-domain
}

(api_proxy) {
	reverse_proxy ${target}:8100 {
		header_up X-Real-IP {remote_host}
		transport http {
			read_timeout 120s
		}
	}
}
EOF
}

app_healthy() {
    docker exec "$CADDY_CONTAINER" wget -q -O - "http://$1:8100/healthz?deep=1" 2>/dev/null \
        | grep -q '"status":"ok"'
}

rollback_on_error() {
    local rc=$?
    if [ "$rc" -ne 0 ] && [ "$SWITCHED" -eq 0 ] && [ -n "$TARGET" ]; then
        echo ">>> Deployment failed before traffic switch; stopping '${TARGET}'..."
        docker compose --profile bluegreen stop "$TARGET" >/dev/null 2>&1 || true
        docker compose --profile bluegreen rm -f "$TARGET" >/dev/null 2>&1 || true
        if [ -n "$PREV_UPSTREAM" ]; then
            write_upstream "$PREV_UPSTREAM"
        fi
    fi
    exit "$rc"
}
trap rollback_on_error EXIT

echo "=================================================================="
echo "Starting Blue-Green Zero-Downtime Deployment for Fakhri HRMS"
echo "=================================================================="

if [ "${SKIP_GIT_PULL:-0}" != "1" ]; then
    echo ">>> Pulling latest code from git..."
    git pull --ff-only origin main
fi

"${APP_DIR}/scripts/preflight.sh"

# Ensure upstream snippet exists before inspecting or reloading Caddy.
if [ ! -f "$UPSTREAM_FILE" ]; then
    if docker ps --format '{{.Names}}' | grep -q '^fakhri-hrms-api-1$'; then
        write_upstream "api"
    else
        write_upstream "api-blue"
    fi
fi

if grep -q 'http://api-blue:8100' "$UPSTREAM_FILE"; then
    CURRENT="api-blue"
    TARGET="api-green"
elif grep -q 'http://api-green:8100' "$UPSTREAM_FILE"; then
    CURRENT="api-green"
    TARGET="api-blue"
else
    CURRENT="api"
    TARGET="api-blue"
fi
PREV_UPSTREAM="$CURRENT"
echo ">>> Active upstream: '${CURRENT}' -> Deploying to: '${TARGET}'"

if [ "${DEPLOY_FACEAPI:-0}" = "1" ]; then
    echo ">>> DEPLOY_FACEAPI=1 set: updating faceapi first..."
    docker compose up -d --build --no-deps faceapi
fi

if [ "${FORCE_LOCAL_BUILD:-0}" = "1" ]; then
    echo ">>> FORCE_LOCAL_BUILD=1 set: building image locally..."
    docker compose build api
else
    echo ">>> Pulling pre-built image for '${TARGET}'..."
    if ! docker compose --profile bluegreen pull "$TARGET"; then
        echo ">>> Image pull failed; falling back to local build..."
        docker compose build api
    fi
fi

echo ">>> Starting '${TARGET}'..."
docker compose --profile bluegreen up -d --no-deps "$TARGET"

echo ">>> Waiting for '${TARGET}' health check..."
HEALTHY=0
for _ in $(seq 1 60); do
    if app_healthy "$TARGET"; then
        HEALTHY=1
        break
    fi
    printf "."
    sleep 1
done
echo ""

if [ "$HEALTHY" -ne 1 ]; then
    echo "ERROR: '${TARGET}' failed health check! Live traffic stays on '${CURRENT}'."
    docker compose --profile bluegreen logs --tail 30 "$TARGET" || true
    exit 1
fi
echo ">>> '${TARGET}' is healthy."

echo ">>> Switching Caddy upstream to '${TARGET}:8100'..."
write_upstream "$TARGET"
if ! docker exec "$CADDY_CONTAINER" caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1; then
    echo "ERROR: Caddyfile validation failed! Restoring '${CURRENT}'..."
    write_upstream "$CURRENT"
    exit 1
fi
docker exec "$CADDY_CONTAINER" caddy reload --config /etc/caddy/Caddyfile
SWITCHED=1
echo ">>> Traffic switched to '${TARGET}'."

if [ "$DRAIN_SECONDS" -gt 0 ]; then
    echo ">>> Draining in-flight requests on '${CURRENT}' for ${DRAIN_SECONDS}s..."
    sleep "$DRAIN_SECONDS"
fi

echo ">>> Stopping old container '${CURRENT}'..."
if [ "$CURRENT" = "api" ]; then
    docker compose stop api >/dev/null 2>&1 || true
    docker compose rm -f api >/dev/null 2>&1 || true
else
    docker compose --profile bluegreen stop "$CURRENT" >/dev/null 2>&1 || true
    docker compose --profile bluegreen rm -f "$CURRENT" >/dev/null 2>&1 || true
fi

echo "=================================================================="
echo "Zero-downtime Blue-Green deployment complete (active: ${TARGET})"
echo "=================================================================="
