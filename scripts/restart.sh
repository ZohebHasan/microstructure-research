#!/usr/bin/env bash
# Idempotent restart for the trading server. Stops, starts, health-checks.
# Run from anywhere — does not depend on cwd.
set -euo pipefail

SERVICE="trading-server"
HEALTH_URL="http://localhost:8000/api/system/status"
TIMEOUT=30

log() { echo "[$(date '+%H:%M:%S')] $1"; }

log "Restarting $SERVICE …"
sudo systemctl restart "$SERVICE"

log "Waiting for HTTP 200 from $HEALTH_URL (up to ${TIMEOUT}s)…"
deadline=$(( $(date +%s) + TIMEOUT ))
while [ $(date +%s) -lt $deadline ]; do
    if curl -sf -m 3 "$HEALTH_URL" > /dev/null 2>&1; then
        log "✓ Service responding"
        # Print a short status summary so the operator sees the state.
        body=$(curl -s -m 5 "$HEALTH_URL")
        echo
        echo "── status snapshot ───────────────────────────"
        echo "$body" | python3 -c '
import sys, json
d = json.load(sys.stdin)
keys = ["ibkr_connected", "ibkr_ping_ms", "stock_stream_status",
        "l2_healthy", "l2_last_update_ago_s", "tsla_mid", "server_uptime_s",
        "in_entry_window"]
for k in keys:
    print("  %s: %s" % (k, d.get(k)))
m = d.get("model001", {})
for k in ("session_started", "paper_bp", "models_loaded"):
    print("  model001.%s: %s" % (k, m.get(k)))
'
        echo "──────────────────────────────────────────────"
        exit 0
    fi
    sleep 1
done

log "✗ Service did not become healthy in ${TIMEOUT}s"
log "Recent log:"
tail -30 /home/ubuntu/mostafaHasan/project003/runtime/app.log 2>/dev/null || true
exit 1
