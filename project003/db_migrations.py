"""Idempotent SQLite schema migrations.

Runs at app boot. Each migration declares the desired column set for a table;
the runner inspects the live schema and ALTER TABLE ADDs any missing columns.

CREATE TABLE IF NOT EXISTS only creates a new table — it does NOT add new
columns to an existing table. That's how we ended up shipping a code change
that referenced `pnl_to_capital` while the live DB lacked the column.
This module fixes that class of bug for good.

Migrations are forward-only and additive (we don't drop or rename here —
those need a manual review).
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

# Columns we expect on each table. Each entry: (name, ddl_after_name).
# Adding a new entry here = a future-proof migration.
DESIRED_COLUMNS = {
    # accounting.db
    "accounting.trades": [
        ("pnl_to_capital", "REAL DEFAULT 0"),
        ("pnl_to_vault", "REAL DEFAULT 0"),
        ("vault_pct_used", "INTEGER DEFAULT 40"),
        ("capital_after", "REAL DEFAULT 0"),
        ("vault_after", "REAL DEFAULT 0"),
        ("status", "TEXT DEFAULT 'open'"),
        ("paper_mode", "INTEGER DEFAULT 0"),
        ("metadata", "TEXT"),
    ],
    # trade_log.db model_trades
    "trade_log.model_trades": [
        ("paper_bp_before", "REAL"),
        ("paper_bp_after", "REAL"),
        ("sizing_method", "TEXT"),
        ("paper_mode", "INTEGER DEFAULT 1"),
    ],
}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    cur = conn.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in cur.fetchall()}


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    cur = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    return cur.fetchone() is not None


def _migrate_one(conn: sqlite3.Connection, table: str, desired: Iterable[tuple[str, str]]) -> int:
    """F28 fix (2026-05-14 audit): wrap the ALTER TABLE batch in an
    explicit transaction so a partial failure (e.g. column #3 of 5
    raises) rolls back the whole batch. Previously each ALTER ran in
    its own implicit transaction; a 3-of-5 failure left 2 columns
    committed + 3 missing, and subsequent INSERTs referencing the
    missing columns failed silently."""
    if not _table_exists(conn, table):
        return 0
    have = _table_columns(conn, table)
    to_add = [(name, ddl) for name, ddl in desired if name not in have]
    if not to_add:
        return 0
    try:
        conn.execute("BEGIN")
        for name, ddl in to_add:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            log.warning("[migration] %s ADD COLUMN %s %s", table, name, ddl)
        conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        log.exception("[migration] %s rolled back; partial migration "
                      "discarded so retry on next boot is clean", table)
        raise
    return len(to_add)


def run_migrations(runtime_dir: Path | str) -> dict:
    """Run all migrations against the on-disk DBs.

    Returns a dict like {"accounting.trades": 5, "trade_log.model_trades": 0}
    indicating how many columns were added per table.
    """
    runtime_dir = Path(runtime_dir)
    summary: dict[str, int] = {}
    # Per-mode DB layout: paper and cash each have their own file.
    # Legacy single-file names are kept as fallbacks for old installs.
    by_db = {
        "accounting": ["accounting.trades"],
        "trade_log": ["trade_log.model_trades"],
    }
    candidates: list[tuple[str, list[str]]] = []
    for stem, tables in by_db.items():
        for suffix in ("paper", "live"):
            candidates.append((f"{stem}_{suffix}.db", tables))
        candidates.append((f"{stem}.db", tables))  # legacy
    for db_name, tables in candidates:
        path = runtime_dir / db_name
        if not path.exists():
            log.info("[migration] %s not present yet — skipping", db_name)
            continue
        conn = sqlite3.connect(str(path))
        try:
            # Ensure WAL mode for crash safety. Idempotent.
            conn.execute("PRAGMA journal_mode = WAL")
            # F28 (M1) fix: set busy_timeout BEFORE any DDL so a
            # concurrent process holding the writer lock doesn't fail
            # ALTER TABLE with SQLITE_BUSY.
            conn.execute("PRAGMA busy_timeout = 10000")
            for full in tables:
                table = full.split(".", 1)[1]
                desired = DESIRED_COLUMNS.get(full, [])
                key = f"{db_name}::{full}"
                summary[key] = _migrate_one(conn, table, desired)
        finally:
            conn.close()
    total = sum(summary.values())
    if total:
        log.warning("[migration] applied %d total column additions: %s", total, summary)
    else:
        log.info("[migration] schema up to date")
    return summary
