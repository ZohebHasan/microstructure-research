# Generic Runbook

> **This is a template.** Substitute your own host, instance, repo, and key
> values for every placeholder (`<HOST>`, `<REPO_ROOT>`, `${SSH_KEY}`, etc.).

Operational reference for the most likely failure modes and how to recover.

## Server overview

- **Host:** AWS EC2, public address `<HOST>`, port `8000`
- **Service:** systemd unit `trading-server.service`
- **Entry point:** `/home/ubuntu/start_trading.sh` (runs uvicorn + manages IB Gateway docker)
- **Working directory:** `/home/ubuntu/<REPO_NAME>`
- **Python env:** `/home/ubuntu/<REPO_NAME>/venv`
- **Runtime data:** `/home/ubuntu/<REPO_NAME>/project003/runtime/`
  - `app.log` — server logs
  - `trade_log.db` — model-specific trade log (per-trade detail)
  - `accounting.db` — cross-model rollup
  - `cascade_active.json` — cascade tracker state for restart safety (deleted on trade close)
- **Backups:** `/home/ubuntu/<REPO_NAME>/backups/` — daily SQLite snapshots, 30-day retention
- **IBKR:** Docker container `ibgateway`, port `4002` (paper) / `4001` (live)

## Normal restart

```bash
ssh -i ~/.ssh/${SSH_KEY} ubuntu@<HOST> \
  "/home/ubuntu/<REPO_NAME>/scripts/restart.sh"
```

This is **idempotent**: safe to run any time. It restarts the service, waits up
to 30s for HTTP 200, and prints a status snapshot.

## Common failures

### 1. IB Gateway down

**Symptoms:**
- `/api/system/status` shows `ibkr_connected: false`
- Price stops updating
- L2 pills go red
- WS pill `OPRA` goes red or `STALE`

**Diagnostic:**
```bash
ssh ... "sudo docker ps | grep ibgateway"
ssh ... "sudo docker logs --tail 50 ibgateway"
```

**Fix:**
```bash
ssh ... "sudo docker restart ibgateway"
sleep 30
ssh ... "/home/ubuntu/<REPO_NAME>/scripts/restart.sh"
```

If gateway still doesn't come up: the IBKR account may have been logged out or
2FA-prompted. Log in to TWS manually from another machine to clear the lock.

### 2. EC2 reboot / instance restart

**Symptoms:** can't reach `<HOST>:8000` at all.

**What comes back automatically:**
- `trading-server.service` starts on boot (systemd enabled)
- IB Gateway docker container restarts (`--restart unless-stopped`)
- IBKR auto-logs in via stored credentials in env vars
- App reconnects, models reload, schedulers restart

**What needs manual intervention:**
- If IBKR credentials expired: re-set `TWS_USERID` / `TWS_PASSWORD` env vars
  in `/home/ubuntu/start_trading.sh` (or systemd unit)
- If 2FA was required: log in via TWS manually first

**Cold start time:** ~60–90 seconds from boot to "Application startup complete".

### 3. DB corruption

**Symptoms:**
- App crashes on startup with `sqlite3.DatabaseError`
- `/api/model002/status` returns 500
- Trades aren't persisting

**Diagnostic:**
```bash
ssh ... "/home/ubuntu/<REPO_NAME>/venv/bin/python -c \"
import sqlite3
for db in ('trade_log.db', 'accounting.db'):
    c = sqlite3.connect(f'/home/ubuntu/<REPO_NAME>/project003/runtime/{db}')
    print(db, ':', c.execute('PRAGMA integrity_check').fetchone())
\""
```

**Fix (restore from yesterday's snapshot):**
```bash
# Stop server
ssh ... "sudo systemctl stop trading-server"

# Find latest backup
ssh ... "ls -t /home/ubuntu/<REPO_NAME>/backups/trade_log_*.db | head -1"

# Replace
ssh ... "cp /home/ubuntu/<REPO_NAME>/backups/trade_log_<DATE>.db \
              /home/ubuntu/<REPO_NAME>/project003/runtime/trade_log.db"

# Restart
ssh ... "/home/ubuntu/<REPO_NAME>/scripts/restart.sh"
```

### 4. Schema drift (missing column)

**Symptom:** log shows `sqlite3.OperationalError: table trades has no column named X`.

**Why this is rare now:** `db_migrations.py` runs at startup and ALTERs missing
columns idempotently. If you add a new column to a CREATE TABLE statement in
code, also add it to `DESIRED_COLUMNS` in `db_migrations.py`.

**Fix:** add the column to `DESIRED_COLUMNS`, restart.

### 5. Model weights missing

**Symptoms:**
- `/api/model002/cascade-debug` returns `classifier_loaded: false`
- Cascade voting shows `--` instead of P values
- Log shows `[CASCADE] Loaded classifier with 0 features`

**Fix:** confirm files exist:
```bash
ssh ... "ls -la /home/ubuntu/<REPO_NAME>/project003/models/model002/weights/"
```

Should have: `cascade_classifier.json`, `cascade_features.txt`,
`cascade_meta.json`, plus the v1/mega XGBoost JSON files.

If missing, copy from local:
`scp project003/models/model002/weights/* ubuntu@<HOST>:/home/ubuntu/<REPO_NAME>/project003/models/model002/weights/`

### 6. Stuck position (orphan)

**Symptom:** broker has a position, but `/api/position` says no position.

**Diagnostic:**
```bash
ssh ... "curl -s http://localhost:8000/api/debug/broker-positions"
```

**Auto-recovery:** the orphan scanner runs every 10s and creates a recovery
trade record if it finds a broker position the system doesn't know about. Wait
one cycle and the position will appear in `/api/position`.

**Manual reconciliation:** if auto-recovery fails, the operator must place a
counter-order via TWS to flatten manually.

### 7. Lost paper-BP value

**Symptom:** `paper_bp` shows wrong starting value after restart.

**Why:** `_load_paper_bp()` reads from the most recent of (last trade's
`paper_bp_after`, last capital injection's `balance_after`).

**Fix (set to a known value):**
```bash
curl -X POST http://<HOST>:8000/api/model002/inject-capital \
  -H 'Content-Type: application/json' \
  -d '{"mode":"set", "amount":3000, "reason":"manual_reset"}'
```

### 8. Cascade tracker state file present after a restart

**Symptom:** log shows `[MODEL002] Restored cascade tracker from disk`.

**Expected:** if the server crashed mid-trade, this is the recovery path
working as designed. The tracker rehydrates state (votes, cut status, runner
peak) on the next option tick after restart.

**If unexpected** (e.g., file persists after market close): manually delete
`/home/ubuntu/<REPO_NAME>/project003/runtime/cascade_active.json` so the next
entry starts clean.

## Audit + verification

- **Audit plan:** `AUDIT_PLAN.md`
- **Replay diff:** `audit/replays/cascade_replay_diff.md`
- **Silent excepts catalog:** `audit/issues/silent_excepts.md`
- **Route map / DOM map:** `audit/route_map.csv`, `audit/dom_map.csv`
- **State machines:** `audit/state_machines.md`

## Pre-trade checklist

Before flipping ALGO or MANUAL to LIVE, verify:

1. `/api/system/status` shows `ibkr_connected: true`, `l2_healthy: true`
2. Cascade weights present (`cascade_classifier.json` etc.)
3. Paper BP at expected starting value
4. No `Read-Only mode` warnings in `app.log`
5. Yesterday's backup exists in `/home/ubuntu/<REPO_NAME>/backups/`
6. All dashboard pages return HTTP 200
7. At least 5 days of clean paper trades on the current stack
8. `LIVE_MAX_CONTRACTS=1` env var set (recommended guardrail)

## Useful one-liners

```bash
# Recent log tail
ssh ... "tail -50 /home/ubuntu/<REPO_NAME>/project003/runtime/app.log"

# Errors only
ssh ... "tail -200 /home/ubuntu/<REPO_NAME>/project003/runtime/app.log | grep -E 'ERROR|Traceback'"

# Live status
curl -s http://<HOST>:8000/api/system/status | python3 -m json.tool

# Cascade live state (during a trade)
curl -s http://<HOST>:8000/api/model002/cascade-debug | python3 -m json.tool

# Force-disable cascade (switch to baseline)
curl -X POST http://<HOST>:8000/api/model002/cascade \
  -H 'Content-Type: application/json' -d '{"enabled": false}'

# Service restart with health check
ssh ... "/home/ubuntu/<REPO_NAME>/scripts/restart.sh"

# Manual backup
ssh ... "/home/ubuntu/<REPO_NAME>/scripts/backup_dbs.sh"
```
