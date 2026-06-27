#!/usr/bin/env bash
# DISABLED 2026-05-09 — kept on disk for future restore.
# Was self-stopping the instance on weekends/holidays. To re-enable,
# delete this header and remove the early exit.
exit 0

# === ORIGINAL SCRIPT BELOW (commented) ===
# # Run at instance boot. If today is a NYSE holiday or weekend, immediately
# # stop the instance to avoid wasting compute on a non-trading day.
# #
# # Uses the IMDSv2 metadata endpoint to discover own instance-id and the
# # IAM role TradingServerSelfStopRole (scoped to ec2:StopInstances) to
# # self-terminate.
# set -euo pipefail
# 
# LOG="/home/ubuntu/mostafaHasan/project003/runtime/holiday_check.log"
# mkdir -p "$(dirname "$LOG")"
# log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG"; }
# 
# # Get today's date in ET (instance is on UTC; convert)
# TODAY_ET=$(TZ=America/New_York date +%Y-%m-%d)
# DOW_ET=$(TZ=America/New_York date +%u)  # 1=Mon..7=Sun
# 
# log "boot check  today_et=$TODAY_ET  dow_et=$DOW_ET"
# 
# # Hardcoded NYSE holidays through 2027
# HOLIDAYS=(
#     "2026-01-01" "2026-01-19" "2026-02-16" "2026-04-03" "2026-05-25"
#     "2026-06-19" "2026-07-03" "2026-09-07" "2026-11-26" "2026-12-25"
#     "2027-01-01" "2027-01-18" "2027-02-15" "2027-03-26" "2027-05-31"
#     "2027-06-18" "2027-07-05" "2027-09-06" "2027-11-25" "2027-12-24"
# )
# 
# is_holiday=false
# if [ "$DOW_ET" -ge 6 ]; then
#     log "weekend ($DOW_ET) — flagging non-trading"
#     is_holiday=true
# else
#     for h in "${HOLIDAYS[@]}"; do
#         if [ "$TODAY_ET" = "$h" ]; then
#             log "$TODAY_ET is a NYSE holiday — flagging non-trading"
#             is_holiday=true
#             break
#         fi
#     done
# fi
# 
# if [ "$is_holiday" = "false" ]; then
#     log "trading day — no self-stop"
#     exit 0
# fi
# 
# # Discover own instance-id via IMDSv2
# TOKEN=$(curl -sf -X PUT 'http://169.254.169.254/latest/api/token' \
#         -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' 2>/dev/null || echo "")
# INSTANCE_ID=$(curl -sf -H "X-aws-ec2-metadata-token: $TOKEN" \
#               'http://169.254.169.254/latest/meta-data/instance-id' 2>/dev/null || echo "")
# 
# if [ -z "$INSTANCE_ID" ]; then
#     log "could not get instance id from IMDS — aborting self-stop"
#     exit 1
# fi
# 
# log "self-stopping $INSTANCE_ID"
# aws ec2 stop-instances --instance-ids "$INSTANCE_ID" --region us-east-1 \
#     --query 'StoppingInstances[0].CurrentState.Name' --output text >> "$LOG" 2>&1 || \
#     { log "stop-instances call FAILED"; exit 1; }
# log "stop request submitted; instance will halt shortly"
