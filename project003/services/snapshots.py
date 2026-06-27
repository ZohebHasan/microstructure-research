"""Market / position snapshot facade — F41 fix (2026-05-14 audit).

The WS producers and the SSE event builder need read-only snapshots
of regime, flow, L2, best-candidates, day-signal, header balances, and
the active position. Those helper functions used to physically live in
`project003/lifecycle/execution.py` for historical reasons (they were
written when the manual desk owned the dashboard), but they are NOT
manual-trading-specific — they are pure read-only views over
market_stream / the position registry / the allocator.

2026-05-14 modularity pass: the underlying helper bodies
(`_regime_snapshot`, `_get_day_signal`, `_get_l2_snapshot`,
`_algo_effective_bp`, `_get_header_balances`) now live HERE — the
`manual/execution.py` re-exports are gone. This module is the
canonical import surface for that data. Producers should import from
here, not from `project003.lifecycle.*`.
"""
from __future__ import annotations

import datetime
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


# ── Market-data snapshot helpers (the real bodies) ─────────────────
def _regime_snapshot(regime_state) -> dict:
    return {
        "regime": getattr(getattr(regime_state, "regime", None), "value", None),
        "score": round(float(getattr(regime_state, "score", 0.0) or 0.0), 4),
        "roc_10s": round(float(getattr(regime_state, "roc_10s", 0.0) or 0.0), 4),
        "roc_30s": round(float(getattr(regime_state, "roc_30s", 0.0) or 0.0), 4),
        "acceleration": round(float(getattr(regime_state, "acceleration", 0.0) or 0.0), 4),
        "ema_signal": round(float(getattr(regime_state, "ema_signal", 0.0) or 0.0), 4),
        "higher_highs": bool(getattr(regime_state, "higher_highs", False)),
        "higher_lows": bool(getattr(regime_state, "higher_lows", False)),
        "structure_bullish": bool(getattr(regime_state, "structure_bullish", False)),
        "structure_bearish": bool(getattr(regime_state, "structure_bearish", False)),
        "spread_expanding": bool(getattr(regime_state, "spread_expanding", False)),
    }


def _get_day_signal() -> dict:
    """Real-time day quality signal from regime engine.

    Available from the first tick. Uses the regime engine's live score
    which is already computed from EMA crossovers, ROC, and swing structure.
    No need to wait 30 minutes.

    For manual: shows live regime quality from market open
    For algo: also shows classifier probability after 10:15
    """
    try:
        from project003.data import market_stream

        regime_state = market_stream._regime_engine.state
        score = float(getattr(regime_state, "score", 0.0) or 0.0)
        regime = getattr(regime_state, "regime", None)
        regime_name = regime.name if regime else "UNKNOWN"

        # Live chop detection from regime score
        # Score near 0 with no structure = choppy
        # Strong positive/negative score = trending
        if regime_name == "ADVERSE":
            live_quality = "Adverse"
            tone = "negative"
        elif regime_name == "CHOPPY":
            live_quality = "Choppy"
            tone = "negative"
        elif regime_name == "WEAKENING":
            live_quality = "Weakening"
            tone = "warning"
        elif regime_name == "TREND":
            live_quality = "Trending"
            tone = "positive"
        elif regime_name == "STRONG_TREND":
            live_quality = "Strong"
            tone = "positive"
        else:
            live_quality = "Waiting"
            tone = "warning"

        # Check if market is even open
        now_et = datetime.datetime.now(ET)
        mins_since_open = (now_et.hour - 9) * 60 + (now_et.minute - 30)
        stock_status = market_stream.get_state().get("stock_stream_status", "starting")

        if now_et.weekday() >= 5 or mins_since_open < 0 or mins_since_open > 390:
            live_quality = "Closed"
            tone = "warning"
        elif stock_status != "live":
            live_quality = "Waiting"
            tone = "warning"

        return {
            "classified": False,
            "chop_gated": False,
            "day_prob": None,
            "live_quality": live_quality,
            "live_tone": tone,
            "regime_score": round(score, 3),
        }

    except Exception:
        return {
            "classified": False, "chop_gated": False, "day_prob": None,
            "live_quality": "Waiting", "live_tone": "warning", "regime_score": 0,
        }


def _get_l2_snapshot() -> Optional[dict]:
    """Get L2 order book snapshot for UI."""
    try:
        from project003.data.l2_stream import get_l2_snapshot
        return get_l2_snapshot()
    except Exception:
        return None


def _algo_effective_bp() -> float:
    """Return the BP the algo is actually sizing against, *right now*.

    Paper + cash mode now both read from the central allocator pool
    (IBKR `SettledCash` mirror). The old paper-mode compounding tracker
    (`scheduler._paper_bp`) was removed; the allocator is the single
    source of truth.
    """
    try:
        from project003.allocator import get_capital_allocator
        return float(round(get_capital_allocator().pool(), 2))
    except Exception:
        pass
    # Defensive fallback — used if the allocator isn't initialised yet
    # (e.g. very early in boot before mode init).
    bp = 0.0
    try:
        from project003.data.market_stream import get_session_starting_equity
        bp = float(get_session_starting_equity() or 0.0)
    except Exception:
        bp = 0.0
    if bp <= 0:
        try:
            from project003.broker.services import get_buying_power
            bp = float((get_buying_power() or {}).get("ibkr") or 0.0)
        except Exception:
            bp = 0.0
    return float(round(bp, 2))


def _get_header_balances() -> dict:
    """Header balances — frozen morning allocation + algo (model 001)
    overdraft. Manual is dismantled and is intentionally not represented.

      paper_total        → pool (frozen morning allocation)
      paper_change       → today's algo realized PnL (NOT broker-total —
                           broker-total would include legacy manual losses
                           and we don't want manual mentioned anywhere)
      model001_used / model001_cap / model001_overdraft
                         → algo capital deployed today, per-trade cap,
                           overdraft amount when used > cap.
    """
    from project003.config import (
        PAPER_STARTING_CAPITAL,
    )
    import project003.config as _cfg
    import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    is_live = bool(getattr(_cfg, "IBKR_LIVE", False))
    today_iso = _dt.datetime.now(_ZI("America/New_York")).date().isoformat()

    # Algo capital deployed today + today's realized PnL. Both pulled
    # from the trade log with model="model001" only — manual entries
    # are filtered out so they can't surface anywhere user-visible.
    model001_used = 0.0
    model001_today_pnl = 0.0
    try:
        from project003.broker.trade_logger import get_trade_log_db
        db = get_trade_log_db()
        model001_used = float(db.get_daily_capital_used("model001", today_iso) or 0.0)
        model001_today_pnl = float(db.get_daily_pnl_today("model001", today_iso) or 0.0)
    except Exception:
        pass

    if not is_live:
        pool = float(PAPER_STARTING_CAPITAL)
        morning_equity = pool
    else:
        # Live pool = current IBKR NetLiquidation (portfolio value). Updates
        # on every poll as PnL moves. The frozen "morning equity" baseline
        # is used to compute the change figure shown next to the pool.
        pool = 0.0
        morning_equity = 0.0
        try:
            from project003.broker.services import get_account_summary
            summary = get_account_summary() or {}
            pool = float(summary.get("portfolio_value") or 0.0)
            # `start_equity` is the morning baseline (today's NetLiq - today's PnL).
            morning_equity = float(summary.get("start_equity") or pool)
        except Exception:
            pass
        # Fallback if account_summary is unavailable
        if pool <= 0:
            try:
                from project003.data.market_stream import get_session_starting_equity
                morning_equity = float(get_session_starting_equity() or 0.0)
                pool = morning_equity
            except Exception:
                pass
        if pool <= 0:
            try:
                from project003.broker.services import get_buying_power
                pool = float((get_buying_power() or {}).get("ibkr") or 0.0)
                morning_equity = pool
            except Exception:
                pool = 0.0
                morning_equity = 0.0

    # Per-desk cap is computed against the MORNING baseline so the 30%
    # number stays fixed all session — sizing decisions don't drift as
    # the displayed pool moves with PnL.
    cap = round(morning_equity * float(0.30), 2)
    model001_overdraft = max(0.0, model001_used - cap)
    today_pnl = round(pool - morning_equity, 2)

    return {
        "paper_total": round(pool, 2),               # live NetLiq
        "paper_change": today_pnl,                   # NetLiq - morning baseline
        "morning_equity": round(morning_equity, 2),  # for tooltip / reference
        "model001_used": round(model001_used, 2),
        "model001_cap": cap,
        "model001_overdraft": round(model001_overdraft, 2),
        "mode": "live" if is_live else "paper",
    }


# ── Position / desk snapshots ──────────────────────────────────────
def position_snapshot():
    from project003.lifecycle.position import position_snapshot as _f
    return _f()


# ── Thin wrappers (legacy import surface) ──────────────────────────
def regime_snapshot():
    return _regime_snapshot()


def day_signal():
    return _get_day_signal()


def l2_snapshot():
    return _get_l2_snapshot()


def header_balances():
    return _get_header_balances()
