#!/bin/bash
# Trading server startup — Docker IB Gateway + Python app
# Called by systemd (trading-server.service)
#
# Picks the IBKR Gateway TRADING_MODE from project003/runtime/mode_state.json
# (paper unless the operator has previously toggled to cash via the UI). The
# /api/system/mode endpoint persists `manual_live` to that file, so reboots
# come back up in whichever mode the operator last selected.
set -e

LOG_DIR="/home/ubuntu/mostafaHasan/project003/runtime"
APP_LOG="$LOG_DIR/app.log"
MODE_FILE="$LOG_DIR/mode_state.json"
SWAP_SCRIPT="/home/ubuntu/mostafaHasan/scripts/swap_ibgateway.sh"
mkdir -p "$LOG_DIR"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"; }

log "Starting trading server..."

# ── Resolve desired mode from persisted state ──
# F-CFG-003: default = PAPER. The previous default ("live unless mode_state
# explicitly says false") was a footgun: a deleted, truncated, or
# half-written mode_state.json would silently boot a real-money session.
# Paper-safe default means an operator must explicitly opt INTO live by
# writing `"manual_live": true` to mode_state.json (which the UI mode
# toggle does atomically). If the file is missing or unparsable, paper.
DESIRED_MODE="paper"
DESIRED_PORT=4002
if [[ -r "$MODE_FILE" ]]; then
    # Parse with python so we fail-closed on malformed JSON (grep would
    # silently match a partial write that happens to contain the string).
    if python3 -c "import json,sys; d=json.load(open('$MODE_FILE')); sys.exit(0 if d.get('manual_live') is True else 1)" 2>/dev/null; then
        DESIRED_MODE="live"
        DESIRED_PORT=4001
    fi
fi
log "Persisted mode: $DESIRED_MODE (port $DESIRED_PORT)"

# ── Bring up the IBKR Gateway in the desired mode ──
# We always go through swap_ibgateway.sh: it short-circuits if the existing
# container is already in the right mode, and tears down + relaunches if
# not. That keeps boot symmetric with the runtime mode-toggle path.
if [[ -x "$SWAP_SCRIPT" ]]; then
    log "Invoking swap_ibgateway.sh $DESIRED_MODE"
    if ! "$SWAP_SCRIPT" "$DESIRED_MODE"; then
        log "WARNING: swap_ibgateway.sh failed — starting app anyway, it will retry IBKR connection"
    fi
else
    # Legacy fallback if the swap script is missing (older deploys).
    log "swap_ibgateway.sh not found — using legacy paper-only docker run"
    if ! sudo docker ps --format "{{.Names}}" | grep -q "^ibgateway$"; then
        sudo docker start ibgateway 2>/dev/null || \
        sudo docker run -d --name ibgateway --network host \
            --restart unless-stopped \
            -e TWS_USERID="${TWS_USERID}" \
            -e TWS_PASSWORD="${TWS_PASSWORD}" \
            -e TRADING_MODE=paper \
            -e TWS_ACCEPT_INCOMING=accept \
            -e READ_ONLY_API=no \
            -e TIME_ZONE=America/New_York \
            -e AUTO_RESTART_TIME="02:30 AM" \
            -e TWOFA_TIMEOUT_ACTION=exit \
            -e RELOGIN_AFTER_TWOFA_TIMEOUT=no \
            ghcr.io/gnzsnz/ib-gateway:latest
    fi
    log "Waiting for IB Gateway API on port 4002..."
    for i in $(seq 1 60); do
        if nc -z localhost 4002 2>/dev/null; then break; fi
        sleep 2
    done
fi

# ── Kill any orphaned app instances (nohup leftovers from old watchdog) ──
pkill -f "uvicorn project003" 2>/dev/null && sleep 2 || true

# ── Start the trading app ──
log "Starting trading app..."
cd ~/mostafaHasan
source venv/bin/activate

# ── Boot gate: confirm the gateway's API is actually RESPONSIVE ──
# `nc -z` above only proves the TCP port is open — the gateway can have
# the port open while its API isn't yet servicing requests (fresh boot
# still logging in) or is wedged. Probe with a real connect on a
# throwaway clientId (999 — never used by trading=1/101/201 or
# stream=10/110/210). BOUNDED: if it doesn't come up in ~90s we start
# the app anyway — the app self-heals (L2 + trading client both retry)
# and /readyz reports the truth — but we log LOUDLY so the operator
# sees a degraded gateway at boot instead of silently limping.
log "Probing IB Gateway API readiness on port ${DESIRED_PORT}..."
api_ready=0
for i in $(seq 1 18); do
    if python3 -c "
import sys
from ib_insync import IB
ib = IB()
try:
    ib.connect('127.0.0.1', ${DESIRED_PORT}, clientId=999, timeout=8)
    ib.disconnect()
    sys.exit(0)
except Exception:
    sys.exit(1)
" 2>/dev/null; then
        api_ready=1
        break
    fi
    sleep 5
done
if [ "$api_ready" = "1" ]; then
    log "IB Gateway API is responsive — proceeding."
else
    log "WARNING: IB Gateway API NOT responsive after ~90s — starting the app anyway (it self-heals; /readyz reflects connection health). Investigate the gateway."
fi

# Rotate log if > 50MB
if [ -f "$APP_LOG" ] && [ $(stat -c%s "$APP_LOG" 2>/dev/null || echo 0) -gt 52428800 ]; then
    mv "$APP_LOG" "$APP_LOG.prev"
fi

# exec with stdout/stderr to both journalctl AND app.log
exec python3 -u -m uvicorn project003.app:app --host 0.0.0.0 --port 8000 2>&1 | tee -a "$APP_LOG"
