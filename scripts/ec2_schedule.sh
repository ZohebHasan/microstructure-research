#!/usr/bin/env bash
# Start/stop the trading EC2 instance on a market-hours schedule.
# Designed to run from launchd on the local Mac so the EC2 instance
# only bills compute time during market hours.
#
# Schedule (US/Eastern, weekdays only):
#   08:00 ET  → start instance (gives 1h 45min for IB Gateway warmup)
#   16:30 ET  → stop instance (30min after market close, after EOD logging)
#
# Reduces ~720 hr/mo billable to ~210 hr/mo (~70% savings).
set -euo pipefail

INSTANCE_ID="i-0fe942cc675acd0af"
REGION="us-east-1"
ACTION="${1:-}"
LOG="$HOME/.ec2_schedule.log"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"; }

if [ "$ACTION" != "start" ] && [ "$ACTION" != "stop" ]; then
    echo "Usage: $0 {start|stop}"
    exit 2
fi

# Skip on weekends (cron schedule does this too, but defense in depth)
DOW=$(date +%u)  # 1=Mon..7=Sun
if [ "$DOW" -ge 6 ]; then
    log "Skipping ($DOW=weekend)"
    exit 0
fi

# Skip federal holidays — quick lookup, not exhaustive
TODAY=$(date +%Y-%m-%d)
HOLIDAYS=(
  "2026-01-01" "2026-01-19" "2026-02-16" "2026-04-03" "2026-05-25"
  "2026-06-19" "2026-07-03" "2026-09-07" "2026-11-26" "2026-12-25"
  "2027-01-01" "2027-01-18" "2027-02-15" "2027-03-26" "2027-05-31"
  "2027-06-18" "2027-07-05" "2027-09-06" "2027-11-25" "2027-12-24"
)
for h in "${HOLIDAYS[@]}"; do
    if [ "$TODAY" = "$h" ]; then
        log "Skipping ($h is a market holiday)"
        exit 0
    fi
done

# Current state
STATE=$(aws ec2 describe-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
        --query 'Reservations[0].Instances[0].State.Name' --output text 2>/dev/null || echo "unknown")

log "Action: $ACTION  Current state: $STATE"

case "$ACTION" in
  start)
    if [ "$STATE" = "running" ]; then
        log "Already running — no-op"
        exit 0
    fi
    aws ec2 start-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
        --query 'StartingInstances[0].CurrentState.Name' --output text >> "$LOG" 2>&1
    log "Start requested"
    ;;
  stop)
    if [ "$STATE" = "stopped" ]; then
        log "Already stopped — no-op"
        exit 0
    fi
    aws ec2 stop-instances --region "$REGION" --instance-ids "$INSTANCE_ID" \
        --query 'StoppingInstances[0].CurrentState.Name' --output text >> "$LOG" 2>&1
    log "Stop requested"
    ;;
esac
