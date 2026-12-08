#!/bin/bash
# Orlint Verification Engine -- lightweight resource monitor.
# Cron'd every 15 min. One JSON line per run (matches the project's own
# structured-logging convention, windows/logging_config.py) -- no
# Prometheus/Grafana stack for a single-user internal API, per this
# project's own "no unnecessary infrastructure" principle.
set -euo pipefail

TS=$(date -Iseconds)
MEM_TOTAL_KB=$(awk '/MemTotal/{print $2}' /proc/meminfo)
MEM_AVAIL_KB=$(awk '/MemAvailable/{print $2}' /proc/meminfo)
MEM_USED_PCT=$(awk -v t="$MEM_TOTAL_KB" -v a="$MEM_AVAIL_KB" 'BEGIN{printf "%.1f", (t-a)/t*100}')
SWAP_USED_KB=$(awk '/SwapTotal/{t=$2} /SwapFree/{f=$2} END{print t-f}' /proc/meminfo)
DISK_PCT=$(df -h / | awk 'NR==2{print $5}' | tr -d '%')
LOAD1=$(awk '{print $1}' /proc/loadavg)

CONTAINERS=$(docker ps -a --format '{{.Names}}' | while read -r name; do
  status=$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null || echo "unknown")
  health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null || echo "unknown")
  printf "{\"name\":\"%s\",\"status\":\"%s\",\"health\":\"%s\"}
" "$name" "$status" "$health"
done | paste -sd, -)

echo "{\"timestamp\":\"$TS\",\"mem_used_pct\":$MEM_USED_PCT,\"swap_used_kb\":$SWAP_USED_KB,\"disk_used_pct\":$DISK_PCT,\"load1\":$LOAD1,\"containers\":[$CONTAINERS]}" >> ~/logs/monitor.log

# Cheap threshold alerting -- no push notification configured (no webhook/
# email relay set up), so this writes a real, checkable log line rather
# than silently doing nothing OR inventing a notification channel that
# doesn't actually exist yet.
UNHEALTHY=$(echo "[$CONTAINERS]" | grep -o '"health":"unhealthy"' | wc -l)
if [ "$DISK_PCT" -ge 85 ] || [ "$UNHEALTHY" -gt 0 ]; then
  echo "{\"timestamp\":\"$TS\",\"alert\":true,\"disk_used_pct\":$DISK_PCT,\"unhealthy_containers\":$UNHEALTHY}" >> ~/logs/alerts.log
fi
