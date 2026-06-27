# Generic Deployment Guide

> **This is a template.** Substitute your own infrastructure values for every
> placeholder (`<HOST>`, `<INSTANCE_ID>`, `${S3_BUCKET}`, `${SSH_KEY}`,
> `<YOUR_EMAIL>`, `example.com`, `<REPO_ROOT>`, etc.). Nothing here is tied to a
> particular cloud account, domain, or operator.

Everything you need to access and operate the trading system. This doc covers
infrastructure, credentials, and tooling — **not** algorithmic logic (see
`docs/architecture.md` for that).

---

## 1. Infrastructure Overview

| Component | Location | Purpose |
|-----------|----------|---------|
| EC2 instance | AWS `us-east-1`, host `<HOST>` | Trading server (systemd + Docker) |
| IB Gateway | Docker on EC2, port `4002` (paper) | IBKR API bridge |
| S3 bucket | `s3://${S3_BUCKET}/` | L2 / stock / option training data |
| Source repo | `example.com/your-org/your-repo` | Code only (no data) |

---

## 2. AWS Credentials & Access

### SSH key
```
~/.ssh/${SSH_KEY}
```
Keep this on `chmod 600` — it's the only way into the server.

### SSH helper scripts (in `deploy/`)
```bash
./deploy/server-ssh.sh      # SSH into the server
./deploy/server-start.sh    # Start the EC2 instance (if stopped)
./deploy/server-stop.sh     # Stop the EC2 instance (saves money, optional)
./deploy/server-deploy.sh   # rsync code to server and restart the service
```

### Instance metadata
- **Instance ID:** `<INSTANCE_ID>`
- **Region:** `us-east-1`
- **User:** `ubuntu`
- **App directory:** `/home/ubuntu/<REPO_NAME>`
- **Python venv:** `/home/ubuntu/<REPO_NAME>/venv/`

### AWS CLI
Anyone deploying needs `aws configure` set up with an account that has:
- EC2 read/start/stop on `<INSTANCE_ID>`
- S3 read/write on `${S3_BUCKET}`

---

## 3. Deployment

### Deploy code changes
```bash
./deploy/server-deploy.sh
```
What it does:
1. `rsync -az --no-links --delete project003/` to server (excludes `.git`, `__pycache__`, `tools/research_data`, `.env`)
2. `sudo systemctl restart trading-server` on the server

### Run locally (for dev)
```bash
cd project003
python3 -m uvicorn project003.app:app --host 0.0.0.0 --port 8000
```
You'll need a local IB Gateway running on `4002`, OR set `IBKR_HOST` to the
server's address if you want to test against production (not recommended —
causes competing sessions).

---

## 4. Server-side Services

### Systemd unit
```
/etc/systemd/system/trading-server.service
```
- `ExecStart` → `/home/ubuntu/start_trading.sh`
- `ExecStop`  → `/home/ubuntu/stop_trading.sh`
- `EnvironmentFile` → `/home/ubuntu/.trading-env` (IBKR credentials, `chmod 600`)
- `Restart=on-failure` (auto-restarts up to 5 times in 5 min)

### Watchdog (cron)
```
/home/ubuntu/gateway_watchdog.sh
```
Runs at **8:00, 9:00, 9:20 AM ET** (pre-market), **hourly during market hours**,
and **5 PM ET** (post-close).

Rules:
- **Never** restarts the gateway during 9:25-16:05 ET (kills L2 subscriptions)
- Checks `nc -z localhost 4002` (port test, not log parsing)
- Starts the trading-server systemd unit if it's down

Log: `/var/log/trading-watchdog.log`

### Common commands
```bash
# On the server
sudo systemctl status trading-server      # service status
sudo systemctl restart trading-server     # restart
sudo systemctl stop trading-server        # stop
sudo journalctl -u trading-server -f      # tail logs live
sudo journalctl -u trading-server --since '10 min ago'
tail -f /home/ubuntu/<REPO_NAME>/project003/runtime/app.log
```

---

## 5. IBKR / IB Gateway

### Docker container
- **Image:** `ghcr.io/gnzsnz/ib-gateway:latest`
- **Container name:** `ibgateway`
- **Port:** `4002` (paper trading mode)
- **Restart policy:** `unless-stopped`

### Credentials
Stored in `/home/ubuntu/.trading-env` (not in git, `chmod 600`):
```
TWS_USERID=${TWS_USERID}
TWS_PASSWORD=${TWS_PASSWORD}
DISPLAY=:1
```

### Container environment (set at `docker run`)
```
TWS_USERID                          # from .trading-env
TWS_PASSWORD                        # from .trading-env
TRADING_MODE=paper                  # paper; switch to "live" for real money
TWS_ACCEPT_INCOMING=accept
EXISTING_SESSION_DETECTED_ACTION=primaryoverride
```

**`primaryoverride` is critical.** Without it, logging into the IBKR mobile app
or website kicks the API session off the data feed.

### Recreate the container (if needed)
```bash
sudo docker stop ibgateway && sudo docker rm ibgateway
sudo docker run -d --name ibgateway --network host \
    --restart unless-stopped \
    -e TWS_USERID="${TWS_USERID}" \
    -e TWS_PASSWORD="${TWS_PASSWORD}" \
    -e TRADING_MODE=paper \
    -e TWS_ACCEPT_INCOMING=accept \
    -e EXISTING_SESSION_DETECTED_ACTION=primaryoverride \
    ghcr.io/gnzsnz/ib-gateway:latest
```

### IBKR rules to know
- Paper and live accounts share one market data session per account. Opening
  the IBKR mobile app during market hours will temporarily take the feed —
  `primaryoverride` makes the API win the fight, but there's still a brief gap.
- For live trading: change port to `4001` and `TRADING_MODE=live`. Requires
  2FA approval on first login.
- IBKR account identifiers should be supplied via env vars
  (`IBKR_ACCOUNT_ID`) — never hardcoded.

---

## 6. Training Data (S3)

### Bucket
```
s3://${S3_BUCKET}/data/
```
- **Contents:** L2 book features, tick data, option data, labels
- **Versioning:** enabled (accidental deletes are recoverable)
- **Public access:** blocked

### Sync tool (`tools/sync-data.sh`)
```bash
./tools/sync-data.sh pull       # download s3://.../data/ → ./data/
./tools/sync-data.sh push       # upload ./data/ → s3://.../data/
./tools/sync-data.sh verify     # check local vs S3 match (count + size)
./tools/sync-data.sh status     # bucket contents + versioning status
```

Fresh-clone workflow for a new dev machine:
```bash
git clone example.com/your-org/your-repo.git
cd your-repo
./tools/sync-data.sh pull     # resumable; first sync may take a while
```

---

## 7. URLs & API

### Web UI
```
http://<HOST>:8000/
```
- `/`         — manual trading dashboard
- `/model002` — algo model dashboard
- `/log`      — trade accounting / history

### API endpoints
| Endpoint | Purpose |
|----------|---------|
| `GET /api/stream` | SSE — live quote, L2, options, position state |
| `GET /api/position` | Current manual position |
| `GET /api/model002/status` | Algo model state (ensemble, position, P&L) |
| `GET /api/model/model002/trades?limit=N` | Algo model trade log |
| `GET /api/algo/paper-mode` / `POST` | Toggle algo paper/live |
| `GET /api/manual/mode` / `POST` | Toggle manual paper/live |

Example:
```bash
curl -s http://<HOST>:8000/api/model002/status | jq .
```

---

## 8. Logs — where to look

| What | Where |
|------|-------|
| Trading app stdout | `/home/ubuntu/<REPO_NAME>/project003/runtime/app.log` (rotated at 50 MB) |
| Trading app (systemd) | `sudo journalctl -u trading-server` |
| IB Gateway | `sudo docker logs ibgateway` |
| Watchdog | `/var/log/trading-watchdog.log` |
| IBKR trade log DB | `project003/runtime/trade_log.db` (SQLite, WAL-mode) |
| Accounting DB | `project003/runtime/accounting.db` |

---

## 9. Troubleshooting

### "No market data during competing live session" (Error 10197)
- Cause: IBKR mobile app or website is logged in and stole the data session.
- Fix: close the IBKR app. The `primaryoverride` config should reclaim the
  session within ~15 sec.
- Detection: `sudo journalctl -u trading-server --since '1 min ago' | grep 10197`

### Algo session started but no `check_entry` logs
- Cause: L2 callbacks not firing. Usually a competing session issue (see above).
- Check: `curl -s http://localhost:8000/api/model002/status | jq .ensemble.long_agree_count`
- If the counts stay at 0 and `v1_proba` isn't updating, L2 data isn't flowing.

### Gateway not healthy
```bash
nc -z localhost 4002                        # port test
sudo docker ps | grep ibgateway             # container status
sudo docker logs ibgateway | tail -30       # recent activity
sudo docker restart ibgateway               # last resort (kills all subscriptions)
```

### Server not starting at market open
```bash
sudo systemctl status trading-server
sudo journalctl -u trading-server --since '30 min ago' | grep -iE 'error|traceback'
sudo /home/ubuntu/gateway_watchdog.sh       # manually run watchdog
```

### Stale position state after a crash
Startup runs an orphan scan that reconciles broker positions against
`active_trade.json`. If something is wrong:
```bash
# On the server
rm project003/runtime/active_trade.json
sudo systemctl restart trading-server
```

---

## 10. Pre-market checklist (for the operator)

Before 9:30 AM ET:

1. **Don't open the IBKR mobile app** during 9:30 AM - 1:00 PM ET (closes the
   entry window). Website is safer but still causes a brief gap.
2. Confirm server is up: `curl -s http://<HOST>:8000/api/stream | head -1`
3. Confirm L2 is flowing (pre-market quotes will start appearing by 8 AM ET).
4. If anything looks wrong: run the watchdog manually — it will self-heal.

That's it. The watchdog handles everything else.

---

## 11. Recovery scenarios

### Clone to a fresh machine
```bash
git clone example.com/your-org/your-repo.git
cd your-repo
python3 -m venv venv && source venv/bin/activate
pip install -r project003/requirements.txt
./tools/sync-data.sh pull     # if you need training data
```

### Server is destroyed
1. Spin up a new EC2 Ubuntu instance (us-east-1)
2. SSH in, `git clone` the repo, install requirements
3. Copy `trading-server.service`, `start_trading.sh`, `stop_trading.sh`,
   `gateway_watchdog.sh`, `.trading-env` from this doc's reference
4. `sudo docker run ...` the gateway (see section 5)
5. `sudo systemctl enable --now trading-server`
6. Run `./tools/sync-data.sh pull` only if retraining is needed — production
   doesn't need data, just model weights which live in git.

### S3 bucket accidentally deleted
Versioning is enabled — restore via `aws s3api list-object-versions` +
`aws s3api restore-object`. If the bucket itself is gone, versions are too.
Consider enabling MFA-delete if this becomes a real concern.

---

## 12. Environment variable inventory

These should be set in `/home/ubuntu/.trading-env` (or your secrets manager).
Never commit values into git.

| Variable | Purpose |
|----------|---------|
| `TWS_USERID` | IBKR gateway user id |
| `TWS_PASSWORD` | IBKR gateway password |
| `TRADING_MODE` | `paper` or `live` |
| `IBKR_HOST` | Gateway host (default `127.0.0.1`) |
| `IBKR_PORT` | `4002` (paper) / `4001` (live) |
| `IBKR_ACCOUNT_ID` | Account id used for routing/reporting |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | S3 sync |
| `S3_BUCKET` | Training-data bucket name |
| `LIVE_MAX_CONTRACTS` | Hard cap when switching to live |
| `ALERT_EMAIL` | Operator notification target (`<YOUR_EMAIL>`) |

---

**Template last refreshed:** swap this line for your own change-control note.
