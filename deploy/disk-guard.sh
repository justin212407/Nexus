#!/usr/bin/env bash
# Disk-space guard for NEXUS Oracle Cloud VM (ADR 0011).
# Checks root (/) and data (/data) filesystem usage against a threshold and
# logs warnings or posts an optional webhook alert when exceeded.

set -euo pipefail

ENV_FILE="${NEXUS_ENV_FILE:-/opt/nexus/.env}"
if [ -r "$ENV_FILE" ]; then
    # Read only disk guard settings safely without executing arbitrary shell code.
    while IFS='=' read -r key value; do
        case "$key" in
            DISK_ALERT_THRESHOLD_PCT)
                DISK_ALERT_THRESHOLD_PCT="${DISK_ALERT_THRESHOLD_PCT:-$value}"
                ;;
            DISK_ALERT_WEBHOOK_URL)
                DISK_ALERT_WEBHOOK_URL="${DISK_ALERT_WEBHOOK_URL:-$value}"
                ;;
        esac
    done < <(grep -E '^(DISK_ALERT_THRESHOLD_PCT|DISK_ALERT_WEBHOOK_URL)=' "$ENV_FILE" || true)
fi

THRESHOLD="${DISK_ALERT_THRESHOLD_PCT:-80}"
WEBHOOK_URL="${DISK_ALERT_WEBHOOK_URL:-}"
TARGETS=("/")
if [ -d "/data" ]; then
    TARGETS+=("/data")
fi

HOST_NAME="$(hostname 2>/dev/null || echo unknown)"
ALERTS=()

for path in "${TARGETS[@]}"; do
    pct="$(df -P "$path" | awk 'NR==2 {gsub(/%/, "", $5); print $5}')"
    if [ -n "$pct" ] && [ "$pct" -ge "$THRESHOLD" ]; then
        ALERTS+=("${path}=${pct}%")
    fi
done

if [ "${#ALERTS[@]}" -gt 0 ]; then
    msg="NEXUS disk alert on ${HOST_NAME}: usage reached threshold ${THRESHOLD}% (${ALERTS[*]})"
    printf '[%s] WARNING: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$msg" >&2
    if command -v logger >/dev/null 2>&1; then
        logger -p daemon.warning -t nexus-disk-guard "$msg" || true
    fi
    if [ -n "$WEBHOOK_URL" ] && command -v curl >/dev/null 2>&1; then
        escaped_msg="${msg//\"/\\\"}"
        curl -fsS -m 10 -X POST \
            -H "Content-Type: application/json" \
            -d "{\"text\":\"${escaped_msg}\"}" \
            "$WEBHOOK_URL" >/dev/null 2>&1 || true
    fi
    exit 1
fi

printf '[%s] OK: disk usage below %s%% on %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$THRESHOLD" "${TARGETS[*]}"
