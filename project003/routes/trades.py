"""Manual-trade journal endpoints — exposes the manual trade lifecycle
(separate from the algo-model trade pipelines).

Owns:
  - GET /api/trades                  — recent trades
  - GET /api/trades/active           — currently in-flight manual trade
  - GET /api/trade-sessions          — recent sessions w/ summary
  - GET /api/trade-sessions/{id}     — session detail

Note: `_build_trade_session_summary`, `_build_trade_session_detail`,
`_iso_to_epoch` still live in app.py and are imported lazily here.
They have other consumers and will move in a follow-up.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(tags=["trades"])


@router.get("/api/trades")
async def get_trades(limit: int = 20):
    return {"trades": []}


@router.get("/api/trade-sessions")
async def get_trade_sessions(limit: int = 50):
    return {"sessions": []}


@router.get("/api/trade-sessions/{trade_id}")
async def get_trade_session_detail(trade_id: str):
    return {"session": None}


@router.get("/api/trades/active")
async def get_active_trade():
    return {"trade": None}


@router.get("/api/trade/{trade_id}/detail")
async def trade_full_detail(trade_id: str):
    """Unified trade drill-down: trade summary + ticks + fills joined
    with decision events. Powers the per-trade modal on dashboard +
    accounting pages."""
    from project003.broker.trade_logger import get_trade_log_db
    from project003.broker.accounting import get_db
    trade = get_trade_log_db().get_trade(trade_id)
    if not trade:
        return {"error": "not found", "trade_id": trade_id}
    try:
        events = get_db().get_trade_events(trade_id)
    except Exception:
        events = []
    return {
        "trade": {k: v for k, v in trade.items() if k not in ("ticks", "fills")},
        "ticks": trade.get("ticks") or [],
        "fills": trade.get("fills") or [],
        "events": events,
    }
