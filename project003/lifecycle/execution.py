"""Lifecycle thin-glue helpers.

What used to be a 3,596-line monolith of manual-desk execution code.
After the 2026-05-14 modularity pass everything cohesive moved into
sibling modules (`broker_stops.py`, `reconcile.py`, `jobs.py`) and
the snapshot helpers moved into `project003/services/snapshots.py`.

What's left here: trade finalization (`_finalize_trade_with_risk`),
unattended-mode guards (`_unattended_*`, `_opening_entry_size_*`), and
a few small read helpers (`_broker_remaining_contracts`,
`_live_option_quote`, `_active_engine_contracts`). If/when these four
groups also get rehomed, this file can be deleted entirely.
"""
from __future__ import annotations

import datetime
import traceback
from typing import Optional
from zoneinfo import ZoneInfo

from project003.config import (
    OPENING_ENTRY_SIZE_MULTIPLIER,
    OPENING_ENTRY_SIZE_WINDOW_MIN,
    UNATTENDED_MODE,
)

ET = ZoneInfo("America/New_York")


def _broker_remaining_contracts(osi_symbol: str) -> dict[str, int]:
    from project003.broker.services import get_option_position

    broker_qty = int(get_option_position(osi_symbol).get("qty", 0) or 0)
    return {"ibkr": broker_qty}


def _live_option_quote(osi_symbol: str) -> tuple[float, float]:
    try:
        from project003.data import market_stream

        with market_stream._option_quotes_lock:
            quote = market_stream._option_quotes.get(osi_symbol)
        if not quote:
            return 0.0, 0.0
        bid = round(float(quote.get("bid", 0.0) or 0.0), 4)
        ask = round(float(quote.get("ask", 0.0) or 0.0), 4)
        if bid <= 0 or ask <= 0:
            return 0.0, 0.0
        return bid, ask
    except Exception:
        return 0.0, 0.0


def _record_trade_risk_result(trade_id: Optional[str]) -> None:
    if not trade_id:
        return
    try:
        from project003.broker.strategy import record_trade_result

        # Manual trade journal is dismantled; realized P&L is always 0
        # from this path (the broker stop / accounting recorder books
        # the real P&L on the live-trade lifecycle).
        record_trade_result(0.0)
    except Exception:
        traceback.print_exc()


def _finalize_trade_with_risk(
    trade_id: str,
    *,
    close_type: str,
    close_reason: str,
    final_position: Optional[dict] = None,
) -> None:
    _record_trade_risk_result(trade_id)


def _unattended_readiness() -> tuple[bool, Optional[str]]:
    if not UNATTENDED_MODE:
        return False, "Unattended mode is disabled"
    return True, None


def _unattended_entry_block_reason(*, use_broker: bool) -> Optional[str]:
    if not UNATTENDED_MODE:
        return None
    ready, reason = _unattended_readiness()
    if not ready:
        return reason
    if not use_broker:
        return "Unattended trades require IBKR execution"
    # Block entry if TSLA is halted
    from project003.data.market_stream import state as ms_state
    if ms_state.get("tsla_halted", False):
        return f"TSLA halted: {ms_state.get('tsla_halt_reason', 'unknown')}"
    # Block entry if price is within 0.5% of LULD band
    luld_upper = ms_state.get("luld_upper")
    luld_lower = ms_state.get("luld_lower")
    tsla_mid = ms_state.get("tsla_mid")
    if tsla_mid and luld_upper and luld_upper > 0:
        pct_to_upper = (luld_upper - tsla_mid) / tsla_mid * 100
        if pct_to_upper < 0.5:
            return f"TSLA near LULD upper band (${luld_upper:.2f}, {pct_to_upper:.1f}% away)"
    if tsla_mid and luld_lower and luld_lower > 0:
        pct_to_lower = (tsla_mid - luld_lower) / tsla_mid * 100
        if pct_to_lower < 0.5:
            return f"TSLA near LULD lower band (${luld_lower:.2f}, {pct_to_lower:.1f}% away)"
    return None


def _opening_entry_size_multiplier_for_now(now: Optional[datetime.datetime] = None) -> float:
    if not UNATTENDED_MODE:
        return 1.0
    now = now or datetime.datetime.now(ET)
    current_et = now.astimezone(ET)
    market_open = current_et.replace(hour=9, minute=30, second=0, microsecond=0)
    minutes_since_open = (current_et - market_open).total_seconds() / 60.0
    if 0.0 <= minutes_since_open <= float(OPENING_ENTRY_SIZE_WINDOW_MIN):
        return float(OPENING_ENTRY_SIZE_MULTIPLIER)
    return 1.0


