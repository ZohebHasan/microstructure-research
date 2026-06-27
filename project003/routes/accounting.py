"""Accounting endpoints — thin REST over `project003.broker.accounting`.

Read-only summaries of trades, daily P&L, paper capital. Used by the
/accounting UI page.
"""
from __future__ import annotations

from fastapi import APIRouter, Request

router = APIRouter(prefix="/api/accounting", tags=["accounting"])


@router.get("/summary")
async def accounting_summary(request: Request):
    from project003.broker.accounting import get_db
    dept = request.query_params.get("department")
    return get_db().get_pnl_summary(department=dept if dept else None)


@router.get("/trades")
async def accounting_trades(request: Request):
    from project003.broker.accounting import get_db
    dept = request.query_params.get("department")
    limit = int(request.query_params.get("limit", "100"))
    return {"trades": get_db().get_trades(
        department=dept if dept else None, limit=limit)}


@router.get("/daily")
async def accounting_daily(request: Request):
    from project003.broker.accounting import get_db
    dept = request.query_params.get("department")
    days = int(request.query_params.get("days", "30"))
    return {"daily": get_db().get_daily_pnl(
        department=dept if dept else None, days=days)}


@router.get("/capital")
async def accounting_capital():
    from project003.broker.accounting import get_db
    return get_db().get_paper_capital()


@router.get("/portfolio")
async def accounting_portfolio():
    """Live portfolio value + today's change from IBKR account summary.
    Reads from market_stream's cached account state (refreshed every 15s).
    """
    from project003.data import market_stream
    ac = dict(getattr(market_stream, "_account_cache", {}) or {})
    return {
        "portfolio_value": round(float(ac.get("portfolio_value") or 0.0), 2),
        "today_pnl": round(float(ac.get("today_pnl") or 0.0), 2),
        "today_change_pct": round(float(ac.get("today_change_pct") or 0.0), 4),
        "start_equity": round(float(
            (ac.get("ibkr") or {}).get("start_equity") or 0.0
        ), 2),
    }
