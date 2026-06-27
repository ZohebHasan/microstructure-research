"""Shared payload helpers for UI events.

The WebSocket transport (project003.ws + routes/websocket.py +
ws_producers.py) is the only path for real-time UI updates; the
legacy /api/stream SSE endpoint was removed. The remaining helpers
here are still consumed by ws_producers (`_market_signal_snapshot`,
`_entry_quality_snapshot`, `_effective_entry_position_pct`) and by
tests (`_ws_model001_full_payload`, …).
"""
from __future__ import annotations

import datetime
import json
import time
from typing import Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


from project003.lifecycle.execution import (
    _opening_entry_size_multiplier_for_now,
    _unattended_entry_block_reason,
    _unattended_readiness,
)
from project003.lifecycle.jobs import _calc_affordable_contracts
from project003.services.snapshots import (
    _get_day_signal,
    _get_header_balances,
    _get_l2_snapshot,
)
from project003.lifecycle.helpers import _fmt_compact_volume
from project003.services.issues import get_prev_close_source
from project003.lifecycle.state import ui
from project003.lifecycle.position import position_snapshot
from project003.lifecycle.pending_orders import (
    snapshot_all as _pending_snapshot_all,
    snapshot_buys as _pending_snapshot_buys,
    snapshot_sells as _pending_snapshot_sells,
)



def _session_volume_ratio(raw: dict) -> float:
    try:
        total_today = float(raw.get("total_vol_today") or 0.0)
        recent_total = float((raw.get("buy_vol_2m") or 0) + (raw.get("sell_vol_2m") or 0))
        current_time = datetime.datetime.now(ET)
        market_open = current_time.replace(hour=9, minute=30, second=0, microsecond=0)
        market_close = current_time.replace(hour=16, minute=0, second=0, microsecond=0)
        if current_time <= market_open:
            minutes_since_open = 2.0
        elif current_time >= market_close:
            minutes_since_open = 390.0
        else:
            minutes_since_open = max((current_time - market_open).total_seconds() / 60.0, 2.0)
        if total_today <= 0 or recent_total <= 0:
            return 1.0
        avg_two_minute_pace = (total_today / minutes_since_open) * 2.0
        if avg_two_minute_pace <= 0:
            return 1.0
        return round(recent_total / avg_two_minute_pace, 2)
    except Exception:
        return 1.0


def _market_signal_snapshot(raw: dict, regime_state) -> dict:
    """Market state from raw data only. No composite scores, no invented weights.

    STATE:   What the regime engine says (it's already computed from EMA/ROC/structure)
    CONTROL: Who's buying — raw flow % from Lee-Ready classified trades
    SENTIMENT: Option flow — raw premium flow from OPRA trades
    """
    now_et = datetime.datetime.now(ET)
    market_open = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    market_close = now_et.replace(hour=16, minute=0, second=0, microsecond=0)
    in_regular_session = now_et.weekday() < 5 and market_open <= now_et <= market_close

    flow_pct = float(raw.get("flow_pct") or 50.0)
    flow_pct_today = float(raw.get("flow_pct_today") or 50.0)
    option_flow_pct = float(raw.get("option_flow_pct") or 50.0)
    option_flow_pct_today = float(raw.get("option_flow_pct_today") or 50.0)
    total_today = float(raw.get("total_vol_today") or 0.0)
    tsla_mid = float(raw.get("tsla_mid") or 0.0)
    session_ratio = _session_volume_ratio(raw)
    atm_iv = float(raw.get("atm_iv") or 0.0)
    atm_gamma = float(raw.get("atm_gamma") or 0.0)
    atm_iv_change_5m_pct = float(raw.get("atm_iv_change_5m_pct") or 0.0)

    # ── STATE: directly from regime engine (already proven, tested) ──
    regime = getattr(regime_state, "regime", None)
    regime_name = regime.name if regime else "UNKNOWN"
    regime_score = float(getattr(regime_state, "score", 0.0) or 0.0)

    stock_status = raw.get("stock_stream_status", "starting")
    if not in_regular_session:
        state_label = "Closed"
        state_tone = "warning"
    elif stock_status != "live":
        state_label = "Waiting"
        state_tone = "warning"
    elif total_today <= 0:
        state_label = "Waiting"
        state_tone = "warning"
    else:
        # Use regime directly — it's already computed from EMA crossovers,
        # ROC, swing structure, and spread. No need to reinvent.
        state_map = {
            "STRONG_TREND": ("Strong Trend", "positive"),
            "TREND":        ("Trending", "positive"),
            "WEAKENING":    ("Weakening", "warning"),
            "CHOPPY":       ("Choppy", "warning"),
            "ADVERSE":      ("Adverse", "negative"),
        }
        state_label, state_tone = state_map.get(regime_name, ("Unknown", "warning"))

    # ── CONTROL: raw buy/sell flow — no weighting, no composite ──
    # flow_pct is already computed from Lee-Ready classified trades
    if not in_regular_session or total_today <= 0:
        control_text = "Closed"
        control_tone = "warning"
    elif flow_pct >= 60:
        control_text = f"Buyers {flow_pct:.0f}%"
        control_tone = "positive"
    elif flow_pct <= 40:
        control_text = f"Sellers {100-flow_pct:.0f}%"
        control_tone = "negative"
    else:
        control_text = f"Balanced {flow_pct:.0f}%"
        control_tone = "warning"

    # ── SENTIMENT: raw option premium flow ──
    if not in_regular_session or total_today <= 0:
        sentiment_text = "Closed"
        sentiment_tone = "warning"
    elif option_flow_pct >= 60:
        sentiment_text = f"Bullish {option_flow_pct:.0f}%"
        sentiment_tone = "positive"
    elif option_flow_pct <= 40:
        sentiment_text = f"Bearish {100-option_flow_pct:.0f}%"
        sentiment_tone = "negative"
    else:
        sentiment_text = f"Neutral {option_flow_pct:.0f}%"
        sentiment_tone = "warning"

    # ── MODE: stream status ──
    if not in_regular_session:
        mode_label, mode_tone = "CLOSED", "warning"
    elif stock_status == "live":
        mode_label, mode_tone = "LIVE", "live"
    elif stock_status in {"polling", "starting"}:
        mode_label, mode_tone = "WARMING", "warning"
    else:
        mode_label, mode_tone = "DEGRADED", "error"

    return {
        "state": (state_label + " (" + str(_fmt_compact_volume(total_today)) + " vol)"),
        "state_label": state_label,
        "state_tone": state_tone,
        "control": control_text,
        "control_pct": int(round(flow_pct)),
        "control_tone": control_tone,
        "sentiment": sentiment_text,
        "sentiment_tone": sentiment_tone,
        "market_volume": _fmt_compact_volume(total_today),
        "session_volume_ratio": round(session_ratio, 2),
        "spread_bps": 0,
        "option_flow_pct": round(option_flow_pct, 1),
        "option_flow_pct_today": round(option_flow_pct_today, 1),
        "atm_iv": round(atm_iv, 4) if atm_iv > 0 else None,
        "atm_gamma": round(atm_gamma, 4) if atm_gamma > 0 else None,
        "atm_iv_change_5m_pct": round(atm_iv_change_5m_pct, 2),
        "mode_label": mode_label,
        "mode_tone": mode_tone,
        "reasons": [],
    }


def _entry_quality_snapshot(raw: dict, regime_state, direction: str) -> dict:
    """Compact tape-quality read for audit/review before entry."""
    flow_pct = float(raw.get("flow_pct") or 50.0)
    flow_pct_today = float(raw.get("flow_pct_today") or 50.0)
    option_flow_pct = float(raw.get("option_flow_pct") or 50.0)
    option_flow_pct_today = float(raw.get("option_flow_pct_today") or 50.0)
    session_ratio = _session_volume_ratio(raw)
    atm_gamma = float(raw.get("atm_gamma") or 0.0)
    atm_iv_change_5m_pct = float(raw.get("atm_iv_change_5m_pct") or 0.0)
    score = float(getattr(regime_state, "score", 0.0) or 0.0)
    if direction == "short":
        intraday_edge = 50.0 - flow_pct
        session_edge = 50.0 - flow_pct_today
        option_intraday_edge = 50.0 - option_flow_pct
        option_session_edge = 50.0 - option_flow_pct_today
    else:
        intraday_edge = flow_pct - 50.0
        session_edge = flow_pct_today - 50.0
        option_intraday_edge = option_flow_pct - 50.0
        option_session_edge = option_flow_pct_today - 50.0

    composite = (
        score
        + (intraday_edge / 50.0) * 0.35
        + (session_edge / 50.0) * 0.20
        + (option_intraday_edge / 50.0) * 0.22
        + (option_session_edge / 50.0) * 0.10
        + ((session_ratio - 1.0) * 0.15)
    )
    if atm_gamma >= 0.015 and (intraday_edge * option_intraday_edge) > 0:
        composite += 0.04
    if atm_iv_change_5m_pct <= -4.0 and abs(option_intraday_edge) < 10:
        composite -= 0.04
    if composite >= 0.65:
        label = "aggressive"
    elif composite >= 0.25:
        label = "constructive"
    elif composite >= -0.10:
        label = "mixed"
    else:
        label = "fragile"

    reasons = []
    if intraday_edge >= 10:
        reasons.append("2m flow favors move")
    elif intraday_edge <= -10:
        reasons.append("2m flow opposes move")
    if option_intraday_edge >= 10:
        reasons.append("option flow confirms move")
    elif option_intraday_edge <= -10:
        reasons.append("option flow resists move")
    if session_edge >= 6:
        reasons.append("session flow supportive")
    elif session_edge <= -6:
        reasons.append("session flow weak")
    if option_session_edge >= 6:
        reasons.append("session option flow supportive")
    elif option_session_edge <= -6:
        reasons.append("session option flow weak")
    if session_ratio >= 1.05:
        reasons.append("pace above session average")
    elif session_ratio <= 0.8:
        reasons.append("pace below session average")
    if atm_gamma >= 0.015:
        reasons.append("gamma elevated")
    if atm_iv_change_5m_pct >= 4.0:
        reasons.append("iv expanding")
    elif atm_iv_change_5m_pct <= -4.0:
        reasons.append("iv fading")
    if not reasons:
        reasons.append("mixed tape")

    return {
        "label": label,
        "score": round(composite, 3),
        "flow_pct_2m": round(flow_pct, 1),
        "flow_pct_today": round(flow_pct_today, 1),
        "option_flow_pct_2m": round(option_flow_pct, 1),
        "option_flow_pct_today": round(option_flow_pct_today, 1),
        "atm_gamma": round(atm_gamma, 4) if atm_gamma > 0 else None,
        "atm_iv_change_5m_pct": round(atm_iv_change_5m_pct, 2),
        "session_volume_ratio": session_ratio,
        "reasons": reasons,
    }


def _effective_entry_position_pct(
    position_pct: float,
    *,
    manual_override: bool = False,
    position_active: bool = False,
    now: Optional[datetime.datetime] = None,
) -> float:
    pct = max(float(position_pct or 0.0), 0.0)
    if pct <= 0.0 or manual_override or position_active:
        return pct
    multiplier = _opening_entry_size_multiplier_for_now(now)
    return round(pct * multiplier, 2)


def _ws_system_status_payload():
    """F40: shared shape with the WS `system_status` event — minimal
    stream-status fields the header pills need (sync-callable)."""
    try:
        from project003.data import market_stream as _ms
        raw = _ms.get_state()
        return {
            "stock_stream_status": raw.get("stock_stream_status"),
            "option_stream_status": raw.get("option_stream_status"),
            "trading_stream_status": raw.get("trading_stream_status",
                                             "starting"),
        }
    except Exception:
        return None


def _ws_issues_payload():
    """F40: shared shape with the WS `issues` event."""
    try:
        from project003.services.issues import compute_active_issues
        return {"issues": compute_active_issues()}
    except Exception:
        return {"issues": []}


def _ws_model001_full_payload():
    """F40: shared shape with the WS `model001_full` event.
    The route handler is async; we can't await it from this sync
    SSE generator without colliding with the running event loop.
    The minimal usable payload is just whatever the model001 scheduler
    exposes via its status_dict — flat, sync-callable."""
    try:
        from project003.models.series_00.model001 import get_scheduler as _get_m1
        m1 = _get_m1()
        if hasattr(m1, "status_dict"):
            return m1.status_dict()
        return None
    except Exception:
        return None


