#!/usr/bin/env bash
# Daily SQLite snapshot. Uses Python sqlite3.backup() so WAL state is
# captured cleanly without needing the sqlite3 CLI installed.
#
# Cron entry (daily at midnight server time):
#   0 0 * * *  /home/ubuntu/mostafaHasan/scripts/backup_dbs.sh >> /home/ubuntu/mostafaHasan/project003/runtime/backup.log 2>&1
set -euo pipefail

RUNTIME="/home/ubuntu/mostafaHasan/project003/runtime"
BACKUP_DIR="/home/ubuntu/mostafaHasan/backups"
PYTHON="/home/ubuntu/mostafaHasan/venv/bin/python"
RETENTION_DAYS=30
DATE_TAG=$(date +%Y%m%d_%H%M%S)

mkdir -p "$BACKUP_DIR"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"; }

backup_one() {
    local db_name="$1"
    local src="$RUNTIME/$db_name"
    if [ ! -f "$src" ]; then
        log "skip: $src not found"
        return
    fi
    local dest="$BACKUP_DIR/${db_name%.db}_${DATE_TAG}.db"
    "$PYTHON" - <<PY
import sqlite3
src = sqlite3.connect("$src")
dst = sqlite3.connect("$dest")
with dst:
    src.backup(dst)
src.close(); dst.close()
PY
    local size=$(stat -c%s "$dest" 2>/dev/null || stat -f%z "$dest" 2>/dev/null || echo "?")
    log "✓ $db_name -> $dest ($size bytes)"
}

# F-CFG-001: post-split DB names (live/paper/oms). The old names
# (trade_log.db / accounting.db) no longer exist on disk and silent
# "skip: not found" left backups effectively non-existent for 4+ days.
DBS=(
    "trade_log_live.db"
    "trade_log_paper.db"
    "accounting_live.db"
    "accounting_paper.db"
    "oms_live.db"
    "oms.db"
)
backed_up=0
for db in "${DBS[@]}"; do
    if [ -f "$RUNTIME/$db" ]; then
        backup_one "$db"
        backed_up=$((backed_up + 1))
    else
        log "skip: $db not present (expected for paper-mode-only or fresh)"
    fi
done
# Fail loudly if NOTHING was backed up — the cron previously succeeded
# silently when both legacy names were missing.
if [ "$backed_up" -eq 0 ]; then
    log "ERROR: zero databases backed up. Check RUNTIME path and DB names."
    exit 1
fi

# Retention: delete snapshots older than RETENTION_DAYS
log "Pruning snapshots older than ${RETENTION_DAYS} days …"
deleted=$(find "$BACKUP_DIR" -maxdepth 1 -name '*.db' -type f -mtime +${RETENTION_DAYS} -print -delete | wc -l)
log "Deleted $deleted old snapshots"

log "Backup complete. Total snapshots: $(ls -1 "$BACKUP_DIR"/*.db 2>/dev/null | wc -l)"
