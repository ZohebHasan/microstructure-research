"""SQLite persistence for the OMS.

Every order state transition is durable. The DB is the system of record
for audit and post-trade analysis; in-memory state is the live truth.
On crash, the OMS can rebuild active orders from this table (combined
with IBKR's open-orders query for live-side reconciliation).
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Optional

from project003.oms.order import (
    Order, OrderIntent, OrderSide, OrderState, OrderType,
)

log = logging.getLogger("oms.persistence")


SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id          TEXT PRIMARY KEY,
    ibkr_order_id     INTEGER,
    owner             TEXT    NOT NULL,
    intent            TEXT    NOT NULL,
    trade_id          TEXT    NOT NULL,
    parent_order_id   TEXT,
    osi_symbol        TEXT    NOT NULL,
    side              TEXT    NOT NULL,
    order_type        TEXT    NOT NULL,
    qty               INTEGER NOT NULL,
    limit_price       REAL,
    stop_price        REAL,
    state             TEXT    NOT NULL,
    filled_qty        INTEGER NOT NULL DEFAULT 0,
    avg_fill_price    REAL,
    error             TEXT,
    created_at        REAL NOT NULL,
    submitted_at      REAL,
    acked_at          REAL,
    first_fill_at     REAL,
    terminal_at       REAL,
    updated_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_owner_state ON orders(owner, state);
CREATE INDEX IF NOT EXISTS idx_orders_trade_id    ON orders(trade_id);
CREATE INDEX IF NOT EXISTS idx_orders_ibkr_id     ON orders(ibkr_order_id);
CREATE INDEX IF NOT EXISTS idx_orders_owner_date  ON orders(owner, created_at);
"""


class OrderStore:
    """Thread-safe SQLite wrapper for the orders table."""

    def __init__(self, db_path: Path):
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            c = sqlite3.connect(str(self._db_path), check_same_thread=False)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            # F-DB-004: 5s busy_timeout — ride out short lock contention
            # rather than instant SQLITE_BUSY → swallowed exception.
            c.execute("PRAGMA busy_timeout = 5000")
            # F-DB-013 deferred: see note in broker/accounting.py.
            c.row_factory = sqlite3.Row
            self._local.conn = c
        return self._local.conn

    def _init_db(self) -> None:
        self._conn().executescript(SCHEMA)
        self._conn().commit()

    def reset_state(self) -> None:
        """Truncate all OMS tables. Paper-mode daily-reset only.

        Callers MUST verify paper mode + a flat system (no working
        orders) before calling — this method only enforces the paper-
        mode guard. The daily-reset service in
        `services/paper_daily_reset.py` owns the precondition checks.
        """
        from project003 import state_paths
        if state_paths.mode_suffix() != "paper":
            raise RuntimeError(
                "OrderStore.reset_state called outside paper mode"
            )
        self._conn().execute("DELETE FROM orders")
        self._conn().commit()

    # ── Writes ─────────────────────────────────────────────────────────

    def insert(self, o: Order) -> None:
        self._conn().execute(
            """
            INSERT INTO orders (
              order_id, ibkr_order_id, owner, intent, trade_id,
              parent_order_id, osi_symbol, side, order_type, qty,
              limit_price, stop_price, state, filled_qty,
              avg_fill_price, error, created_at, submitted_at,
              acked_at, first_fill_at, terminal_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (o.order_id, o.ibkr_order_id, o.owner, o.intent.value,
             o.trade_id, o.parent_order_id, o.osi_symbol, o.side.value,
             o.order_type.value, o.qty, o.limit_price, o.stop_price,
             o.state.value, o.filled_qty, o.avg_fill_price, o.error,
             o.created_at, o.submitted_at, o.acked_at, o.first_fill_at,
             o.terminal_at, o.updated_at),
        )
        self._conn().commit()

    def update(self, o: Order) -> None:
        """Upsert: any mutable field can change between calls."""
        self._conn().execute(
            """
            UPDATE orders SET
              ibkr_order_id  = ?,
              state          = ?,
              filled_qty     = ?,
              avg_fill_price = ?,
              error          = ?,
              submitted_at   = ?,
              acked_at       = ?,
              first_fill_at  = ?,
              terminal_at    = ?,
              updated_at     = ?
            WHERE order_id = ?
            """,
            (o.ibkr_order_id, o.state.value, o.filled_qty,
             o.avg_fill_price, o.error, o.submitted_at, o.acked_at,
             o.first_fill_at, o.terminal_at, o.updated_at, o.order_id),
        )
        self._conn().commit()

    # ── Reads ──────────────────────────────────────────────────────────

    def load(self, order_id: str) -> Optional[Order]:
        row = self._conn().execute(
            "SELECT * FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return _row_to_order(row) if row else None

    def load_active(self) -> list[Order]:
        """All non-terminal orders. Used at startup for crash recovery."""
        rows = self._conn().execute(
            "SELECT * FROM orders WHERE state NOT IN "
            "('FILLED','CANCELLED','REJECTED','TIMED_OUT')"
        ).fetchall()
        return [_row_to_order(r) for r in rows]

    def query(self, *, owner: Optional[str] = None,
              trade_id: Optional[str] = None,
              intent: Optional[OrderIntent] = None,
              active_only: bool = False,
              limit: int = 200) -> list[Order]:
        clauses, params = [], []
        if owner:
            clauses.append("owner = ?"); params.append(owner)
        if trade_id:
            clauses.append("trade_id = ?"); params.append(trade_id)
        if intent:
            clauses.append("intent = ?"); params.append(intent.value)
        if active_only:
            clauses.append(
                "state NOT IN ('FILLED','CANCELLED','REJECTED','TIMED_OUT')"
            )
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM orders{where} ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_order(r) for r in rows]


def _row_to_order(row: sqlite3.Row) -> Order:
    return Order(
        order_id=row["order_id"],
        ibkr_order_id=row["ibkr_order_id"],
        owner=row["owner"],
        intent=OrderIntent(row["intent"]),
        trade_id=row["trade_id"],
        parent_order_id=row["parent_order_id"],
        osi_symbol=row["osi_symbol"],
        side=OrderSide(row["side"]),
        order_type=OrderType(row["order_type"]),
        qty=int(row["qty"]),
        limit_price=row["limit_price"],
        stop_price=row["stop_price"],
        state=OrderState(row["state"]),
        filled_qty=int(row["filled_qty"]),
        avg_fill_price=row["avg_fill_price"],
        error=row["error"],
        created_at=float(row["created_at"]),
        submitted_at=row["submitted_at"],
        acked_at=row["acked_at"],
        first_fill_at=row["first_fill_at"],
        terminal_at=row["terminal_at"],
        updated_at=float(row["updated_at"]),
    )
