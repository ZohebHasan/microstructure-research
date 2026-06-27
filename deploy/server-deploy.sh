#!/bin/bash
# Deploy latest code to the trading server.
#
# F-CFG-002: refuses to deploy inside the trading window (09:25-16:05 ET)
# unless `--force` is passed. A `systemctl restart` mid-trade SIGKILLs the
# python process and can leave broker orders live with no in-process
# tracker. Pre-9:25 and post-16:05 deploys are safe.
IP="${EC2_IP}"
KEY="${SSH_KEY:-$HOME/.ssh/your-key.pem}"
REPO="$HOME/mostafaHasan"

# Market-hours guard ---------------------------------------------------
if [[ "$1" != "--force" ]]; then
    in_window=$(TZ=America/New_York python3 -c "
import datetime as dt
n = dt.datetime.now()
wd = n.weekday()
h, m = n.hour, n.minute
mins = h * 60 + m
print(1 if (wd < 5 and 9*60+25 <= mins < 16*60+5) else 0)
")
    if [[ "$in_window" == "1" ]]; then
        echo "REFUSING DEPLOY: market hours (09:25–16:05 ET, weekdays)."
        echo "  Use --force to override (will SIGKILL uvicorn mid-trade)."
        echo "  Confirm IBKR is flat first; current positions:"
        ssh -i "$KEY" ubuntu@$IP \
            "sqlite3 ~/mostafaHasan/project003/runtime/accounting_live.db 'SELECT broker, osi_symbol, owner, qty FROM positions WHERE closed_at IS NULL;' 2>&1 || echo '  (registry query failed)'"
        exit 1
    fi
fi

# Pre-deploy snapshot of all SQLite databases ------------------------
SNAP_TAG=$(date -u +%Y%m%d_%H%M%S)
echo "Snapshotting DBs on server (tag=$SNAP_TAG)…"
ssh -i "$KEY" ubuntu@$IP "
mkdir -p ~/mostafaHasan/backups/pre-deploy-$SNAP_TAG
for db in ~/mostafaHasan/project003/runtime/*.db; do
    [ -f \"\$db\" ] || continue
    cp -a \"\$db\" ~/mostafaHasan/backups/pre-deploy-$SNAP_TAG/ 2>/dev/null || true
done
echo \"snapshot complete: \$(ls ~/mostafaHasan/backups/pre-deploy-$SNAP_TAG/ | wc -l) files\"
"

echo "Deploying latest code to trading server..."
rsync -az --no-links --delete \
  --exclude='.git' --exclude='__pycache__' --exclude='.claude' \
  --exclude='tools/research_data' --exclude='*.pkl' \
  --exclude='.env' --exclude='node_modules' --exclude='data/*.csv' \
  --exclude='runtime/' \
  -e "ssh -i $KEY" \
  $REPO/project003/ ubuntu@$IP:~/mostafaHasan/project003/

# Helper scripts (swap_ibgateway.sh etc.) — start_trading.sh + the runtime
# mode toggle both reach into ~/mostafaHasan/scripts/, so they ship together.
echo "Syncing scripts/ ..."
rsync -az --no-links \
  --exclude='__pycache__' \
  -e "ssh -i $KEY" \
  $REPO/scripts/ ubuntu@$IP:~/mostafaHasan/scripts/

# Push the systemd entry-point script to its canonical path. We keep the
# source-of-truth in deploy/ so it's tracked in git; on the server it must
# live at /home/ubuntu/start_trading.sh because that's what the systemd
# unit's ExecStart points to.
echo "Updating /home/ubuntu/start_trading.sh ..."
scp -i $KEY $REPO/deploy/start_trading.sh ubuntu@$IP:/home/ubuntu/start_trading.sh
ssh -i $KEY ubuntu@$IP "chmod +x /home/ubuntu/start_trading.sh"

# Install the crontab from deploy/crontab. Replaces whatever was there;
# the source-of-truth is the file in git.
echo "Installing crontab ..."
scp -i $KEY $REPO/deploy/crontab ubuntu@$IP:/tmp/trading-crontab
ssh -i $KEY ubuntu@$IP "crontab /tmp/trading-crontab && rm /tmp/trading-crontab"

# Retire the legacy /home/ubuntu/gateway_watchdog.sh — superseded by
# scripts/gateway_watchdog.sh (now path-corrected in the crontab).
ssh -i $KEY ubuntu@$IP "[ -f /home/ubuntu/gateway_watchdog.sh ] && mv /home/ubuntu/gateway_watchdog.sh /home/ubuntu/gateway_watchdog.sh.retired || true"

# ── Deploy cooldown: don't stack rapid restarts ──────────────────────
# Each `systemctl restart` abruptly drops the IBKR gateway connections,
# and the gateway is slow to release them (it can hold a stale clientId
# for minutes). Stacking restarts within a few minutes wedges the
# gateway — on 2026-05-14 ~10 restarts in one day left it unresponsive
# for hours. If the service was (re)started very recently, wait out a
# cooldown first. `--force` skips it (same flag as the market-hours
# guard — "I know the gateway is healthy").
COOLDOWN_S=180
uptime_s=$(ssh -i "$KEY" ubuntu@$IP '
  ts=$(systemctl show trading-server -p ActiveEnterTimestamp --value 2>/dev/null)
  if [ -n "$ts" ]; then echo $(( $(date +%s) - $(date -d "$ts" +%s) )); else echo 99999; fi
' 2>/dev/null)
if [[ "$uptime_s" =~ ^[0-9]+$ && "$uptime_s" -lt "$COOLDOWN_S" ]]; then
    wait_s=$(( COOLDOWN_S - uptime_s ))
    echo "DEPLOY COOLDOWN: trading-server was (re)started ${uptime_s}s ago."
    echo "  Rapid restarts wedge the IBKR gateway (slow to release clientIds)."
    if [[ "$1" == "--force" ]]; then
        echo "  --force given — skipping the ${wait_s}s cooldown."
    else
        echo "  Waiting ${wait_s}s before restarting (Ctrl-C to abort; --force to skip)..."
        sleep "$wait_s"
    fi
fi

echo "Restarting trading app..."
ssh -i $KEY ubuntu@$IP "sudo systemctl restart trading-server"
echo "Deploy complete."
