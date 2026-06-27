#!/usr/bin/env bash
# Swap the IBKR Gateway Docker container between paper and live mode.
#
# Usage:
#   ./swap_ibgateway.sh paper
#   ./swap_ibgateway.sh live
#
# Reads TWS_USERID + TWS_PASSWORD from /home/ubuntu/.trading-env so the
# credentials are not duplicated on the command line. Stops + removes the
# existing `ibgateway` container (if any), starts a new one with the right
# TRADING_MODE, and blocks until the API port is accepting connections.
#
# Exit codes:
#   0 — gateway is up on the requested port
#   1 — bad usage
#   2 — env file missing or unreadable
#   3 — docker swap failed
#   4 — gateway never came up within the timeout
set -euo pipefail

MODE="${1:-}"
case "$MODE" in
  paper)  PORT=4002 ;;
  live)   PORT=4001 ;;
  *)      echo "usage: $0 paper|live" >&2; exit 1 ;;
esac

ENV_FILE="${TRADING_ENV_FILE:-/home/ubuntu/.trading-env}"
if [[ ! -r "$ENV_FILE" ]]; then
  echo "swap_ibgateway: env file not readable: $ENV_FILE" >&2
  exit 2
fi
# shellcheck disable=SC1090
set -a; source "$ENV_FILE"; set +a
if [[ -z "${TWS_USERID:-}" || -z "${TWS_PASSWORD:-}" ]]; then
  echo "swap_ibgateway: TWS_USERID / TWS_PASSWORD missing in $ENV_FILE" >&2
  exit 2
fi

ts() { date '+%Y-%m-%d %H:%M:%S'; }
log() { echo "[$(ts)] swap_ibgateway[$MODE]: $*"; }

# Short-circuit: already on the right port AND a container is running.
if sudo docker ps --format '{{.Names}}' | grep -q '^ibgateway$'; then
  CURRENT=$(sudo docker inspect -f \
    '{{range .Config.Env}}{{println .}}{{end}}' ibgateway 2>/dev/null \
    | awk -F= '$1=="TRADING_MODE"{print $2}')
  if [[ "$CURRENT" == "$MODE" ]] && nc -z localhost "$PORT" 2>/dev/null; then
    log "already in $MODE on port $PORT — nothing to do"
    exit 0
  fi
  log "tearing down current ibgateway (TRADING_MODE=$CURRENT)"
  sudo docker stop ibgateway >/dev/null 2>&1 || true
  sudo docker rm ibgateway   >/dev/null 2>&1 || true
fi

# Clear stale Xvfb / X locks left behind by older containers.
sudo pkill -f Xvfb 2>/dev/null || true
sudo rm -f /tmp/.X1-lock /tmp/.X11-unix/X1 2>/dev/null || true

log "starting ibgateway with TRADING_MODE=$MODE"
# IBC daily-restart settings:
#   AUTO_RESTART_TIME=02:30 AM   → IBC restarts itself every day at 2:30 AM ET,
#                                  no 2FA prompt as long as the weekly token
#                                  is still valid (re-issued every Sunday at
#                                  1:00 AM ET).
#   TIME_ZONE=America/New_York   → ensures AUTO_RESTART_TIME is interpreted
#                                  as ET, not the container's default UTC.
#   TWOFA_TIMEOUT_ACTION=exit    → if the weekly 2FA prompt times out, IBC
#                                  exits (no more push spam). Operator must
#                                  manually click Reconnect the next morning.
#   RELOGIN_AFTER_TWOFA_TIMEOUT=no → don't auto-relogin after a timeout.
#                                  The combination of these two settings
#                                  guarantees ONE push per gateway boot.
if ! sudo docker run -d \
    --name ibgateway \
    --restart unless-stopped \
    --network host \
    -v ibgw_jts:/home/ibgateway/Jts \
    -e TWS_USERID="$TWS_USERID" \
    -e TWS_PASSWORD="$TWS_PASSWORD" \
    -e TRADING_MODE="$MODE" \
    -e TWS_ACCEPT_INCOMING=accept \
    -e READ_ONLY_API=no \
    -e TIME_ZONE=America/New_York \
    -e AUTO_RESTART_TIME="02:30 AM" \
    -e TWOFA_TIMEOUT_ACTION=exit \
    -e RELOGIN_AFTER_TWOFA_TIMEOUT=no \
    ghcr.io/gnzsnz/ib-gateway:latest >/dev/null; then
  log "docker run failed"
  exit 3
fi

# Wait for the API socket to come up. IBC takes ~25–60s after `docker run`
# to log in and open the port. We poll once per second up to 120s — that's
# the same envelope `start_trading.sh` already tolerates.
log "waiting for port $PORT (up to 120s)..."
for i in $(seq 1 120); do
  if nc -z localhost "$PORT" 2>/dev/null; then
    log "ready on port $PORT after ${i}s"
    exit 0
  fi
  sleep 1
done

log "TIMEOUT — port $PORT never opened"
sudo docker logs --tail 80 ibgateway 2>&1 | sed 's/^/[ibgw] /' >&2 || true
exit 4
