"""SQLite-backed position registry.

One row per (broker, osi_symbol) currently-open position. When a position
fully closes, `closed_at` is stamped and `qty` goes to 0; the row stays as
history. The UNIQUE(broker, osi_symbol) WHERE closed_at IS NULL invariant
prevents two owners ever simultaneously claiming the same broker contract.

Thread-safe: each thread gets its own SQLite connection (WAL mode), all
writes are short and serialized by SQLite at the file level.
"""
from __future__ import annotations

import datetime
import sqlite3
import threading
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from .owners import validate_owner
from project003 import state_paths as _state_paths

ET = ZoneInfo("America/New_York")
_RUNTIME = Path(__file__).resolve().parent.parent / "runtime"
_local = threading.local()
_inited_modes: set[str] = set()
_init_lock = threading.Lock()


def _conn() -> sqlite3.Connection:
    """Per-thread, per-mode SQLite connection.

    Paper and cash use separate accounting db files. If the active mode
    changed since this thread last connected, the old connection is closed
    and a new one opened against the current-mode file. The first connection
    for a mode also runs init_db() so the positions table exists.
    """
    suffix = _state_paths.mode_suffix()
    existing = getattr(_local, "conn", None)
    existing_suffix = getattr(_local, "mode", None)
    if existing is None or existing_suffix != suffix:
        if existing is not None:
            try:
                existing.close()
            except Exception:
                pass
        _RUNTIME.mkdir(parents=True, exist_ok=True)
        db_path = _state_paths.accounting_db()
        c = sqlite3.connect(str(db_path), check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode = WAL")
        c.execute("PRAGMA synchronous = NORMAL")
        # busy_timeout: under WAL, concurrent writers race for the lock;
        # default 0ms = instant SQLITE_BUSY → exception → silently
        # swallowed by upstream `except: log.exception` (F-DB-003 class).
        # 5 seconds is long enough to ride out the small windows we see
        # in practice (sub-100ms most of the time). See F-DB-004.
        c.execute("PRAGMA busy_timeout = 5000")
        # F-DB-013 deferred: see note in broker/accounting.py.
        _local.conn = c
        _local.mode = suffix
        with _init_lock:
            if suffix not in _inited_modes:
                _init_schema(c)
                _inited_modes.add(suffix)
    return _local.conn


def _init_schema(c: sqlite3.Connection) -> None:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS positions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            broker       TEXT NOT NULL,
            osi_symbol   TEXT NOT NULL,
            owner        TEXT NOT NULL,
            trade_id     TEXT NOT NULL,
            qty          INTEGER NOT NULL,
            avg_price    REAL NOT NULL,
            opened_at    TEXT NOT NULL,
            closed_at    TEXT,
            last_update  TEXT NOT NULL
        );

        CREATE UNIQUE INDEX IF NOT EXISTS positions_open_uniq
            ON positions(broker, osi_symbol) WHERE closed_at IS NULL;

        CREATE INDEX IF NOT EXISTS positions_owner_idx
            ON positions(owner, closed_at);
        """
    )
    c.commit()


def init_db() -> None:
    """Create the positions table if missing. Idempotent — call at boot."""
    _conn()  # _conn() runs _init_schema on first per-mode connection.


def reset_state() -> None:
    """Truncate the `positions` table. Paper-mode daily-reset only.

    Callers verify a flat system before calling; this function only
    enforces the paper-mode guard. Used by
    `services/paper_daily_reset.py`.
    """
    if _state_paths.mode_suffix() != "paper":
        raise RuntimeError(
            "positions.registry.reset_state called outside paper mode"
        )
    c = _conn()
    c.execute("DELETE FROM positions")
    c.commit()


def _now_iso() -> str:
    return datetime.datetime.now(ET).isoformat()


def record_open(
    *,
    owner: str,
    trade_id: str,
    broker: str,
    osi_symbol: str,
    qty: int,
    avg_price: float,
) -> None:
    """Mark a new position open. Called after a successful entry fill.

    `qty` is the absolute filled quantity (always positive in this system —
    we're long-only per the broker pipeline contract). If a row already
    exists for this (broker, osi) without `closed_at`, this is treated as an
    incremental fill on the same trade and the row is updated rather than
    duplicated.
    """
    validate_owner(owner)
    if qty <= 0:
        return
    c = _conn()
    now = _now_iso()
    # F-CON-008: wrap SELECT-then-INSERT/UPDATE in an explicit BEGIN
    # IMMEDIATE so two concurrent add-on fills can't both pass the SELECT
    # and compute new_avg from the same prev_avg (race producing wrong VWAP).
    # IMMEDIATE acquires the RESERVED lock at the start, serialising us
    # against any other writer.
    c.execute("BEGIN IMMEDIATE")
    try:
        existing = c.execute(
            "SELECT id, owner, trade_id, qty, avg_price FROM positions "
            "WHERE broker = ? AND osi_symbol = ? AND closed_at IS NULL",
            (broker, osi_symbol),
        ).fetchone()
        if existing is None:
            c.execute(
                "INSERT INTO positions "
                "(broker, osi_symbol, owner, trade_id, qty, avg_price, opened_at, last_update) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (broker, osi_symbol, owner, trade_id, qty, float(avg_price), now, now),
            )
        else:
            if existing["owner"] != owner:
                # Release the reserved lock before raising
                c.execute("ROLLBACK")
                raise RuntimeError(
                    f"registry conflict: open position on {osi_symbol} owned by "
                    f"{existing['owner']!r}, refusing add-on fill for {owner!r}"
                )
            prev_qty = int(existing["qty"])
            prev_avg = float(existing["avg_price"])
            new_qty = prev_qty + int(qty)
            if new_qty <= 0:
                c.execute("ROLLBACK")
                return
            new_avg = (prev_avg * prev_qty + float(avg_price) * int(qty)) / new_qty
            c.execute(
                "UPDATE positions SET qty = ?, avg_price = ?, last_update = ? "
                "WHERE id = ?",
                (new_qty, new_avg, now, existing["id"]),
            )
        c.commit()
    except Exception:
        # On unhandled exception, roll back so we don't hold the lock
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise


def record_partial_close(
    *,
    broker: str,
    osi_symbol: str,
    qty_closed: int,
    exit_price: float,  # noqa: ARG001 — accepted for future P&L hooks
) -> None:
    """Decrement an open position by `qty_closed`. If it reaches zero, the
    row is finalised (closed_at stamped). No error if the position doesn't
    exist — callers may invoke this defensively after broker fills."""
    if qty_closed <= 0:
        return
    # F25 fix (2026-05-14 audit): wrap SELECT-then-UPDATE in
    # BEGIN IMMEDIATE so two concurrent partial closes can't both
    # observe the same `qty` and lose one decrement. `record_open`
    # already uses this pattern; partial_close did not.
    c = _conn()
    now = _now_iso()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT id, qty FROM positions "
            "WHERE broker = ? AND osi_symbol = ? AND closed_at IS NULL",
            (broker, osi_symbol),
        ).fetchone()
        if row is None:
            c.execute("COMMIT")
            return
        new_qty = max(0, int(row["qty"]) - int(qty_closed))
        if new_qty == 0:
            c.execute(
                "UPDATE positions SET qty = 0, closed_at = ?, last_update = ? "
                "WHERE id = ?",
                (now, now, row["id"]),
            )
        else:
            c.execute(
                "UPDATE positions SET qty = ?, last_update = ? WHERE id = ?",
                (new_qty, now, row["id"]),
            )
        c.execute("COMMIT")
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise


def record_close(
    *,
    broker: str,
    osi_symbol: str,
    exit_price: float,
) -> None:
    """Force a position fully closed regardless of remaining qty. Used by
    flatten-everything operations."""
    record_partial_close(
        broker=broker, osi_symbol=osi_symbol,
        qty_closed=10**9, exit_price=exit_price,
    )


def get_owner_of(broker: str, osi_symbol: str) -> Optional[str]:
    c = _conn()
    row = c.execute(
        "SELECT owner FROM positions "
        "WHERE broker = ? AND osi_symbol = ? AND closed_at IS NULL",
        (broker, osi_symbol),
    ).fetchone()
    return row["owner"] if row else None


def get_owned_osis(owner: str, broker: str = "ibkr") -> set[str]:
    """Set of OSI symbols currently owned by `owner` on `broker`."""
    validate_owner(owner)
    c = _conn()
    rows = c.execute(
        "SELECT osi_symbol FROM positions "
        "WHERE owner = ? AND broker = ? AND closed_at IS NULL",
        (owner, broker),
    ).fetchall()
    return {r["osi_symbol"] for r in rows}


def get_open_positions() -> list[dict]:
    """All currently-open positions across every owner. Read-only snapshot."""
    c = _conn()
    rows = c.execute(
        "SELECT broker, osi_symbol, owner, trade_id, qty, avg_price, "
        "       opened_at, last_update "
        "FROM positions WHERE closed_at IS NULL "
        "ORDER BY opened_at ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def get_unowned_broker_positions(
    broker_positions: list[dict], broker: str = "ibkr",
) -> list[dict]:
    """Filter `broker_positions` (as returned by services.get_all_broker_option_positions)
    down to those NOT in the registry. These are the only true orphans."""
    c = _conn()
    rows = c.execute(
        "SELECT osi_symbol FROM positions "
        "WHERE broker = ? AND closed_at IS NULL",
        (broker,),
    ).fetchall()
    known = {r["osi_symbol"] for r in rows}
    return [bp for bp in broker_positions if bp.get("osi_symbol") not in known]
