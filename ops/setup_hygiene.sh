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
JOURNALD_DIR="/etc/systemd/journald.conf.d"
JOURNALD_CONF="${JOURNALD_DIR}/tpo-pulse.conf"
SYSTEMD_DIR="/etc/systemd/system"

log() {
  echo "[$(date -u +%FT%TZ)] $*"
}

run_cmd() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[DRY-RUN] $*"
  else
    "$@"
  fi
}

log "Configuring journald SystemMaxUse=200M..."
if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[DRY-RUN] Write ${JOURNALD_CONF} with SystemMaxUse=200M"
else
  sudo mkdir -p "$JOURNALD_DIR"
  printf "[Journal]\nSystemMaxUse=200M\n" | sudo tee "$JOURNALD_CONF" >/dev/null
  sudo systemctl restart systemd-journald
fi

log "Installing systemd units from ${APP_DIR}/ops/systemd/..."
for unit in \
  tpo-nightly-shutdown.service \
  tpo-nightly-shutdown.timer \
  tpo-docker-prune.service \
  tpo-docker-prune.timer; do
  run_cmd sudo cp "${APP_DIR}/ops/systemd/${unit}" "${SYSTEMD_DIR}/${unit}"
done

run_cmd sudo systemctl daemon-reload
run_cmd sudo systemctl enable --now tpo-nightly-shutdown.timer
run_cmd sudo systemctl enable --now tpo-docker-prune.timer

log "Log and disk hygiene setup complete."
