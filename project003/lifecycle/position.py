"""Position state helpers.

Owns the small helpers around the shared in-memory position dict:
snapshots, set/reset, override-flag manipulation, exit-engine state
projection. The shared state itself lives in `state.py`; the heavier
machinery (recovery, execution) lives in `reconcile.py` / `jobs.py`
and is lazy-imported inside `position_snapshot()` to keep the module
import graph linear: `state.py → position.py → {reconcile, jobs}`.

Formerly `manual/desk.py` — renamed because what it actually does is
project the live position into a UI snapshot + apply state mutations,
not desk operations.
"""
from __future__ import annotations

import datetime
import traceback
from typing import Optional
from zoneinfo import ZoneInfo

from project003.lifecycle import state as _state
from project003.lifecycle import pending_orders as _pending
from project003.services.formatters import pretty_option_name

ET = ZoneInfo("America/New_York")


# ── Override flag manipulation ──

def clear_manual_overrides_locked() -> None:
    """Clear all manual-override flags. Caller MUST hold state_lock."""
    _state.manual_override["sell_enabled"] = False
    _state.manual_override["buy_enabled"] = False
    _state.manual_override["discipline_neutralized"] = False


def clear_manual_overrides() -> None:
    """Public clear: acquires state_lock."""
    with _state.state_lock:
        clear_manual_overrides_locked()


def manual_override_block_reason(kind: str) -> Optional[str]:
    """Return a string reason if a manual override is locked because
    a trade is live; None otherwise. Reads UNATTENDED_MODE +
    LOCK_OVERRIDES_WHILE_ACTIVE config flags."""
    from project003.config import UNATTENDED_MODE, LOCK_OVERRIDES_WHILE_ACTIVE
    if not (UNATTENDED_MODE and LOCK_OVERRIDES_WHILE_ACTIVE):
        return None
    with _state.state_lock:
        active_position = bool(_state.position["active"])
        entry_inflight = bool(_state.entry_state["inflight"])
    if active_position or entry_inflight:
        return f"{kind.capitalize()} override is locked while a trade is live"
    return None


# ── Session-window check ──

def sell_engine_session_active() -> bool:
    """True iff today is a weekday AND it's within RTH (9:30-16:00 ET)."""
    now = datetime.datetime.now(ET)
    if now.weekday() >= 5:
        return False
    current = now.time()
    return datetime.time(9, 30) <= current <= datetime.time(16, 0)


# ── Position snapshot ──

def position_snapshot() -> dict:
    """Read-only snapshot of the manual position + pending-order
    overlays. Drives the UI dashboard.

    Triggers one side effect (kept here for backward compat):
      - `_maybe_recover_position_state()` — orphan recovery
    Lives in `reconcile.py` and is lazy-imported.
    """
    from project003.lifecycle.reconcile import _maybe_recover_position_state
    _maybe_recover_position_state()
    with _state.state_lock:
        snap = dict(_state.position)
        snap["entry_inflight"] = _state.entry_state["inflight"]
        snap["pending_orders"] = _pending.snapshot_all()
        snap["pending_buys"] = _pending.snapshot_buys()
        snap["pending_sells"] = _pending.snapshot_sells()
        snap["option_pretty"] = pretty_option_name(snap.get("option_symbol"))
        return snap


# ── Position mutation ──

def set_local_position(*, trade_id: Optional[str],
                       direction: Optional[str],
                       option_symbol: Optional[str],
                       avg_price: float,
                       contracts_broker: int,
                       current_price: float) -> None:
    """Update the live position dict. Computes pnl_pct + breakeven
    from avg_price + current_price."""
    pnl_pct = (
        round(((current_price - avg_price) / avg_price) * 100, 2)
        if avg_price > 0 else 0.0
    )
    with _state.state_lock:
        _state.position.update(
            active=contracts_broker > 0,
            trade_id=trade_id,
            direction=direction,
            option_symbol=option_symbol,
            avg_price=round(avg_price, 4) if avg_price > 0 else 0.0,
            contracts_broker=int(contracts_broker),
            breakeven=round(avg_price, 4) if avg_price > 0 else 0.0,
            current_price=round(current_price, 4) if current_price > 0 else 0.0,
            pnl_pct=pnl_pct,
        )


def reset_local_position() -> None:
    """Clear position state + manual overrides. Cancels any broker
    stop still tracking the prior trade_id."""
    with _state.state_lock:
        old_tid = _state.position.get("trade_id")
        _state.position.update(
            active=False, trade_id=None, direction=None,
            option_symbol=None, avg_price=0.0,
            contracts_broker=0, breakeven=0.0,
            current_price=0.0, pnl_pct=0.0,
        )
        clear_manual_overrides_locked()
    try:
        from project003.lifecycle.broker_stops import _cancel_broker_stop_for_trade
        _cancel_broker_stop_for_trade(old_tid)
    except Exception:
        traceback.print_exc()


