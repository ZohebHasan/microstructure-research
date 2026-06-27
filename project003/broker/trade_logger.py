"""Comprehensive trade logger — captures every detail for post-trade analysis.

Records to SQLite (trade_log.db) independently of the accounting system.
Designed for model performance validation: slippage, fill quality, latency,
signal accuracy, and dataset generation for future model training.

Tables:
  model_trades    — one row per trade with all metrics
  model_ticks     — every tick during a trade (option mid, TSLA price, P&L)
  model_signals   — every entry/exit signal with features
  model_fills     — every order fill with execution quality
  model_datasets  — daily aggregated features for model retraining
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional
import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
from project003 import state_paths as _state_paths  # noqa: E402


class TradeLogDB:
    """Path is required — callers obtain it via state_paths.trade_log_db()
    so paper and live point at distinct files."""

    def __init__(self, path: Path):
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(str(self._path), check_same_thread=False)
            self._local.conn.row_factory = sqlite3.Row
            self._local.conn.execute("PRAGMA journal_mode=WAL")
            self._local.conn.execute("PRAGMA synchronous=NORMAL")
            # F-DB-004: ride out short lock contention.
            self._local.conn.execute("PRAGMA busy_timeout = 5000")
            # F-DB-013 deferred: see note in broker/accounting.py.
        return self._local.conn

    def _init_db(self):
        c = self._conn()
        c.executescript("""
        CREATE TABLE IF NOT EXISTS model_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT UNIQUE NOT NULL,
            model TEXT NOT NULL,
            date TEXT NOT NULL,
            direction TEXT NOT NULL,
            option_symbol TEXT NOT NULL,
            strike REAL,

            -- Timing
            signal_time TEXT,
            entry_time TEXT,
            exit_time TEXT,
            time_in_trade_s REAL,

            -- Entry
            entry_price REAL,
            entry_bid REAL,
            entry_ask REAL,
            entry_mid REAL,
            entry_bsm_fv REAL,
            entry_contracts INTEGER,
            entry_fill_latency_ms REAL,
            entry_slippage_vs_mid REAL,
            entry_slippage_vs_fv REAL,
            entry_spread_pct REAL,
            entry_negotiation_steps INTEGER,
            entry_final_phase TEXT,

            -- Exit
            exit_price REAL,
            exit_bid REAL,
            exit_ask REAL,
            exit_mid REAL,
            exit_bsm_fv REAL,
            exit_reason TEXT,
            exit_fill_latency_ms REAL,
            exit_slippage_vs_mid REAL,
            exit_slippage_vs_fv REAL,
            exit_spread_pct REAL,
            exit_negotiation_steps INTEGER,
            exit_final_phase TEXT,
            exit_urgency TEXT,

            -- P&L
            pnl_dollar REAL DEFAULT 0,
            pnl_pct REAL DEFAULT 0,
            mfe_pct REAL DEFAULT 0,
            mae_pct REAL DEFAULT 0,
            mfe_dollar REAL DEFAULT 0,
            mae_dollar REAL DEFAULT 0,

            -- Market Context at Entry
            tsla_price_at_entry REAL,
            tsla_bid_at_entry REAL,
            tsla_ask_at_entry REAL,
            gap_pct REAL,
            regime TEXT,
            regime_score REAL,
            flow_pct REAL,
            flow_pct_today REAL,
            atm_iv REAL,
            atm_gamma REAL,
            session_volume_ratio REAL,
            l2_pressure REAL,

            -- Model-Specific (model001)
            day_prob REAL,
            chop_gated INTEGER,
            vol_proxy REAL,
            exit_stage TEXT,

            -- Model-Specific (model001)
            v1_long_prob REAL,
            v1_short_prob REAL,
            mega_long_prob REAL,
            mega_short_prob REAL,
            flex_agreement INTEGER,
            flex_window INTEGER,
            minute_of_day REAL,

            -- Sizing
            paper_bp_before REAL,
            paper_bp_after REAL,
            sizing_method TEXT,

            -- Status
            paper_mode INTEGER DEFAULT 1,
            status TEXT DEFAULT 'open',

            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS model_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            seconds_in_trade REAL,
            option_mid REAL,
            option_bid REAL,
            option_ask REAL,
            tsla_mid REAL,
            pnl_pct REAL,
            pnl_dollar REAL,
            max_pnl_pct REAL,
            regime TEXT,
            l2_pressure REAL,
            flow_pct REAL,
            FOREIGN KEY (trade_id) REFERENCES model_trades(trade_id)
        );

        CREATE TABLE IF NOT EXISTS model_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            signal_type TEXT NOT NULL,
            direction TEXT,
            fired INTEGER DEFAULT 0,
            reason TEXT,
            features TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS model_fills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_id TEXT NOT NULL,
            fill_type TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            broker TEXT,
            order_id TEXT,
            side TEXT,
            qty INTEGER,
            price REAL,
            bid_at_fill REAL,
            ask_at_fill REAL,
            mid_at_fill REAL,
            bsm_fv_at_fill REAL,
            slippage_vs_mid REAL,
            slippage_vs_fv REAL,
            latency_ms REAL,
            phase TEXT,
            steps INTEGER,
            urgency TEXT,
            FOREIGN KEY (trade_id) REFERENCES model_trades(trade_id)
        );

        CREATE TABLE IF NOT EXISTS model_datasets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            model TEXT NOT NULL,
            trades_taken INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            losses INTEGER DEFAULT 0,
            total_pnl REAL DEFAULT 0,
            avg_entry_slippage REAL,
            avg_exit_slippage REAL,
            avg_fill_latency_ms REAL,
            avg_spread_pct REAL,
            market_regime TEXT,
            gap_pct REAL,
            session_volume REAL,
            features TEXT,
            created_at TEXT DEFAULT (datetime('now')),
            UNIQUE(date, model)
        );

        CREATE TABLE IF NOT EXISTS capital_injections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            model TEXT NOT NULL,
            amount REAL NOT NULL,           -- signed: positive=injection, negative=withdrawal
            balance_before REAL NOT NULL,
            balance_after REAL NOT NULL,
            reason TEXT,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_trades_model ON model_trades(model);
        CREATE INDEX IF NOT EXISTS idx_trades_date ON model_trades(date);
        CREATE INDEX IF NOT EXISTS idx_ticks_trade ON model_ticks(trade_id);
        CREATE INDEX IF NOT EXISTS idx_signals_model ON model_signals(model, timestamp);
        CREATE INDEX IF NOT EXISTS idx_fills_trade ON model_fills(trade_id);
        CREATE INDEX IF NOT EXISTS idx_datasets_date ON model_datasets(date, model);
        CREATE INDEX IF NOT EXISTS idx_inj_model ON capital_injections(model, timestamp);
        """)
        c.commit()

    def reset_state(self) -> None:
        """Truncate all trade-log tables. Paper-mode daily-reset only.

        Wipes `model_trades`, `model_ticks`, `model_signals`,
        `model_fills`, `model_datasets`, `capital_injections`. Callers
        verify a flat system before calling; this method only enforces
        the paper-mode guard. Used by `services/paper_daily_reset.py`.
        """
        from project003 import state_paths
        if state_paths.mode_suffix() != "paper":
            raise RuntimeError(
                "TradeLogDB.reset_state called outside paper mode"
            )
        c = self._conn()
        for tbl in ("model_ticks", "model_fills", "model_signals",
                    "model_datasets", "capital_injections",
                    "model_trades"):
            c.execute(f"DELETE FROM {tbl}")
        c.commit()

    def record_capital_injection(self, model: str, amount: float,
                                  balance_before: float, balance_after: float,
                                  reason: str = "") -> None:
        """Log a capital injection / withdrawal / reset.
        amount can be negative (withdrawal). reason is free-form text."""
        now = datetime.datetime.now(ET).isoformat()
        c = self._conn()
        c.execute(
            "INSERT INTO capital_injections "
            "(timestamp, model, amount, balance_before, balance_after, reason) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (now, model, float(amount), float(balance_before),
             float(balance_after), reason),
        )
        c.commit()

    def get_capital_injections(self, model: str, limit: int = 50) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT timestamp, amount, balance_before, balance_after, reason "
            "FROM capital_injections WHERE model = ? "
            "ORDER BY id DESC LIMIT ?",
            (model, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def latest_capital_injection(self, model: str) -> dict | None:
        c = self._conn()
        row = c.execute(
            "SELECT timestamp, balance_after FROM capital_injections "
            "WHERE model = ? ORDER BY id DESC LIMIT 1",
            (model,),
        ).fetchone()
        return dict(row) if row else None

    def record_trade_open(self, trade_id: str, model: str, **kwargs) -> None:
        # F23 fix (2026-05-14 audit): use explicit upsert that preserves
        # original entry context on retries instead of INSERT OR REPLACE.
        now = datetime.datetime.now(ET)
        c = self._conn()
        fields = {
            "trade_id": trade_id,
            "model": model,
            "date": now.strftime("%Y-%m-%d"),
            "status": "open",
            **kwargs,
        }
        cols = ", ".join(fields.keys())
        placeholders = ", ".join(["?"] * len(fields))
        # Use INSERT OR IGNORE then UPDATE — the IGNORE keeps the
        # original row's signal_time, paper_bp_before, etc. intact;
        # the UPDATE refreshes any operationally-changing fields the
        # caller passed (e.g. entry_price after fill confirmation).
        c.execute(f"INSERT OR IGNORE INTO model_trades ({cols}) VALUES ({placeholders})",
                  list(fields.values()))
        # Only UPDATE non-identifying fields; never touch trade_id /
        # model / date.
        if c.execute("SELECT changes()").fetchone()[0] == 0:
            # Row existed; update mutable fields.
            mutable = {k: v for k, v in fields.items()
                       if k not in ("trade_id", "model", "date")}
            if mutable:
                sets = ", ".join(f"{k} = ?" for k in mutable)
                vals = list(mutable.values()) + [trade_id]
                c.execute(f"UPDATE model_trades SET {sets} WHERE trade_id = ?",
                          vals)
        c.commit()

    def mark_trade_orphan(self, trade_id: str, reason: str = "") -> None:
        """F27 fix (2026-05-14 audit): caller couldn't successfully
        write the position registry after a fill — mark the trade_log
        row as orphan so dashboard counts + analytics don't treat it
        as a normal open trade. Operator must reconcile manually."""
        c = self._conn()
        c.execute(
            "UPDATE model_trades SET status = 'orphan', "
            "exit_reason = COALESCE(exit_reason, '') || ? "
            "WHERE trade_id = ? AND status = 'open'",
            (f"|orphan_registry_write_failed:{reason}", trade_id),
        )
        c.commit()

    def record_trade_close(self, trade_id: str, **kwargs) -> None:
        c = self._conn()
        sets = ", ".join(f"{k} = ?" for k in kwargs)
        vals = list(kwargs.values()) + [trade_id]
        c.execute(f"UPDATE model_trades SET {sets}, status = 'closed' WHERE trade_id = ?", vals)
        c.commit()

    def record_tick(self, trade_id: str, **kwargs) -> None:
        c = self._conn()
        fields = {"trade_id": trade_id, **kwargs}
        cols = ", ".join(fields.keys())
        placeholders = ", ".join(["?"] * len(fields))
        c.execute(f"INSERT INTO model_ticks ({cols}) VALUES ({placeholders})",
                  list(fields.values()))
        c.commit()

    def record_signal(self, model: str, signal_type: str, **kwargs) -> None:
        now = datetime.datetime.now(ET).isoformat()
        c = self._conn()
        features_json = json.dumps(kwargs.pop("features", {}))
        fields = {
            "model": model, "signal_type": signal_type,
            "timestamp": now, "features": features_json, **kwargs,
        }
        cols = ", ".join(fields.keys())
        placeholders = ", ".join(["?"] * len(fields))
        c.execute(f"INSERT INTO model_signals ({cols}) VALUES ({placeholders})",
                  list(fields.values()))
        c.commit()

    def record_fill(self, trade_id: str, fill_type: str, **kwargs) -> None:
        now = datetime.datetime.now(ET).isoformat()
        c = self._conn()
        fields = {
            "trade_id": trade_id, "fill_type": fill_type,
            "timestamp": now, **kwargs,
        }
        cols = ", ".join(fields.keys())
        placeholders = ", ".join(["?"] * len(fields))
        c.execute(f"INSERT INTO model_fills ({cols}) VALUES ({placeholders})",
                  list(fields.values()))
        c.commit()

    def update_daily_dataset(self, date: str, model: str, **kwargs) -> None:
        c = self._conn()
        features_json = json.dumps(kwargs.pop("features", {}))
        existing = c.execute(
            "SELECT id FROM model_datasets WHERE date = ? AND model = ?",
            [date, model]
        ).fetchone()
        if existing:
            sets = ", ".join(f"{k} = ?" for k in kwargs)
            vals = list(kwargs.values()) + [features_json, date, model]
            c.execute(f"UPDATE model_datasets SET {sets}, features = ? WHERE date = ? AND model = ?", vals)
        else:
            fields = {"date": date, "model": model, "features": features_json, **kwargs}
            cols = ", ".join(fields.keys())
            placeholders = ", ".join(["?"] * len(fields))
            c.execute(f"INSERT INTO model_datasets ({cols}) VALUES ({placeholders})",
                      list(fields.values()))
        c.commit()

    # ── Query Methods ──

    def get_trades(self, model: str = None, limit: int = 50, status: str = None) -> list[dict]:
        c = self._conn()
        q = "SELECT * FROM model_trades WHERE 1=1"
        params = []
        if model:
            q += " AND model = ?"
            params.append(model)
        if status:
            q += " AND status = ?"
            params.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = c.execute(q, params).fetchall()
        return [dict(r) for r in rows]

    def get_trade(self, trade_id: str) -> Optional[dict]:
        c = self._conn()
        row = c.execute("SELECT * FROM model_trades WHERE trade_id = ?", [trade_id]).fetchone()
        if not row:
            return None
        trade = dict(row)
        trade["ticks"] = [dict(r) for r in c.execute(
            "SELECT * FROM model_ticks WHERE trade_id = ? ORDER BY seconds_in_trade", [trade_id]
        ).fetchall()]
        trade["fills"] = [dict(r) for r in c.execute(
            "SELECT * FROM model_fills WHERE trade_id = ? ORDER BY timestamp", [trade_id]
        ).fetchall()]
        return trade

    def get_model_summary(self, model: str, date_iso: Optional[str] = None) -> dict:
        """Aggregate stats for `model`. If `date_iso` is given (YYYY-MM-DD),
        restrict to closed trades on that date — used by the page-top
        "today" KPIs which previously summed every closed trade ever."""
        c = self._conn()
        if date_iso:
            trades = c.execute(
                "SELECT * FROM model_trades WHERE model = ? AND status = 'closed' "
                "AND date = ?",
                [model, date_iso],
            ).fetchall()
        else:
            trades = c.execute(
                "SELECT * FROM model_trades WHERE model = ? AND status = 'closed'",
                [model],
            ).fetchall()
        if not trades:
            return {"trades": 0, "wins": 0, "losses": 0, "win_rate": 0,
                    "total_pnl": 0, "avg_pnl": 0, "best": 0, "worst": 0,
                    "profit_factor": 0, "avg_slippage": 0, "avg_latency": 0}

        pnls = [r["pnl_dollar"] for r in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        slippages = [r["entry_slippage_vs_mid"] for r in trades if r["entry_slippage_vs_mid"] is not None]
        latencies = [r["entry_fill_latency_ms"] for r in trades if r["entry_fill_latency_ms"] is not None]

        total_win = sum(wins) if wins else 0
        total_loss = abs(sum(losses)) if losses else 0

        return {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0,
            "total_pnl": round(sum(pnls), 2),
            "avg_pnl": round(sum(pnls) / len(pnls), 2) if pnls else 0,
            "best": round(max(pnls), 2) if pnls else 0,
            "worst": round(min(pnls), 2) if pnls else 0,
            "profit_factor": (
                round(total_win / total_loss, 2) if total_loss > 0
                else (999.99 if total_win > 0 else 0.0)
            ),
            "avg_slippage": round(sum(slippages) / len(slippages), 4) if slippages else 0,
            "avg_latency": round(sum(latencies) / len(latencies), 1) if latencies else 0,
        }

    def get_signals(self, model: str, limit: int = 100) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT * FROM model_signals WHERE model = ? ORDER BY timestamp DESC LIMIT ?",
            [model, limit]
        ).fetchall()
        return [dict(r) for r in rows]

    def get_daily_datasets(self, model: str, days: int = 30) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT * FROM model_datasets WHERE model = ? ORDER BY date DESC LIMIT ?",
            [model, days]
        ).fetchall()
        return [dict(r) for r in rows]

    def get_daily_pnl_today(self, model: str, date_iso: str) -> float:
        """Sum of pnl_dollar for closed trades for `model` on `date_iso`.
        Used by the live-trading daily-loss circuit breaker."""
        c = self._conn()
        row = c.execute(
            "SELECT COALESCE(SUM(pnl_dollar), 0) FROM model_trades "
            "WHERE model = ? AND date = ? AND status = 'closed' AND paper_mode = 0",
            [model, date_iso],
        ).fetchone()
        return float(row[0] or 0.0)

    def get_daily_capital_used(self, model: str, date_iso: str) -> float:
        """Sum of entry-side capital deployed by `model` on `date_iso`
        (entry_price × entry_contracts × 100). Counts BOTH open and
        closed trades — the cap is a per-day-deployed limit, so closing
        a position doesn't free its slot. Used by the header to display
        overdraft when daily deployed capital exceeds the per-desk cap.
        """
        c = self._conn()
        row = c.execute(
            "SELECT COALESCE(SUM(entry_price * entry_contracts * 100), 0) "
            "FROM model_trades "
            "WHERE model = ? AND date = ? AND paper_mode = 0",
            [model, date_iso],
        ).fetchone()
        return float(row[0] or 0.0)


# Per-mode singleton — paper and cash write to separate files.
_db_by_mode: dict[str, TradeLogDB] = {}


def get_trade_log_db() -> TradeLogDB:
    suffix = _state_paths.mode_suffix()
    inst = _db_by_mode.get(suffix)
    if inst is None:
        inst = TradeLogDB(_state_paths.trade_log_db())
        _db_by_mode[suffix] = inst
    return inst


def _reset_cache() -> None:
    _db_by_mode.clear()


_state_paths.register_invalidator(_reset_cache)
