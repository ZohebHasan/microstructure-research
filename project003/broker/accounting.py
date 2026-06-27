"""Accounting database — tracks all trades for Manual and Algo separately.

SQLite-backed. Single file at runtime/accounting.db.
Both departments share the same fund but P&L is tracked independently.

Tables:
  trades       — one row per trade (entry + final exit summary)
  trade_events — every event in a trade's lifecycle (fills, signals, ticks)

Usage:
  from project003.broker.accounting import db
  db.record_trade(...)      # called when trade closes
  db.get_manual_pnl()       # manual P&L summary
  db.get_algo_pnl()         # algo P&L summary
  db.get_trades(dept="algo") # list trades
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional
import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger("project003.accounting")
ET = ZoneInfo("America/New_York")

from project003 import state_paths as _state_paths  # noqa: E402


class AccountingDB:
    """Thread-safe SQLite accounting database. Path is required —
    callers obtain it via state_paths.accounting_db() so paper and live
    point at distinct files."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        # F30 fix (2026-05-14 audit): re-bind the per-thread connection
        # if the on-disk path no longer matches the instance's path.
        # Mode-swap invalidators clear the AccountingDB cache, but
        # threads that already opened a per-thread connection keep
        # writing to the OLD path until the connection is closed.
        # Check on every get and rebind if the file changed.
        try:
            existing = getattr(self._local, "conn", None)
            existing_path = getattr(self._local, "conn_path", None)
        except Exception:
            existing, existing_path = None, None
        if existing is not None and existing_path != str(self._path):
            try:
                existing.close()
            except Exception:
                pass
            self._local.conn = None
            self._local.conn_path = None

        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                str(self._path), check_same_thread=False,
            )
            self._local.conn_path = str(self._path)
            self._local.conn.row_factory = sqlite3.Row
            self._local.conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn.execute("PRAGMA synchronous=NORMAL")
            # F-DB-004: ride out short lock contention.
            self._local.conn.execute("PRAGMA busy_timeout = 5000")
            # F-DB-013 (FK enforcement) intentionally NOT enabled here yet:
            # existing tests + some production paths write trade_events
            # rows before the parent trades row exists. Enabling
            # `PRAGMA foreign_keys = ON` surfaces real FK violations that
            # need code/test changes first. Tracked separately.
        return self._local.conn

    def _init_db(self):
        conn = self._get_conn()
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT UNIQUE NOT NULL,
            department TEXT NOT NULL,          -- 'manual' or 'algo'
            direction TEXT NOT NULL,           -- 'long' or 'short'
            option_symbol TEXT NOT NULL,
            tsla_price_at_entry REAL,
            strike REAL,

            -- Entry
            entry_time TEXT NOT NULL,
            entry_price REAL NOT NULL,
            entry_contracts INTEGER NOT NULL,

            -- Exit
            exit_time TEXT,
            exit_price REAL,
            exit_reason TEXT,

            -- P&L
            pnl_dollar REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            max_pnl_pct REAL DEFAULT 0,
            min_pnl_pct REAL DEFAULT 0,

            -- Execution quality
            entry_fill_latency_ms REAL,
            exit_fill_latency_ms REAL,
            entry_spread_pct REAL,
            exit_spread_pct REAL,
            entry_bsm_edge REAL,              -- fair_value - fill_price at entry
            exit_bsm_edge REAL,               -- fill_price - fair_value at exit

            -- Algo-specific fields
            day_prob REAL,                     -- classifier probability
            chop_gated INTEGER,               -- 1 if chop gate blocked this day
            regime_at_entry TEXT,
            regime_score_at_entry REAL,
            flow_pct_at_entry REAL,
            vol_proxy REAL,

            -- Vault
            pnl_to_capital REAL DEFAULT 0,    -- portion of profit kept in trading capital
            pnl_to_vault REAL DEFAULT 0,      -- portion of profit moved to vault
            vault_pct_used INTEGER DEFAULT 40, -- vault % at time of trade

            -- Status
            status TEXT DEFAULT 'open',       -- 'open', 'closed', 'paper'
            paper_mode INTEGER DEFAULT 0,     -- 1 if paper trade
            created_at TEXT DEFAULT (datetime('now')),

            -- Raw data blob
            metadata TEXT                     -- JSON blob for anything else
        );

        CREATE TABLE IF NOT EXISTS trade_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            event_type TEXT NOT NULL,          -- 'entry_fill', 'exit_fill', 'signal', 'tick_snapshot'
            timestamp TEXT NOT NULL,
            data TEXT                          -- JSON blob
            -- F24 fix (2026-05-14 audit): FK constraint REMOVED.
            -- Events are written before the parent `trades` row exists
            -- (TradeRecorder.record_market_snapshot fires at entry-
            -- decision time, parent INSERT happens at finalize). The
            -- declared-but-unenforced FK was a lie. Treat trade_id
            -- here as a free-form audit key.
        );

        CREATE INDEX IF NOT EXISTS idx_trades_dept ON trades(department);
        CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(entry_time);
        CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status);
        CREATE INDEX IF NOT EXISTS idx_events_trade ON trade_events(trade_id);
        CREATE INDEX IF NOT EXISTS idx_events_type ON trade_events(event_type);
        """)
        conn.commit()

    def reset_state(self) -> None:
        """Truncate all accounting tables. Paper-mode daily-reset only.

        Wipes both `trades` and `trade_events`. Callers verify a flat
        system before calling; this method only enforces the paper-mode
        guard. Used by `services/paper_daily_reset.py`.
        """
        from project003 import state_paths
        if state_paths.mode_suffix() != "paper":
            raise RuntimeError(
                "AccountingDB.reset_state called outside paper mode"
            )
        conn = self._get_conn()
        conn.execute("DELETE FROM trade_events")
        conn.execute("DELETE FROM trades")
        conn.commit()

    # ── Record trades ────────────────────────────────────────

    def record_trade(
        self,
        trade_id: str,
        department: str,
        direction: str,
        option_symbol: str,
        entry_time: str,
        entry_price: float,
        entry_contracts: int,
        exit_time: str = "",
        exit_price: float = 0.0,
        exit_reason: str = "",
        pnl_dollar: float = 0.0,
        pnl_pct: float = 0.0,
        max_pnl_pct: float = 0.0,
        min_pnl_pct: float = 0.0,
        paper_mode: bool = False,
        status: str = "closed",
        **kwargs,
    ) -> None:
        """Record a completed trade. Automatically splits profit into capital + vault."""
        from project003.config import MANUAL_VAULT_PCT, ALGO_VAULT_PCT

        conn = self._get_conn()
        metadata = json.dumps({k: v for k, v in kwargs.items() if v is not None})

        # Compute vault split
        vault_pct = ALGO_VAULT_PCT if department == "algo" else MANUAL_VAULT_PCT
        if pnl_dollar > 0:
            pnl_to_vault = round(pnl_dollar * vault_pct / 100, 2)
            pnl_to_capital = round(pnl_dollar - pnl_to_vault, 2)
        else:
            # Losses come 100% from trading capital
            pnl_to_vault = 0.0
            pnl_to_capital = round(pnl_dollar, 2)

        # F23 fix (2026-05-14 audit): use explicit upsert instead of
        # INSERT OR REPLACE. The previous form would clobber every
        # column on a second call (e.g. retry / mid-trade amend),
        # blowing away entry-time market context. ON CONFLICT keeps
        # the original entry-time fields stable and only updates the
        # exit / P&L fields. Vault split is recomputed via the new
        # pnl_dollar so a real amendment still flows.
        try:
            conn.execute("""
                INSERT INTO trades (
                    trade_id, department, direction, option_symbol,
                    entry_time, entry_price, entry_contracts,
                    exit_time, exit_price, exit_reason,
                    pnl_dollar, pnl_pct, max_pnl_pct, min_pnl_pct,
                    pnl_to_capital, pnl_to_vault, vault_pct_used,
                    paper_mode, status, metadata,
                    tsla_price_at_entry, strike,
                    entry_fill_latency_ms, exit_fill_latency_ms,
                    entry_spread_pct, exit_spread_pct,
                    entry_bsm_edge, exit_bsm_edge,
                    day_prob, chop_gated, regime_at_entry,
                    regime_score_at_entry, flow_pct_at_entry, vol_proxy
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?, ?
                )
                ON CONFLICT(trade_id) DO UPDATE SET
                    exit_time = excluded.exit_time,
                    exit_price = excluded.exit_price,
                    exit_reason = excluded.exit_reason,
                    pnl_dollar = excluded.pnl_dollar,
                    pnl_pct = excluded.pnl_pct,
                    max_pnl_pct = excluded.max_pnl_pct,
                    min_pnl_pct = excluded.min_pnl_pct,
                    pnl_to_capital = excluded.pnl_to_capital,
                    pnl_to_vault = excluded.pnl_to_vault,
                    vault_pct_used = excluded.vault_pct_used,
                    status = excluded.status,
                    exit_fill_latency_ms = excluded.exit_fill_latency_ms,
                    exit_spread_pct = excluded.exit_spread_pct,
                    exit_bsm_edge = excluded.exit_bsm_edge
            """, (
                trade_id, department, direction, option_symbol,
                entry_time, entry_price, entry_contracts,
                exit_time, exit_price, exit_reason,
                pnl_dollar, pnl_pct, max_pnl_pct, min_pnl_pct,
                pnl_to_capital, pnl_to_vault, vault_pct,
                1 if paper_mode else 0, status, metadata,
                kwargs.get("tsla_price_at_entry"),
                kwargs.get("strike"),
                kwargs.get("entry_fill_latency_ms"),
                kwargs.get("exit_fill_latency_ms"),
                kwargs.get("entry_spread_pct"),
                kwargs.get("exit_spread_pct"),
                kwargs.get("entry_bsm_edge"),
                kwargs.get("exit_bsm_edge"),
                kwargs.get("day_prob"),
                1 if kwargs.get("chop_gated") else None,
                kwargs.get("regime_at_entry"),
                kwargs.get("regime_score_at_entry"),
                kwargs.get("flow_pct_at_entry"),
                kwargs.get("vol_proxy"),
            ))
            conn.commit()
            log.info("Recorded %s trade %s: %s $%.2f (%s)",
                     department, trade_id, option_symbol, pnl_dollar, exit_reason)
        except Exception:
            log.exception("Failed to record trade %s", trade_id)

    def record_event(self, trade_id: str, event_type: str, data: dict) -> None:
        """Record a trade event (fill, signal, snapshot)."""
        conn = self._get_conn()
        now = datetime.datetime.now(ET).isoformat()
        try:
            conn.execute(
                "INSERT INTO trade_events (trade_id, event_type, timestamp, data) VALUES (?, ?, ?, ?)",
                (trade_id, event_type, now, json.dumps(data)),
            )
            conn.commit()
        except Exception:
            log.exception("Failed to record event for %s", trade_id)

    # ── Query P&L ────────────────────────────────────────────

    def get_pnl_summary(self, department: Optional[str] = None,
                        paper: Optional[bool] = None) -> dict:
        """Get P&L summary for a department or overall."""
        conn = self._get_conn()
        where = ["status = 'closed'"]
        params = []
        if department:
            where.append("department = ?")
            params.append(department)
        if paper is not None:
            where.append("paper_mode = ?")
            params.append(1 if paper else 0)

        where_sql = " AND ".join(where)
        row = conn.execute(f"""
            SELECT
                COUNT(*) as total_trades,
                COALESCE(SUM(CASE WHEN pnl_dollar > 0 THEN 1 ELSE 0 END), 0) as wins,
                COALESCE(SUM(CASE WHEN pnl_dollar <= 0 THEN 1 ELSE 0 END), 0) as losses,
                COALESCE(SUM(pnl_dollar), 0) as total_pnl,
                COALESCE(AVG(pnl_dollar), 0) as avg_pnl,
                COALESCE(AVG(CASE WHEN pnl_dollar > 0 THEN pnl_dollar END), 0) as avg_win,
                COALESCE(AVG(CASE WHEN pnl_dollar <= 0 THEN pnl_dollar END), 0) as avg_loss,
                COALESCE(MAX(pnl_dollar), 0) as best_trade,
                COALESCE(MIN(pnl_dollar), 0) as worst_trade,
                COALESCE(MAX(max_pnl_pct), 0) as best_mfe_pct
            FROM trades WHERE {where_sql}
        """, params).fetchone()

        total = row["total_trades"] or 0
        wins = row["wins"] or 0
        losses = row["losses"] or 0
        win_rate = (wins / total * 100) if total > 0 else 0
        gross_wins = conn.execute(
            f"SELECT COALESCE(SUM(pnl_dollar), 0) FROM trades WHERE {where_sql} AND pnl_dollar > 0",
            params,
        ).fetchone()[0]
        gross_losses = abs(conn.execute(
            f"SELECT COALESCE(SUM(pnl_dollar), 0) FROM trades WHERE {where_sql} AND pnl_dollar <= 0",
            params,
        ).fetchone()[0])
        # Use a finite sentinel for "infinite" PF (wins but no losses) so the
        # JSON response stays serializable. UI treats 999.99 as "perfect record."
        if gross_losses > 0:
            pf = gross_wins / gross_losses
        elif gross_wins > 0:
            pf = 999.99
        else:
            pf = 0.0

        return {
            "total_trades": total,
            "wins": wins,
            "losses": losses,
            "win_rate": round(win_rate, 1),
            "total_pnl": round(row["total_pnl"], 2),
            "avg_pnl": round(row["avg_pnl"], 2),
            "avg_win": round(row["avg_win"], 2),
            "avg_loss": round(row["avg_loss"], 2),
            "profit_factor": round(pf, 2),
            "best_trade": round(row["best_trade"], 2),
            "worst_trade": round(row["worst_trade"], 2),
        }

    def get_daily_pnl(self, department: Optional[str] = None,
                      days: int = 30) -> list[dict]:
        """Get daily P&L for charting."""
        conn = self._get_conn()
        where = ["status = 'closed'"]
        params = []
        if department:
            where.append("department = ?")
            params.append(department)
        where_sql = " AND ".join(where)

        rows = conn.execute(f"""
            SELECT
                DATE(entry_time) as date,
                SUM(pnl_dollar) as pnl,
                COUNT(*) as trades
            FROM trades
            WHERE {where_sql}
            GROUP BY DATE(entry_time)
            ORDER BY date DESC
            LIMIT ?
        """, params + [days]).fetchall()

        return [{"date": r["date"], "pnl": round(r["pnl"], 2), "trades": r["trades"]}
                for r in reversed(rows)]

    def get_trades(self, department: Optional[str] = None,
                   limit: int = 50, offset: int = 0) -> list[dict]:
        """Get trade list for display."""
        conn = self._get_conn()
        where = []
        params = []
        if department:
            where.append("department = ?")
            params.append(department)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = conn.execute(f"""
            SELECT * FROM trades
            {where_sql}
            ORDER BY entry_time DESC
            LIMIT ? OFFSET ?
        """, params + [limit, offset]).fetchall()

        return [dict(r) for r in rows]

    def get_trade_events(self, trade_id: str) -> list[dict]:
        """Get all events for a trade."""
        conn = self._get_conn()
        rows = conn.execute(
            "SELECT * FROM trade_events WHERE trade_id = ? ORDER BY timestamp",
            (trade_id,),
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("data"):
                try:
                    d["data"] = json.loads(d["data"])
                except Exception:
                    pass
            result.append(d)
        return result

    def get_trade(self, trade_id: str) -> Optional[dict]:
        """Get a single trade by ID."""
        conn = self._get_conn()
        row = conn.execute(
            "SELECT * FROM trades WHERE trade_id = ?", (trade_id,),
        ).fetchone()
        if row:
            d = dict(row)
            d["events"] = self.get_trade_events(trade_id)
            return d
        return None

    def get_today_trade_count(self, department: Optional[str] = None) -> int:
        """How many trades today (for PDT tracking)."""
        conn = self._get_conn()
        today = datetime.datetime.now(ET).strftime("%Y-%m-%d")
        where = ["DATE(entry_time) = ?", "paper_mode = 0"]
        params = [today]
        if department:
            where.append("department = ?")
            params.append(department)
        where_sql = " AND ".join(where)
        return conn.execute(
            f"SELECT COUNT(*) FROM trades WHERE {where_sql}", params,
        ).fetchone()[0]

    # ── Paper capital tracking ───────────────────────────────

    def get_paper_capital(self) -> dict:
        """Get current paper capital for each department.

        Starting capital: $4,000
          Manual allocation: $1,000
          Algo allocation:   $3,000

        With compounding, realized P&L adds to available capital.
        """
        from project003.config import (
            PAPER_STARTING_CAPITAL, PAPER_MANUAL_ALLOCATION,
            PAPER_ALGO_ALLOCATION, PAPER_COMPOUNDING,
        )

        conn = self._get_conn()

        from project003.config import MANUAL_VAULT_PCT, ALGO_VAULT_PCT

        def _dept_capital_and_vault(dept: str, paper: int) -> tuple:
            """Returns (capital_pnl, vault_total) for a department."""
            row = conn.execute(
                "SELECT COALESCE(SUM(pnl_to_capital), 0), COALESCE(SUM(pnl_to_vault), 0) "
                "FROM trades WHERE department=? AND paper_mode=? AND status='closed'",
                (dept, paper),
            ).fetchone()
            return row[0], row[1]

        # Paper
        pm_cap_pnl, pm_vault = _dept_capital_and_vault("manual", 1)
        pa_cap_pnl, pa_vault = _dept_capital_and_vault("algo", 1)

        if PAPER_COMPOUNDING:
            paper_manual_cap = PAPER_MANUAL_ALLOCATION + pm_cap_pnl
            paper_algo_cap = PAPER_ALGO_ALLOCATION + pa_cap_pnl
        else:
            paper_manual_cap = PAPER_MANUAL_ALLOCATION
            paper_algo_cap = PAPER_ALGO_ALLOCATION

        # Real
        rm_cap_pnl, rm_vault = _dept_capital_and_vault("manual", 0)
        ra_cap_pnl, ra_vault = _dept_capital_and_vault("algo", 0)

        return {
            "starting_capital": PAPER_STARTING_CAPITAL,
            "paper": {
                "total": round(PAPER_STARTING_CAPITAL + pm_cap_pnl + pa_cap_pnl + pm_vault + pa_vault, 2),
                "manual": {
                    "allocation": PAPER_MANUAL_ALLOCATION,
                    "trading_capital": round(max(paper_manual_cap, 0), 2),
                    "vault": round(pm_vault, 2),
                    "total": round(max(paper_manual_cap, 0) + pm_vault, 2),
                    "vault_pct": MANUAL_VAULT_PCT,
                },
                "algo": {
                    "allocation": PAPER_ALGO_ALLOCATION,
                    "trading_capital": round(max(paper_algo_cap, 0), 2),
                    "vault": round(pa_vault, 2),
                    "total": round(max(paper_algo_cap, 0) + pa_vault, 2),
                    "vault_pct": ALGO_VAULT_PCT,
                },
            },
            "real": {
                "total": round(rm_cap_pnl + ra_cap_pnl + rm_vault + ra_vault, 2),
                "manual": {
                    "trading_capital": round(rm_cap_pnl, 2),
                    "vault": round(rm_vault, 2),
                },
                "algo": {
                    "trading_capital": round(ra_cap_pnl, 2),
                    "vault": round(ra_vault, 2),
                },
            },
            "compounding": PAPER_COMPOUNDING,
        }


# ── Per-mode singleton ───────────────────────────────────────
# Paper and cash get physically distinct DB files. Each one keeps its own
# AccountingDB instance so the connection pool and WAL are isolated.

_db_by_mode: dict[str, AccountingDB] = {}


def get_db() -> AccountingDB:
    suffix = _state_paths.mode_suffix()
    inst = _db_by_mode.get(suffix)
    if inst is None:
        inst = AccountingDB(_state_paths.accounting_db())
        _db_by_mode[suffix] = inst
    return inst


def _reset_cache() -> None:
    _db_by_mode.clear()


_state_paths.register_invalidator(_reset_cache)


# ── Trade Recorder — captures everything in real-time ────────

class TradeRecorder:
    """Records every detail of a trade as it happens.

    Created at entry, closed at exit. Writes events to the DB
    at each step so data is never lost even if the system crashes.

    Usage:
        recorder = TradeRecorder("manual", trade_id, osi, direction)
        recorder.record_market_snapshot(...)
        recorder.record_entry_decision(...)
        recorder.record_negotiation_step(...)
        recorder.record_entry_fill(...)
        recorder.record_exit_signal(...)
        recorder.record_exit_fill(...)
        recorder.finalize(...)
    """

    def __init__(self, department: str, trade_id: str,
                 option_symbol: str, direction: str):
        self.department = department
        self.trade_id = trade_id
        self.option_symbol = option_symbol
        self.direction = direction
        self._db = get_db()

    def record_market_snapshot(self, **kwargs):
        """Capture market state at decision time."""
        self._db.record_event(self.trade_id, "market_snapshot", {
            "tsla_price": kwargs.get("tsla_price"),
            "tsla_bid": kwargs.get("tsla_bid"),
            "tsla_ask": kwargs.get("tsla_ask"),
            "gap_pct": kwargs.get("gap_pct"),
            "option_bid": kwargs.get("option_bid"),
            "option_ask": kwargs.get("option_ask"),
            "option_mid": kwargs.get("option_mid"),
            "option_spread": kwargs.get("option_spread"),
            "option_spread_pct": kwargs.get("option_spread_pct"),
            "bsm_fair_value": kwargs.get("bsm_fair_value"),
            "bsm_delta": kwargs.get("bsm_delta"),
            "bsm_iv": kwargs.get("bsm_iv"),
            "bsm_edge": kwargs.get("bsm_edge"),
            "bsm_recommended_limit": kwargs.get("bsm_recommended_limit"),
            "regime": kwargs.get("regime"),
            "regime_score": kwargs.get("regime_score"),
            "flow_pct_2m": kwargs.get("flow_pct_2m"),
            "flow_pct_today": kwargs.get("flow_pct_today"),
            "option_flow_pct": kwargs.get("option_flow_pct"),
        })

    def record_entry_decision(self, **kwargs):
        """Capture why we decided to enter and at what price."""
        self._db.record_event(self.trade_id, "entry_decision", {
            "try_price": kwargs.get("try_price"),
            "aggressive_price": kwargs.get("aggressive_price"),
            "bsm_fair_value": kwargs.get("bsm_fair_value"),
            "bid": kwargs.get("bid"),
            "ask": kwargs.get("ask"),
            "mid": kwargs.get("mid"),
            "contracts": kwargs.get("contracts"),
            "position_pct": kwargs.get("position_pct"),
            "buying_power": kwargs.get("buying_power"),
            "urgency": kwargs.get("urgency"),
            # Algo-specific
            "day_prob": kwargs.get("day_prob"),
            "chop_gated": kwargs.get("chop_gated"),
            "classifier_features": kwargs.get("classifier_features"),
        })

    def record_negotiation_step(self, step_data: dict):
        """Capture each negotiation ladder step."""
        self._db.record_event(self.trade_id, "negotiation_step", step_data)

    def record_entry_fill(self, **kwargs):
        """Capture the actual fill."""
        self._db.record_event(self.trade_id, "entry_fill", {
            "filled_price": kwargs.get("filled_price"),
            "filled_qty": kwargs.get("filled_qty"),
            "order_id": kwargs.get("order_id"),
            "latency_ms": kwargs.get("latency_ms"),
            "phase": kwargs.get("phase"),
            "slippage_vs_mid": kwargs.get("slippage_vs_mid"),
            "slippage_vs_bsm": kwargs.get("slippage_vs_bsm"),
        })

    def record_exit_signal(self, **kwargs):
        """Capture when the exit engine fires a signal."""
        self._db.record_event(self.trade_id, "exit_signal", {
            "tranche": kwargs.get("tranche"),
            "reason": kwargs.get("reason"),
            "pnl_pct": kwargs.get("pnl_pct"),
            "max_pnl_pct": kwargs.get("max_pnl_pct"),
            "floor_level": kwargs.get("floor_level"),
            "option_bid": kwargs.get("option_bid"),
            "option_ask": kwargs.get("option_ask"),
            "option_mid": kwargs.get("option_mid"),
            "bsm_fair_value": kwargs.get("bsm_fair_value"),
            "regime": kwargs.get("regime"),
            "regime_score": kwargs.get("regime_score"),
            "time_in_trade_s": kwargs.get("time_in_trade_s"),
        })

    def record_exit_fill(self, **kwargs):
        """Capture the exit fill details."""
        self._db.record_event(self.trade_id, "exit_fill", {
            "tranche": kwargs.get("tranche"),
            "reason": kwargs.get("reason"),
            "filled_price": kwargs.get("filled_price"),
            "filled_qty": kwargs.get("filled_qty"),
            "order_id": kwargs.get("order_id"),
            "latency_ms": kwargs.get("latency_ms"),
            "phase": kwargs.get("phase"),
            "slippage_vs_mid": kwargs.get("slippage_vs_mid"),
            "slippage_vs_bsm": kwargs.get("slippage_vs_bsm"),
            "exit_urgency": kwargs.get("exit_urgency"),
            "momentum_tripped": kwargs.get("momentum_tripped"),
        })

    def record_tick_snapshot(self, **kwargs):
        """Periodic snapshot during trade (every ~30s) for post-trade analysis."""
        self._db.record_event(self.trade_id, "tick_snapshot", {
            "option_mid": kwargs.get("option_mid"),
            "option_bid": kwargs.get("option_bid"),
            "option_ask": kwargs.get("option_ask"),
            "pnl_pct": kwargs.get("pnl_pct"),
            "max_pnl_pct": kwargs.get("max_pnl_pct"),
            "floor_a": kwargs.get("floor_a"),
            "floor_b": kwargs.get("floor_b"),
            "regime": kwargs.get("regime"),
            "regime_score": kwargs.get("regime_score"),
            "tsla_price": kwargs.get("tsla_price"),
        })

    def finalize(self, **kwargs):
        """Close the trade record with final summary."""
        self._db.record_trade(
            trade_id=self.trade_id,
            department=self.department,
            direction=self.direction,
            option_symbol=self.option_symbol,
            entry_time=kwargs.get("entry_time", ""),
            entry_price=kwargs.get("entry_price", 0),
            entry_contracts=kwargs.get("entry_contracts", 0),
            exit_time=kwargs.get("exit_time", ""),
            exit_price=kwargs.get("exit_price", 0),
            exit_reason=kwargs.get("exit_reason", ""),
            pnl_dollar=kwargs.get("pnl_dollar", 0),
            pnl_pct=kwargs.get("pnl_pct", 0),
            max_pnl_pct=kwargs.get("max_pnl_pct", 0),
            min_pnl_pct=kwargs.get("min_pnl_pct", 0),
            paper_mode=kwargs.get("paper_mode", False),
            status=kwargs.get("status", "closed"),
            **{k: v for k, v in kwargs.items() if k not in (
                "entry_time", "entry_price", "entry_contracts",
                "exit_time", "exit_price", "exit_reason",
                "pnl_dollar", "pnl_pct", "max_pnl_pct", "min_pnl_pct",
                "paper_mode", "status",
            )},
        )
