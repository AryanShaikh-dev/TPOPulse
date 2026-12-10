#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    *)
      echo "[$(date -u +%FT%TZ)] Unknown argument: $arg" >&2
      exit 2
      ;;
  esac
done

APP_DIR="${APP_DIR:-/opt/tpo-monitor}"
APP_URL="${APP_URL:-http://127.0.0.1:8000}"
IMDS_URL="${IMDS_URL:-http://169.254.169.254/metadata/instance/compute/resourceId?api-version=2021-02-01&format=text}"
TELEGRAM_API_BASE="${TELEGRAM_API_BASE:-https://api.telegram.org}"
DOCKER_CMD="${DOCKER_CMD:-docker}"
AZ_CMD="${AZ_CMD:-az}"
OUTBOX_WAIT_SECONDS="${OUTBOX_WAIT_SECONDS:-180}"
OUTBOX_POLL_INTERVAL="${OUTBOX_POLL_INTERVAL:-5}"
SHUTDOWN_MESSAGE="${SHUTDOWN_MESSAGE:-VM going offline until 07:00. Send /login after it starts.}"

log() {
  echo "[$(date -u +%FT%TZ)] $*"
}

load_env() {
  local env_file="$APP_DIR/.env"
  if [[ -f "$env_file" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$env_file"
    set +a
  fi
  if [[ -z "${ADMIN_API_KEY:-}" && -f "$APP_DIR/secrets/admin_key" ]]; then
    ADMIN_API_KEY="$(tr -d '\r\n' < "$APP_DIR/secrets/admin_key")"
  fi
}

send_telegram() {
  local text="$1"
  if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    log "WARN: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set; skipping Telegram alert."
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log "[DRY-RUN] Would send Telegram message: $text"
    return 0
  fi
  curl -fsS --max-time 15 -X POST \
    "${TELEGRAM_API_BASE}/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -H "Content-Type: application/json" \
    -d "{\"chat_id\":\"${TELEGRAM_CHAT_ID}\",\"text\":\"${text}\"}" >/dev/null || {
      log "WARN: Failed to send Telegram message."
    }
}

load_env

if [[ -z "${ADMIN_API_KEY:-}" ]]; then
  log "ERROR: ADMIN_API_KEY is required." >&2
  exit 1
fi

log "Starting nightly shutdown sequence (dry_run=${DRY_RUN})..."

# 1. Pause scheduler via app admin endpoint
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "[DRY-RUN] Would POST ${APP_URL}/admin/pause"
else
  log "Pausing scheduler via ${APP_URL}/admin/pause..."
  curl -fsS --max-time 10 -X POST "${APP_URL}/admin/pause" \
    -H "X-Admin-Key: ${ADMIN_API_KEY}" >/dev/null
fi

# 2. Wait until Telegram outbox is empty (max 3 minutes)
log "Waiting for Telegram outbox to drain (timeout=${OUTBOX_WAIT_SECONDS}s)..."
deadline=$(( $(date +%s) + OUTBOX_WAIT_SECONDS ))
outbox_empty=0
while true; do
  status_json="$(curl -fsS --max-time 10 "${APP_URL}/admin/outbox-status" \
    -H "X-Admin-Key: ${ADMIN_API_KEY}" || echo "")"
  if [[ "$status_json" == *'"empty":true'* || "$status_json" == *'"empty": true'* ]]; then
    outbox_empty=1
    break
  fi
  if [[ $(date +%s) -ge $deadline ]]; then
    break
  fi
  sleep "$OUTBOX_POLL_INTERVAL"
done

if [[ "$outbox_empty" -ne 1 ]]; then
  log "ERROR: Telegram outbox did not drain within ${OUTBOX_WAIT_SECONDS}s. Aborting shutdown." >&2
  send_telegram "⚠️ Nightly shutdown aborted: Telegram outbox did not drain within 3 minutes. Leaving app running."
  exit 1
fi
log "Telegram outbox is empty."

# 3. Notify user that VM is going offline
send_telegram "$SHUTDOWN_MESSAGE"

# 4. Stop Docker Compose services
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "[DRY-RUN] Would run: ${DOCKER_CMD} compose -f ${APP_DIR}/docker-compose.yml stop"
else
  log "Stopping Docker Compose services..."
  "$DOCKER_CMD" compose -f "${APP_DIR}/docker-compose.yml" stop
fi

# 5. Deallocate VM via Azure Managed Identity + IMDS
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "[DRY-RUN] Would fetch VM resource ID from IMDS and run: ${AZ_CMD} vm deallocate --ids <imds-id> --no-wait"
  log "Dry-run completed successfully."
  exit 0
fi

deallocate_vm() {
  local vm_id
  vm_id="$(curl -fsS --max-time 10 -H "Metadata:true" "$IMDS_URL")"
  if [[ -z "$vm_id" ]]; then
    log "ERROR: Empty VM resource ID from IMDS." >&2
    return 1
  fi
  log "Signing in with Azure managed identity..."
  "$AZ_CMD" login --identity --only-show-errors >/dev/null
  log "Deallocating VM (${vm_id})..."
  "$AZ_CMD" vm deallocate --ids "$vm_id" --no-wait --only-show-errors
}

if ! deallocate_vm; then
  log "ERROR: Azure VM deallocate failed! Restarting app and sending alert." >&2
  "$DOCKER_CMD" compose -f "${APP_DIR}/docker-compose.yml" up -d || true
  send_telegram "❌ Nightly shutdown failed during az vm deallocate. App has been left running."
  exit 1
fi

log "Deallocate request accepted. Nightly shutdown complete."

