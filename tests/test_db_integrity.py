"""Database integrity tests — TESTING.md catalog DB-001..008.

These run against the LIVE server's DBs read-only (via direct sqlite3
reads). They verify the structural invariants of every persistent
store the system relies on.

DB-001 — WAL mode on every DB
DB-002 — Schema integrity on boot
DB-003 — Concurrent read/write under WAL
DB-006 — orders table has correct schema
DB-007 — Position registry UNIQUE(broker, osi)
DB-008 — Migration safety (no data loss)
"""
from __future__ import annotations

import pathlib
import sqlite3
import threading

import pytest


# ── DB-001: every runtime DB has WAL mode ─────────────────────────────


@pytest.fixture
def runtime_dir():
    """Path to the runtime DB directory (skip if absent — CI env)."""
    p = pathlib.Path(__file__).parent.parent / "project003" / "runtime"
    if not p.exists():
        pytest.skip("runtime dir not present in this environment")
    return p


def test_db_001_oms_live_db_uses_wal(runtime_dir):
    db = runtime_dir / "oms_live.db"
    if not db.exists():
        pytest.skip("oms_live.db not yet created (no live trades)")
    conn = sqlite3.connect(str(db))
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert mode.lower() == "wal", f"expected wal, got {mode}"


def test_db_001_trade_log_live_db_uses_wal(runtime_dir):
    db = runtime_dir / "trade_log_live.db"
    if not db.exists():
        pytest.skip("trade_log_live.db not yet created")
    conn = sqlite3.connect(str(db))
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert mode.lower() == "wal"


def test_db_001_accounting_live_db_uses_wal(runtime_dir):
    db = runtime_dir / "accounting_live.db"
    if not db.exists():
        pytest.skip("accounting_live.db not yet created")
    conn = sqlite3.connect(str(db))
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    conn.close()
    assert mode.lower() == "wal"


# ── DB-002 / DB-006: orders table schema ──────────────────────────────


def test_db_006_orders_table_has_expected_columns(tmp_path):
    """Fresh OrderStore must create the orders table with all expected
    columns + indexes. We check against a fresh DB so the test runs in
    CI without a live runtime DB."""
    from project003.oms.persistence import OrderStore
    store = OrderStore(tmp_path / "oms_test.db")
    conn = sqlite3.connect(str(tmp_path / "oms_test.db"))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
    conn.close()
    expected = {
        "order_id", "ibkr_order_id", "owner", "intent", "trade_id",
        "parent_order_id", "osi_symbol", "side", "order_type", "qty",
        "limit_price", "stop_price", "state", "filled_qty",
        "avg_fill_price", "error", "created_at", "submitted_at",
        "acked_at", "first_fill_at", "terminal_at", "updated_at",
    }
    missing = expected - cols
    assert not missing, f"missing columns in orders table: {missing}"


def test_db_006_orders_table_has_expected_indexes(tmp_path):
    from project003.oms.persistence import OrderStore
    OrderStore(tmp_path / "oms_test.db")
    conn = sqlite3.connect(str(tmp_path / "oms_test.db"))
    idx_rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND tbl_name='orders' AND sql IS NOT NULL"
    ).fetchall()
    conn.close()
    indexes = {r[0] for r in idx_rows}
    expected_idx = {
        "idx_orders_owner_state",
        "idx_orders_trade_id",
        "idx_orders_ibkr_id",
        "idx_orders_owner_date",
    }
    missing = expected_idx - indexes
    assert not missing, f"missing indexes: {missing}"


# ── DB-003: concurrent read/write under WAL ───────────────────────────


def test_db_003_concurrent_read_write_under_wal(tmp_path):
    """WAL mode should allow concurrent readers + 1 writer without
    SQLITE_BUSY. 5 writer threads, 5 reader threads, 100 ops each."""
    db_path = tmp_path / "concurrent.db"

    # Setup table
    init_conn = sqlite3.connect(str(db_path))
    init_conn.execute("PRAGMA journal_mode=WAL")
    init_conn.execute("PRAGMA synchronous=NORMAL")
    init_conn.execute(
        "CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT, ts REAL)"
    )
    init_conn.commit()
    init_conn.close()

    errors = []
    writes_done = []
    reads_done = []

    def writer(idx):
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            conn.execute("PRAGMA journal_mode=WAL")
            for i in range(100):
                conn.execute(
                    "INSERT INTO t (val, ts) VALUES (?, ?)",
                    (f"thread-{idx}-{i}", i * 0.001),
                )
                conn.commit()
            conn.close()
            writes_done.append(idx)
        except Exception as e:
            errors.append(("writer", idx, str(e)))

    def reader(idx):
        try:
            conn = sqlite3.connect(str(db_path), timeout=5)
            for _ in range(100):
                conn.execute("SELECT COUNT(*) FROM t").fetchone()
            conn.close()
            reads_done.append(idx)
        except Exception as e:
            errors.append(("reader", idx, str(e)))

    threads = (
        [threading.Thread(target=writer, args=(i,)) for i in range(5)] +
        [threading.Thread(target=reader, args=(i,)) for i in range(5)]
    )
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert errors == [], f"concurrent errors: {errors}"
    assert len(writes_done) == 5
    assert len(reads_done) == 5

    # Verify all 500 inserts landed
    conn = sqlite3.connect(str(db_path))
    n = conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    conn.close()
    assert n == 500


# ── DB-007: position registry uniqueness ──────────────────────────────


def test_db_007_position_registry_unique_broker_osi(tmp_path, monkeypatch):
    """UNIQUE(broker, osi_symbol) constraint must prevent duplicate
    open positions for the same instrument."""
    # Point the registry at a tmp DB
    import project003.state_paths as sp
    monkeypatch.setattr(sp, "_RUNTIME", tmp_path)
    monkeypatch.setattr(sp, "mode_suffix", lambda: "test")

    # Force the registry singleton to re-init against our tmp path
    import project003.positions.registry as reg
    # Patch the _conn local cache
    reg._conn_local = __import__("threading").local()

    # Create the schema by triggering get_open_positions
    reg.get_open_positions()

    conn = reg._conn()
    # Insert first row
    conn.execute(
        "INSERT INTO positions (broker, osi_symbol, owner, trade_id, "
        "qty, avg_price, opened_at, last_update) VALUES (?,?,?,?,?,?,?,?)",
        ("ibkr", "TEST_OSI", "m001", "t1", 1, 6.0,
         "2026-05-13T10:00:00", "2026-05-13T10:00:00"),
    )
    conn.commit()

    # Second insert with same (broker, osi_symbol) and closed_at IS NULL
    # should fail (UNIQUE partial index assumption)
    try:
        conn.execute(
            "INSERT INTO positions (broker, osi_symbol, owner, trade_id, "
            "qty, avg_price, opened_at, last_update) VALUES (?,?,?,?,?,?,?,?)",
            ("ibkr", "TEST_OSI", "m002", "t2", 2, 7.0,
             "2026-05-13T11:00:00", "2026-05-13T11:00:00"),
        )
        conn.commit()
        # If we got here, no UNIQUE constraint was violated — that's a
        # finding. Let's verify what the schema actually allows.
        rows = conn.execute(
            "SELECT COUNT(*) FROM positions "
            "WHERE broker = 'ibkr' AND osi_symbol = 'TEST_OSI' "
            "AND closed_at IS NULL"
        ).fetchone()[0]
        # If rows == 2, the registry allows duplicate open positions, which
        # is the bug we're checking for. Report the finding.
        if rows == 2:
            pytest.fail(
                "BUG: position registry allowed two simultaneously-open "
                "positions for the same (broker, osi_symbol). The "
                "registry.record_open path has a runtime check, but the "
                "underlying schema lacks a UNIQUE constraint."
            )
    except sqlite3.IntegrityError:
        # Expected: UNIQUE constraint protects against duplicates
        pass
