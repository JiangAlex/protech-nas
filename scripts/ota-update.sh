#!/bin/bash
# ──────────────────────────────────────────────────────────────────────────────
# ProTech NAS — OTA System Update Script
# Standalone script that can be triggered by cron or manually.
#
# Usage:
#   ./scripts/ota-update.sh
#   ./scripts/ota-update.sh --check-only   # Only check, don't apply
#
# Prerequisites: curl, jq, tar, git, python3-venv
# ──────────────────────────────────────────────────────────────────────────────

set -euo pipefail

# ─── Configuration (override via environment or .env) ─────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Load .env if exists
if [ -f "$PROJECT_ROOT/backend/.env" ]; then
  set -a
  source "$PROJECT_ROOT/backend/.env"
  set +a
fi

SERVER_URL="${OTA_SERVER_URL:-http://localhost:8060}"
DEVICE_ID="${OTA_DEVICE_ID:-1}"
DEPLOY_MODE="${OTA_DEPLOY_MODE:-systemd}"
APP_DIR="${OTA_APP_DIR:-/opt/protech-nas}"
WEB_DIR="${OTA_WEB_DIR:-/var/www/protech-nas}"
# Device token for the OTA server (shared with backend/src/services/ota_client.py)
TOKEN_FILE="${OTA_TOKEN_FILE:-$PROJECT_ROOT/backend/.ota_device_token}"

# Use project root as APP_DIR in dev mode
if [ ! -d "$APP_DIR" ] && [ -d "$PROJECT_ROOT/.git" ]; then
  APP_DIR="$PROJECT_ROOT"
fi

LOCK_FILE="/tmp/protech-nas-update.lock"
LOG_FILE="/var/log/protech-nas-update.log"
CHECK_ONLY=false

# ─── Parse arguments ──────────────────────────────────────────────────────────

for arg in "$@"; do
  case $arg in
    --check-only)
      CHECK_ONLY=true
      ;;
    --help|-h)
      echo "Usage: $0 [--check-only] [--help]"
      echo "  --check-only  Only check for updates, don't apply"
      exit 0
      ;;
  esac
done

# ─── Utilities ────────────────────────────────────────────────────────────────

log() {
  local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $1"
  echo "$msg"
  # The group catches the error of the redirection itself (no write access to $LOG_FILE): with
  # `>> file 2>/dev/null` the >> fails before stderr is redirected, and bash prints the error.
  { echo "$msg" >> "$LOG_FILE"; } 2>/dev/null || true
}

cleanup() {
  rm -f "$LOCK_FILE" 2>/dev/null || true
}
trap cleanup EXIT

# ─── Device token (X-Device-Token) ───────────────────────────────────────────
# The OTA server issues a token once, in the response of a check that sends "request_token": true.
# It is kept in $TOKEN_FILE (mode 600) and sent on every request. After an admin reset on the
# server the old token gets 401: the check forgets it and asks for a new one, once.

DEVICE_TOKEN=$(cat "$TOKEN_FILE" 2>/dev/null | tr -d '[:space:]' || true)

auth_header() {   # prints the curl arguments for the token (nothing without a token)
  if [ -n "$DEVICE_TOKEN" ]; then
    printf '%s\n' "-H" "X-Device-Token: $DEVICE_TOKEN"
  fi
}

save_token() {
  local tmp
  tmp=$(umask 077 && mktemp "$(dirname "$TOKEN_FILE")/.ota_device_token.XXXXXX") || return 1
  printf '%s' "$1" > "$tmp" && chmod 600 "$tmp" && mv -f "$tmp" "$TOKEN_FILE"
}

# MAC of the default-route interface, else the first physical NIC (Docker bridges etc. are skipped:
# the server compares the MAC when it issues the token)
primary_mac() {
  local dev mac
  dev=$(awk 'NR > 1 && $2 == "00000000" { print $1; exit }' /proc/net/route 2>/dev/null || true)
  if [ -n "$dev" ] && [ -e "/sys/class/net/$dev/device" ]; then
    mac=$(cat "/sys/class/net/$dev/address" 2>/dev/null || true)
    [ -n "$mac" ] && [ "$mac" != "00:00:00:00:00:00" ] && { echo "$mac"; return; }
  fi
  for d in /sys/class/net/*; do
    [ -e "$d/device" ] || continue
    mac=$(cat "$d/address" 2>/dev/null || true)
    [ -n "$mac" ] && [ "$mac" != "00:00:00:00:00:00" ] && { echo "$mac"; return; }
  done
  echo ""
}

# ─── Lock check ──────────────────────────────────────────────────────────────

if [ -f "$LOCK_FILE" ]; then
  LOCK_PID=$(cat "$LOCK_FILE" 2>/dev/null || echo "")
  if [ -n "$LOCK_PID" ] && kill -0 "$LOCK_PID" 2>/dev/null; then
    log "ERROR: Update already in progress (PID: $LOCK_PID)"
    exit 1
  fi
  # Stale lock file
  rm -f "$LOCK_FILE"
fi

echo $$ > "$LOCK_FILE"

# ─── Read current version ────────────────────────────────────────────────────

CURRENT_VERSION=$(cat "$APP_DIR/VERSION" 2>/dev/null || echo "unknown")
CURRENT_HASH=$(cd "$APP_DIR" && git rev-parse --short HEAD 2>/dev/null || echo "unknown")

log "Current version: $CURRENT_VERSION (hash: $CURRENT_HASH)"
log "OTA Server: $SERVER_URL | Device ID: $DEVICE_ID | Mode: $DEPLOY_MODE"

# ─── Step 1: Check for updates ───────────────────────────────────────────────

log "Checking for updates..."

MAC_ADDRESS=$(primary_mac)

ota_check() {   # prints the response body, then the HTTP status code on the last line
  local request_token=true
  [ -n "$DEVICE_TOKEN" ] && request_token=false
  local body
  body=$(jq -n --argjson id "$DEVICE_ID" --arg v "$CURRENT_VERSION" --arg h "$CURRENT_HASH" \
    --arg mode "$DEPLOY_MODE" --arg mac "$MAC_ADDRESS" --argjson req "$request_token" \
    '{device_id: $id, current_version: $v, current_git_hash: $h, device_type: "nas",
      deploy_mode: $mode, mac_address: (if $mac == "" then null else $mac end), request_token: $req}')
  local -a auth
  mapfile -t auth < <(auth_header)
  curl -s --max-time 15 -w "\n%{http_code}" -X POST "$SERVER_URL/api/ota/nas/check" \
    -H "Content-Type: application/json" ${auth[@]+"${auth[@]}"} -d "$body"
}

RESULT=$(ota_check 2>/dev/null) || {
  log "ERROR: Cannot connect to OTA server at $SERVER_URL"
  exit 1
}
HTTP_CODE=$(echo "$RESULT" | tail -1)
if [ "$HTTP_CODE" = "401" ] && [ -n "$DEVICE_TOKEN" ]; then
  log "Device token rejected by the server (reset by the admin?); asking for a new one"
  rm -f "$TOKEN_FILE"
  DEVICE_TOKEN=""
  RESULT=$(ota_check 2>/dev/null) || {
    log "ERROR: Cannot connect to OTA server at $SERVER_URL"
    exit 1
  }
  HTTP_CODE=$(echo "$RESULT" | tail -1)
fi
RESPONSE=$(echo "$RESULT" | sed '$d')
if [ "$HTTP_CODE" = "401" ]; then
  log "ERROR: OTA server rejected this device (401): no valid device token. Ask the server admin to check the device's authentication log."
  exit 1
fi
if [ "$HTTP_CODE" != "200" ]; then
  log "ERROR: OTA server error (HTTP $HTTP_CODE)"
  exit 1
fi

NEW_TOKEN=$(echo "$RESPONSE" | jq -r '.device_token // empty' 2>/dev/null || true)
if [ -n "$NEW_TOKEN" ]; then
  if save_token "$NEW_TOKEN"; then
    DEVICE_TOKEN="$NEW_TOKEN"
    log "Device token received and saved to $TOKEN_FILE"
  else
    log "ERROR: Cannot save the device token to $TOKEN_FILE"
  fi
fi

UPDATE_AVAILABLE=$(echo "$RESPONSE" | jq -r '.update_available' 2>/dev/null || echo "false")

if [ "$UPDATE_AVAILABLE" != "true" ]; then
  log "System is up to date."
  exit 0
fi

LATEST_VERSION=$(echo "$RESPONSE" | jq -r '.latest_version')
CHANGELOG=$(echo "$RESPONSE" | jq -r '.changelog // ""')

log "New version available: $LATEST_VERSION"
[ -n "$CHANGELOG" ] && log "Changelog: $CHANGELOG"

if [ "$CHECK_ONLY" = true ]; then
  echo "update_available=true"
  echo "latest_version=$LATEST_VERSION"
  echo "changelog=$CHANGELOG"
  exit 0
fi

# ─── Step 2: Get download info ───────────────────────────────────────────────

log "Fetching download info..."

mapfile -t AUTH < <(auth_header)
DOWNLOAD_INFO=$(curl -s --max-time 15 ${AUTH[@]+"${AUTH[@]}"} "$SERVER_URL/api/ota/nas/download/$DEVICE_ID" 2>/dev/null) || {
  log "ERROR: Cannot fetch download info"
  exit 1
}

TARGET_HASH=$(echo "$DOWNLOAD_INFO" | jq -r '.git_hash')
FRONTEND_URL=$(echo "$DOWNLOAD_INFO" | jq -r '.frontend_artifact_url // ""')
FRONTEND_CHECKSUM=$(echo "$DOWNLOAD_INFO" | jq -r '.frontend_checksum // ""')

if [ -z "$TARGET_HASH" ] || [ "$TARGET_HASH" = "null" ]; then
  log "ERROR: No target git hash in download info"
  exit 1
fi

log "Target: v$LATEST_VERSION (hash: $TARGET_HASH)"

# ─── Step 3: Backup ──────────────────────────────────────────────────────────

OLD_HASH=$(cd "$APP_DIR" && git rev-parse HEAD 2>/dev/null || echo "")
STATUS=""
ERROR=""

log "Backup: current hash=$OLD_HASH"

# ─── Step 4: Apply update ────────────────────────────────────────────────────

rollback() {
  log "Rolling back to $OLD_HASH..."
  cd "$APP_DIR"
  git checkout "$OLD_HASH" 2>/dev/null || true

  if [ "$DEPLOY_MODE" = "docker" ]; then
    docker compose up -d --build 2>/dev/null || true
  else
    cd backend
    source .venv/bin/activate 2>/dev/null || true
    pip install -r requirements.txt -q 2>/dev/null || true
    cd ..
    sudo systemctl restart protech-nas 2>/dev/null || true
    if [ -d "${WEB_DIR}.bak" ]; then
      sudo rm -rf "$WEB_DIR"
      sudo mv "${WEB_DIR}.bak" "$WEB_DIR"
    fi
  fi
}

# --- Git fetch + checkout ---
log "Pulling code..."
cd "$APP_DIR"

if ! git fetch origin main 2>&1; then
  ERROR="git fetch failed"
  STATUS="failed"
fi

if [ -z "$STATUS" ]; then
  if ! git checkout "$TARGET_HASH" 2>&1; then
    ERROR="git checkout $TARGET_HASH failed"
    STATUS="failed"
  fi
fi

# --- Deploy based on mode ---
if [ -z "$STATUS" ]; then
  if [ "$DEPLOY_MODE" = "docker" ]; then
    # Docker mode: rebuild containers
    log "Rebuilding Docker containers..."
    if ! docker compose up -d --build 2>&1; then
      ERROR="docker compose up failed"
      STATUS="failed"
    fi
  else
    # Systemd mode: pip install + frontend download + restart
    log "Installing backend dependencies..."
    cd "$APP_DIR/backend"
    source .venv/bin/activate

    if ! pip install -r requirements.txt -q 2>&1; then
      ERROR="pip install failed"
      STATUS="failed"
    fi
    cd "$APP_DIR"

    # Download frontend artifact
    if [ -z "$STATUS" ] && [ -n "$FRONTEND_URL" ] && [ "$FRONTEND_URL" != "null" ] && [ "$FRONTEND_URL" != "" ]; then
      log "Downloading frontend artifact..."
      TMPFILE=$(mktemp /tmp/frontend-XXXXXX.tar.gz)

      if ! curl -sf --max-time 120 "$SERVER_URL$FRONTEND_URL" -o "$TMPFILE" 2>/dev/null; then
        ERROR="frontend download failed"
        STATUS="failed"
        rm -f "$TMPFILE"
      fi

      # Verify checksum
      if [ -z "$STATUS" ] && [ -n "$FRONTEND_CHECKSUM" ] && [ "$FRONTEND_CHECKSUM" != "null" ]; then
        EXPECTED=$(echo "$FRONTEND_CHECKSUM" | sed 's/sha256://')
        ACTUAL=$(sha256sum "$TMPFILE" | awk '{print $1}')
        if [ "$EXPECTED" != "$ACTUAL" ]; then
          ERROR="frontend checksum mismatch (expected: $EXPECTED, got: $ACTUAL)"
          STATUS="failed"
          rm -f "$TMPFILE"
        fi
      fi

      # Deploy frontend
      if [ -z "$STATUS" ]; then
        # Backup existing
        if [ -d "$WEB_DIR" ]; then
          sudo cp -r "$WEB_DIR" "${WEB_DIR}.bak"
        fi
        sudo rm -rf "$WEB_DIR"
        sudo mkdir -p "$WEB_DIR"
        if ! sudo tar -xzf "$TMPFILE" -C "$WEB_DIR" --strip-components=1 2>&1; then
          ERROR="frontend extraction failed"
          STATUS="failed"
          # Restore backup
          sudo rm -rf "$WEB_DIR"
          sudo mv "${WEB_DIR}.bak" "$WEB_DIR" 2>/dev/null || true
        fi
        rm -f "$TMPFILE"
      fi
    fi

    # Restart service
    if [ -z "$STATUS" ]; then
      log "Restarting service..."
      if ! sudo systemctl restart protech-nas 2>&1; then
        ERROR="systemctl restart failed"
        STATUS="failed"
      fi
    fi
  fi
fi

# ─── Step 5: Health check ────────────────────────────────────────────────────

if [ -z "$STATUS" ]; then
  log "Waiting for service to start..."
  sleep 5

  HEALTH_OK=false
  for i in 1 2 3; do
    if curl -sf --max-time 5 http://localhost:8000/api/health > /dev/null 2>&1; then
      HEALTH_OK=true
      break
    fi
    sleep 2
  done

  if [ "$HEALTH_OK" = true ]; then
    STATUS="completed"
    # Update VERSION file
    echo "$LATEST_VERSION" > "$APP_DIR/VERSION"
    log "Health check passed. Update successful!"
  else
    ERROR="Health check failed after update"
    STATUS="failed"
  fi
fi

# ─── Step 6: Rollback if failed ──────────────────────────────────────────────

if [ "$STATUS" = "failed" ]; then
  log "ERROR: $ERROR"
  rollback
  STATUS="rolled_back"
  log "Rolled back to previous version."
fi

# Cleanup frontend backup
sudo rm -rf "${WEB_DIR}.bak" 2>/dev/null || true

# ─── Step 7: Report result ───────────────────────────────────────────────────

log "Reporting result: $STATUS"

REPORT_BODY=$(jq -n --argjson id "$DEVICE_ID" --arg from "$CURRENT_VERSION" --arg to "$LATEST_VERSION" \
  --arg hash "$TARGET_HASH" --arg status "$STATUS" --arg err "${ERROR:-}" \
  '{device_id: $id, from_version: $from, to_version: $to, to_git_hash: $hash, status: $status, error_message: $err}')
mapfile -t AUTH < <(auth_header)
curl -s --max-time 15 -X POST "$SERVER_URL/api/ota/nas/report" \
  -H "Content-Type: application/json" ${AUTH[@]+"${AUTH[@]}"} -d "$REPORT_BODY" > /dev/null 2>&1 || true

log "Update finished: $STATUS (v$CURRENT_VERSION → v$LATEST_VERSION)"

if [ "$STATUS" = "completed" ]; then
  exit 0
else
  exit 1
fi
