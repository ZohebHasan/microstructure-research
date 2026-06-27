"""Model 002 Shadow tracker — paper-trades EVERY m002 signal to measure
true OOS WR/PnL without the T+1 settled-cash throttle.

ISOLATION GUARANTEE:
  - No broker orders fired
  - No allocator state touched
  - No position registry writes
  - Dedicated SQLite (project003/runtime/m002_shadow.db)
  - Failure here never blocks production paths (all hooks fire-and-forget)

How it works:
  1. m002's submit_entry calls `log_signal()` BEFORE the capital check.
     Every signal the model wanted to fire is recorded — even ones the
     real allocator refused for `insufficient_settled_cash`.
  2. At signal time: snapshot stock price, pick ATM 0DTE strike,
     look up that option's live bid/ask from market_stream cache,
     write a shadow trade row with status='open'.
  3. An option callback registered with market_stream fires on every
     option price tick. For each open shadow trade, apply the same
     cascade exit logic as production m002 (target1=10%, target2=80%,
     stop=-15%, trail=-5pp, timeout=120 min).
  4. When cascade fires (or timeout), capture exit bid + final PnL,
     write to DB.

Read the results: /api/m002/shadow/summary returns WR, PnL, trade count.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import threading
import time
import traceback
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from project003 import state_paths as _state_paths

ET = ZoneInfo("America/New_York")

# Cascade exit thresholds (mirror m002 production)
CASCADE_T1_PCT = 10.0
CASCADE_T2_PCT = 80.0
CASCADE_STOP_PCT = 15.0
CASCADE_TRAIL_PCT = 5.0
CASCADE_TIMEOUT_S = 120 * 60

_DB_PATH = _state_paths._RUNTIME / "m002_shadow.db"

_lock = threading.Lock()
_open_trades: dict[int, dict] = {}   # trade_id → state
_next_id = 1


def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(str(_DB_PATH), timeout=5.0)
    c.row_factory = sqlite3.Row
    return c


def init_db() -> None:
    """Create the shadow trades table if missing. Idempotent."""
    _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = _conn()
    try:
        c.execute("""
            CREATE TABLE IF NOT EXISTS shadow_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                signal_time TEXT NOT NULL,
                direction TEXT NOT NULL,
                score REAL,
                tsla_at_entry REAL,
                osi TEXT NOT NULL,
                entry_ask REAL NOT NULL,
                entry_bid REAL,
                exit_time TEXT,
                exit_bid REAL,
                exit_ask REAL,
                minutes_held REAL,
                mfe_pct REAL DEFAULT 0,
                mae_pct REAL DEFAULT 0,
                pnl_pct REAL,
                exit_reason TEXT,
                status TEXT NOT NULL DEFAULT 'open'
            )
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_shadow_signal_time
            ON shadow_trades(signal_time)
        """)
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_shadow_status
            ON shadow_trades(status)
        """)
        c.commit()
    finally:
        c.close()


def _atm_strike(tsla_price: float) -> float:
    """Round to nearest $2.5 increment (TSLA 0DTE standard)."""
    return round(tsla_price / 2.5) * 2.5


def _osi_for(direction: str, tsla_price: float, exp_date: dt.date) -> str:
    """Build OSI symbol for ATM 0DTE.
      TSLA<YYMMDD><C|P><STRIKE*1000 padded to 8 digits>"""
    side = "C" if direction == "long" else "P"
    strike = _atm_strike(tsla_price)
    yymmdd = exp_date.strftime("%y%m%d")
    return f"TSLA{yymmdd}{side}{int(strike * 1000):08d}"


def _today_exp() -> dt.date:
    """0DTE = today's date in ET."""
    return dt.datetime.now(ET).date()


def log_signal(direction: str, score: Optional[float] = None,
               source: str = "model002") -> Optional[int]:
    """Fire-and-forget hook called from m002 submit_entry. Returns the
    new shadow trade id or None if shadow trade couldn't be created
    (e.g., no live quote available for the ATM option)."""
    try:
        from project003.data import market_stream

        state = market_stream.get_state()
        tsla = state.get("tsla_mid")
        if not tsla or tsla <= 0:
            return None

        exp = _today_exp()
        osi = _osi_for(direction, float(tsla), exp)

        with market_stream._option_quotes_lock:
            q = market_stream._option_quotes.get(osi, {}) or {}
        bid = float(q.get("bid", 0) or 0)
        ask = float(q.get("ask", 0) or 0)
        if ask <= 0:
            # Try next strike up/down — sometimes ATM isn't subscribed.
            for off in (2.5, -2.5, 5.0, -5.0):
                strike = _atm_strike(float(tsla)) + off
                alt_osi = osi.replace(
                    f"{int(_atm_strike(float(tsla)) * 1000):08d}",
                    f"{int(strike * 1000):08d}",
                )
                with market_stream._option_quotes_lock:
                    q2 = market_stream._option_quotes.get(alt_osi, {}) or {}
                bid = float(q2.get("bid", 0) or 0)
                ask = float(q2.get("ask", 0) or 0)
                if ask > 0:
                    osi = alt_osi
                    break
        if ask <= 0:
            return None  # no quote, skip silently

        now_iso = dt.datetime.now(ET).isoformat()
        init_db()   # idempotent; ensures table exists if start() wasn't called
        c = _conn()
        try:
            cur = c.execute("""
                INSERT INTO shadow_trades
                  (signal_time, direction, score, tsla_at_entry,
                   osi, entry_ask, entry_bid, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'open')
            """, (now_iso, direction, score, float(tsla), osi, ask, bid))
            c.commit()
            trade_id = cur.lastrowid
        finally:
            c.close()

        # Add to in-memory state for tick-driven cascade replay
        with _lock:
            _open_trades[trade_id] = {
                "id": trade_id,
                "osi": osi,
                "direction": direction,
                "entry_ask": ask,
                "entry_epoch": time.time(),
                "target1_armed": False,
                "peak_pct": 0.0,
                "mfe_pct": 0.0,
                "mae_pct": 0.0,
            }
        return trade_id
    except Exception:
        # NEVER let shadow break production
        try:
            traceback.print_exc()
        except Exception:
            pass
        return None


def _close_trade(trade_id: int, exit_reason: str,
                 exit_bid: float, exit_ask: float, pnl_pct: float) -> None:
    """Mark trade closed in DB + drop from open list."""
    with _lock:
        state = _open_trades.pop(trade_id, None)
    if state is None:
        return
    minutes = (time.time() - state["entry_epoch"]) / 60.0
    now_iso = dt.datetime.now(ET).isoformat()
    try:
        c = _conn()
        c.execute("""
            UPDATE shadow_trades SET
              exit_time=?, exit_bid=?, exit_ask=?,
              minutes_held=?, mfe_pct=?, mae_pct=?,
              pnl_pct=?, exit_reason=?, status='closed'
            WHERE id=?
        """, (now_iso, exit_bid, exit_ask, minutes,
              state["mfe_pct"], state["mae_pct"],
              pnl_pct, exit_reason, trade_id))
        c.commit()
        c.close()
    except Exception:
        traceback.print_exc()


def _on_option_tick(osi: str, bid: float, ask: float, ts: float) -> None:
    """Registered with market_stream.register_option_callback. Fires on
    every option price update. Walks open shadow trades that match this
    OSI and applies the production cascade exit logic."""
    try:
        with _lock:
            matches = [tid for tid, s in _open_trades.items()
                       if s["osi"] == osi]
        for trade_id in matches:
            with _lock:
                state = _open_trades.get(trade_id)
            if not state:
                continue
            entry_ask = state["entry_ask"]
            # P&L as % return on the BID we'd receive selling now.
            # (real exit = sell at bid, real entry = buy at ask)
            if state["direction"] == "long":
                cur_pct = ((bid - entry_ask) / entry_ask * 100.0) if entry_ask > 0 else 0
            else:
                # Shorts: we bought the put at ask, exit selling at bid
                cur_pct = ((bid - entry_ask) / entry_ask * 100.0) if entry_ask > 0 else 0
            # Track MFE/MAE
            if cur_pct > state["mfe_pct"]:
                state["mfe_pct"] = cur_pct
            if cur_pct < state["mae_pct"]:
                state["mae_pct"] = cur_pct

            # Cascade exit logic (mirror production m002)
            held_s = time.time() - state["entry_epoch"]
            if held_s >= CASCADE_TIMEOUT_S:
                _close_trade(trade_id, "time_out", bid, ask, cur_pct)
                continue
            if cur_pct <= -CASCADE_STOP_PCT:
                _close_trade(trade_id, "stop", bid, ask, cur_pct)
                continue
            if cur_pct >= CASCADE_T2_PCT:
                _close_trade(trade_id, "target2", bid, ask, cur_pct)
                continue
            if cur_pct >= CASCADE_T1_PCT:
                state["target1_armed"] = True
            if cur_pct > state["peak_pct"]:
                state["peak_pct"] = cur_pct
            if (state["target1_armed"]
                    and cur_pct <= state["peak_pct"] - CASCADE_TRAIL_PCT):
                _close_trade(trade_id, "trail", bid, ask, cur_pct)
    except Exception:
        traceback.print_exc()


def start() -> None:
    """Boot the shadow tracker. Idempotent — safe to call multiple times.
    Initializes DB + registers the option-tick callback with market_stream."""
    init_db()
    try:
        from project003.data import market_stream
        market_stream.register_option_callback("m002_shadow", _on_option_tick)
        print("[M002_SHADOW] initialized + registered option callback")
    except Exception:
        traceback.print_exc()


def get_summary() -> dict:
    """Return WR + PnL summary for the shadow trades."""
    try:
        init_db()
        c = _conn()
        try:
            rows = c.execute(
                "SELECT pnl_pct, exit_reason, mfe_pct, mae_pct, "
                "minutes_held, direction "
                "FROM shadow_trades WHERE status='closed'"
            ).fetchall()
            open_count = c.execute(
                "SELECT COUNT(*) FROM shadow_trades WHERE status='open'"
            ).fetchone()[0]
        finally:
            c.close()
        if not rows:
            return {
                "trades_closed": 0, "trades_open": open_count,
                "win_rate": 0.0, "avg_pnl_pct": 0.0,
                "cumulative_pnl_pct": 0.0,
            }
        pnls = [float(r["pnl_pct"] or 0) for r in rows]
        wins = sum(1 for p in pnls if p > 0)
        reasons: dict = {}
        for r in rows:
            reasons[r["exit_reason"]] = reasons.get(r["exit_reason"], 0) + 1
        return {
            "trades_closed": len(rows),
            "trades_open": open_count,
            "win_rate": round(wins / len(rows), 4),
            "wins": wins,
            "losses": sum(1 for p in pnls if p < 0),
            "breakevens": sum(1 for p in pnls if p == 0),
            "avg_pnl_pct": round(sum(pnls) / len(pnls), 2),
            "cumulative_pnl_pct": round(sum(pnls), 2),
            "best_trade_pct": round(max(pnls), 2),
            "worst_trade_pct": round(min(pnls), 2),
            "avg_minutes_held": round(
                sum(float(r["minutes_held"] or 0) for r in rows) / len(rows), 2
            ),
            "exit_reasons": reasons,
        }
    except Exception:
        traceback.print_exc()
        return {"error": "summary_failed"}


def get_recent_trades(limit: int = 50) -> list[dict]:
    """Recent shadow trades (most recent first)."""
    try:
        init_db()
        c = _conn()
        try:
            rows = c.execute(
                "SELECT * FROM shadow_trades ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            c.close()
        return [dict(r) for r in rows]
    except Exception:
        traceback.print_exc()
        return []
