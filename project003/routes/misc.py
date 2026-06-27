"""Miscellaneous API endpoints — singletons that don't fit a
specific domain router but need to live somewhere maintainable.

Owns:
  /api/alerts           reliability alert tail
  /api/issues           outstanding non-fatal issues for the UI badge
  /api/order_audit      Order Verifier audit trail
  /api/allocator/status capital allocator snapshot
  /api/settings         UI settings POST
  /api/ws/stats         WebSocket producer stats
"""
from __future__ import annotations

import traceback

from fastapi import APIRouter, Request

from project003.lifecycle.state import ui as _ui
from project003.services.issues import compute_active_issues

router = APIRouter(tags=["misc"])


@router.get("/api/alerts")
async def get_alerts(limit: int = 20):
    """Recent reliability alerts (boot guards, watchdog stalls, divergence
    events, weight checksum mismatches). UI surfaces these so silent
    failures stop being silent."""
    from project003 import reliability
    alerts_list = reliability.get_recent_alerts(limit=int(limit))
    return {"alerts": alerts_list, "count": len(alerts_list)}


@router.get("/api/issues")
async def get_issues():
    """List of currently-active system issues. Empty list = all clear."""
    issues = compute_active_issues()
    return {"issues": issues, "count": len(issues)}


@router.get("/api/order_audit")
async def order_audit_recent(limit: int = 50):
    """Read-only view of the Order Verifier's audit trail. Every BUY/SELL
    the system fires goes through this — `intent → placed → terminal`.
    Operators can see exactly what the system intended vs what IBKR did.
    """
    try:
        from project003.order_verifier import get_recent
        rows = get_recent(limit=int(limit))
        return {"count": len(rows), "audit": rows}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e), "audit": []}


@router.get("/api/allocator/status")
async def allocator_status():
    """Central capital-allocator snapshot. Shows pool, claims per owner,
    active reservations. Useful for UI and debugging."""
    try:
        from project003.allocator import get_capital_allocator
        return get_capital_allocator().status()
    except Exception as e:
        traceback.print_exc()
        return {"error": str(e)}


@router.post("/api/settings")
async def update_settings(request: Request):
    """UI settings POST. Body shape kept identical to legacy
    `UISettings` model (direction/position_pct/use_broker)."""
    body = await request.json()
    _ui.update(
        direction=body.get("direction"),
        position_pct=body.get("position_pct"),
        use_broker=bool(body.get("use_broker", False)),
    )
    return {"ok": True}


@router.get("/api/ws/stats")
async def ws_stats():
    """Lightweight introspection: how many WS clients connected, which
    event types have been seen, per-type emit/drop counts. Useful for
    verifying the producer pipeline without opening a WS yourself."""
    from project003 import ws as _ws
    return _ws.bus.stats()
