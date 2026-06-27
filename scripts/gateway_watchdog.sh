#!/bin/bash
# IB Gateway + Trading App health watchdog (v2 — real session check).
#
# RULES:
#   1. NEVER bounce IB Gateway during market hours (9:25 AM - 4:05 PM ET)
#      — a restart kills L2 subscriptions and nukes the model's ring buffer.
#   2. Health = the Python helper `check_ibkr_session.py` running an actual
#      ib_insync round-trip (connect → accountSummary → disconnect). Listening
#      ports alone are NOT trusted: a dead IBC session still listens.
#   3. Read the desired mode from project003/runtime/mode_state.json so we
#      bring the gateway up in whichever mode the operator last chose via
#      the UI toggle. Defaults to paper on any read error.
#   4. If unhealthy outside market hours, run the swap script to fully tear
#      down + relaunch the container in the desired mode (handles "process
#      alive but session dead" correctly).
#   5. Log everything to /var/log/trading-watchdog.log

set -uo pipefail

LOG="/var/log/trading-watchdog.log"
ROOT="/home/ubuntu/mostafaHasan"
MODE_FILE="$ROOT/project003/runtime/mode_state.json"
SWAP_SCRIPT="$ROOT/scripts/swap_ibgateway.sh"
CHECK_SCRIPT="$ROOT/scripts/check_ibkr_session.py"
VENV_PY="$ROOT/venv/bin/python3"

ET_NOW=$(TZ=America/New_York date '+%H%M')
ET_DOW=$(TZ=America/New_York date '+%u')   # 1=Mon, 7=Sun

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"; }

# ── Market hours = weekday 9:25 AM – 4:05 PM ET ──
is_market_hours() {
    [[ "$ET_DOW" -ge 6 ]] && return 1
    [[ "$ET_NOW" -ge "0925" && "$ET_NOW" -le "1605" ]] && return 0
    return 1
}

# ── Resolve the persisted mode (paper|live) ──
desired_mode() {
    if [[ -r "$MODE_FILE" ]] && grep -q '"manual_live"\s*:\s*true' "$MODE_FILE" 2>/dev/null; then
        echo "live"
    else
        echo "paper"
    fi
}

# ── Real session check via ib_insync (exit 0 = healthy) ──
session_healthy() {
    if [[ ! -x "$VENV_PY" ]] || [[ ! -r "$CHECK_SCRIPT" ]]; then
        # Helper missing — fall back to the legacy port check so the
        # watchdog still does something on under-deployed boxes.
        local mode="$1"
        local port=4002
        [[ "$mode" == "live" ]] && port=4001
        nc -z localhost "$port" 2>/dev/null
        return $?
    fi
    "$VENV_PY" "$CHECK_SCRIPT" "$1" >/dev/null 2>&1
}

# ── Trading app process check ──
app_running() {
    pgrep -f "uvicorn project003" > /dev/null 2>&1
}

MODE="$(desired_mode)"
log "tick (desired_mode=$MODE, et_now=$ET_NOW, dow=$ET_DOW)"

# ── Gateway health ──
if session_healthy "$MODE"; then
    log "OK: gateway session healthy ($MODE)"
else
    if is_market_hours; then
        log "WARN: gateway session unhealthy DURING MARKET HOURS — NOT restarting (would kill L2 buffers). Operator intervention required."
    else
        log "Gateway session unhealthy ($MODE) outside market hours — running swap_ibgateway.sh $MODE to relaunch container"
        if [[ -x "$SWAP_SCRIPT" ]]; then
            "$SWAP_SCRIPT" "$MODE" >> "$LOG" 2>&1
        else
            log "ERROR: $SWAP_SCRIPT not found or not executable"
        fi
        # Re-check after the swap so the log line tells the truth.
        sleep 5
        if session_healthy "$MODE"; then
            log "Gateway recovered after swap ($MODE)"
        else
            log "ERROR: Gateway still unhealthy after swap ($MODE) — likely needs manual 2FA reauth (weekly token rotation hits Sun 1:00 AM ET)"
        fi
    fi
fi

# ── App health ──
if app_running; then
    log "OK: trading app running"
else
    if session_healthy "$MODE"; then
        # Operator kill-switch: if /home/ubuntu/.trading-neutralized exists,
        # refuse to start trading-server. Set by the audit fixer when the
        # system is intentionally down for a code-fix freeze. Remove the
        # file to allow auto-recovery again. See AUDIT.md (2026-05-13).
        if [ -f /home/ubuntu/.trading-neutralized ]; then
            log "NEUTRALIZED: refusing to start trading-server (.trading-neutralized exists)"
        else
            log "Trading app not running but gateway is healthy — starting via systemd"
            sudo systemctl start trading-server 2>/dev/null
            sleep 5
            app_running && log "Trading app started" || log "ERROR: Trading app failed to start"
        fi
    else
        log "Trading app not running AND gateway unhealthy — skipping app start (gateway must come up first)"
    fi
fi
