"""Debug / inspection endpoints — no side effects, no business logic.
Diagnostic surface for operators and the UI status panel.
"""
from __future__ import annotations

import traceback

from fastapi import APIRouter

router = APIRouter(prefix="/api/debug", tags=["debug"])


@router.get("/broker-positions")
async def debug_broker_positions():
    """Raw IBKR position scan + local position state + inflight entry
    state + active manual-trade pointer. The state references live in
    app.py for now; lazy-imported here to avoid circular dependency.
    """
    try:
        from project003.broker.services import get_all_broker_option_positions
        from project003.lifecycle.state import state_lock as _state_lock, position, entry_state as _entry_state
        from project003.services.orphan_scanner import _orphan_scan_state
        positions = get_all_broker_option_positions()
        with _state_lock:
            local = dict(position)
            inflight = dict(_entry_state)
        return {
            "broker_positions": positions,
            "local_position": local,
            "entry_state": {k: str(v) for k, v in inflight.items()},
            "active_trade": None,
            "orphan_scan_last": _orphan_scan_state["last_scan"],
        }
    except Exception as e:
        traceback.print_exc()
        return {"error": str(e), "traceback": traceback.format_exc()}
