"""Position-registry endpoints.

Owns:
  - GET  /api/positions/registry   — all currently-open positions
  - GET  /api/positions/orphans    — IBKR positions not in our registry
  - POST /api/positions/orphans/rescan — operator-triggered rescan

The orphan-scan state + scanner function still live in app.py for now
(they're also used by background reconcile threads). Routes import
them lazily inside handlers to avoid a circular import with app.py.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/positions", tags=["positions"])


@router.get("/registry")
async def positions_registry():
    """All currently-open positions across every owner."""
    try:
        from project003.positions import get_open_positions
        return {"positions": get_open_positions()}
    except Exception as e:
        return {"error": str(e), "positions": []}


@router.get("/orphans")
async def positions_orphans():
    """Broker positions that aren't in the registry. READ-ONLY: returns
    the most recent scan cached by the background reconciliation loop.
    POST /api/positions/orphans/rescan to trigger a fresh scan."""
    from project003.services.orphan_scanner import _orphan_scan_state
    return {
        "orphans": list(_orphan_scan_state.get("orphans") or []),
        "updated_at": _orphan_scan_state.get("orphans_updated_at"),
    }


@router.post("/orphans/rescan")
async def positions_orphans_rescan():
    """Explicit rescan — bypasses reconcile-loop throttle. Has side
    effects (may call reset_trade_lock when registry is empty).
    Operator-initiated only; do NOT poll this from the UI."""
    from project003.services.orphan_scanner import scan_for_orphans as _scan_for_orphans, _orphan_scan_state
    orphans = _scan_for_orphans(force=True)
    return {
        "orphans": list(orphans or []),
        "updated_at": _orphan_scan_state.get("orphans_updated_at"),
        "rescan_triggered": True,
    }
