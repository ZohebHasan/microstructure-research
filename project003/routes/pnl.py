"""P&L analytics endpoints — thin REST layer over `project003.oms.analytics`.

Every endpoint returns JSON-serializable dicts. Owner filter is
optional; omit to combine all models. paper_mode is auto-inferred
from the active gateway mode unless explicitly overridden — so the
UI's analytics always reflect whichever mode the system is actually
trading in.
"""
from __future__ import annotations

import datetime as _dt
from dataclasses import asdict
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter

router = APIRouter(prefix="/api/pnl", tags=["pnl"])

_ET = ZoneInfo("America/New_York")


def _default_paper_mode() -> Optional[int]:
    """Return 1 (paper) or 0 (live) based on the active gateway, or
    None to disable the filter."""
    try:
        from project003 import config as _cfg
        return 0 if getattr(_cfg, "IBKR_LIVE", False) else 1
    except Exception:
        return None


@router.get("/today")
async def pnl_today(owner: Optional[str] = None,
                    paper_mode: Optional[int] = None):
    from project003.oms.analytics import pnl_today as _impl
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return _impl(owner=owner, paper_mode=pm).to_dict()


@router.get("/date/{date}")
async def pnl_date(date: str,
                   owner: Optional[str] = None,
                   paper_mode: Optional[int] = None):
    """date format: YYYY-MM-DD."""
    from project003.oms.analytics import pnl_for_date
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return pnl_for_date(date, owner=owner, paper_mode=pm).to_dict()


@router.get("/range")
async def pnl_range(start: str, end: str,
                    owner: Optional[str] = None,
                    paper_mode: Optional[int] = None):
    from project003.oms.analytics import pnl_for_range
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return pnl_for_range(start, end, owner=owner, paper_mode=pm).to_dict()


@router.get("/month/{year}/{month}")
async def pnl_month(year: int, month: int,
                    owner: Optional[str] = None,
                    paper_mode: Optional[int] = None):
    from project003.oms.analytics import pnl_for_month
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return pnl_for_month(year, month, owner=owner, paper_mode=pm).to_dict()


@router.get("/year/{year}")
async def pnl_year(year: int,
                   owner: Optional[str] = None,
                   paper_mode: Optional[int] = None):
    from project003.oms.analytics import pnl_for_year
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return pnl_for_year(year, owner=owner, paper_mode=pm).to_dict()


@router.get("/lifetime")
async def pnl_lifetime(owner: Optional[str] = None,
                       paper_mode: Optional[int] = None):
    from project003.oms.analytics import pnl_lifetime as _impl
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    return _impl(owner=owner, paper_mode=pm).to_dict()


@router.get("/calendar/{year}/{month}")
async def pnl_calendar(year: int, month: int,
                       owner: Optional[str] = None,
                       paper_mode: Optional[int] = None):
    """One entry per calendar day in the month (incl. days with zero
    trades). Designed for a calendar grid widget."""
    from project003.oms.analytics import calendar_for_month
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    days = calendar_for_month(year, month, owner=owner, paper_mode=pm)
    return {"year": year, "month": month, "owner": owner,
            "days": [asdict(d) for d in days]}


@router.get("/daily")
async def pnl_daily(start: Optional[str] = None,
                    end: Optional[str] = None,
                    owner: Optional[str] = None,
                    paper_mode: Optional[int] = None):
    """Sorted list of days with ≥1 trade. Defaults to last 30 days."""
    from project003.oms.analytics import daily_pnl
    if not end:
        end = _dt.datetime.now(_ET).date().isoformat()
    if not start:
        start = (_dt.datetime.now(_ET).date()
                 - _dt.timedelta(days=30)).isoformat()
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    days = daily_pnl(start, end, owner=owner, paper_mode=pm)
    return {"start": start, "end": end, "owner": owner,
            "days": [asdict(d) for d in days]}


@router.get("/equity-curve")
async def pnl_equity_curve(start: Optional[str] = None,
                           end: Optional[str] = None,
                           owner: Optional[str] = None,
                           paper_mode: Optional[int] = None,
                           starting_equity: Optional[float] = None):
    """Daily-resolution equity curve + drawdown. Defaults to last 90
    days. When `starting_equity` is omitted (or 0), the server uses the
    real IBKR start-of-day equity snapshot from
    market_stream.get_session_starting_equity(). That way the
    accounting UI shows the actual account baseline (e.g. $2,703.76)
    instead of a hardcoded literal."""
    from project003.oms.analytics import equity_curve
    if not end:
        end = _dt.datetime.now(_ET).date().isoformat()
    if not start:
        start = (_dt.datetime.now(_ET).date()
                 - _dt.timedelta(days=90)).isoformat()
    pm = paper_mode if paper_mode is not None else _default_paper_mode()

    if starting_equity is None or starting_equity <= 0:
        try:
            from project003.data.market_stream import (
                get_session_starting_equity,
            )
            starting_equity = float(get_session_starting_equity() or 0.0)
        except Exception:
            starting_equity = 0.0

    points = equity_curve(start, end, owner=owner, paper_mode=pm,
                          starting_equity=starting_equity)
    return {"start": start, "end": end, "owner": owner,
            "starting_equity": starting_equity,
            "points": [asdict(p) for p in points]}


@router.get("/monthly-matrix/{year}")
async def pnl_monthly_matrix(year: int,
                             owner: Optional[str] = None,
                             paper_mode: Optional[int] = None):
    """12-cell array (Jan..Dec) for a year. Annual total computed
    server-side for convenience."""
    from project003.oms.analytics import monthly_matrix
    pm = paper_mode if paper_mode is not None else _default_paper_mode()
    cells = monthly_matrix(year, owner=owner, paper_mode=pm)
    total = sum(c.realized_pnl for c in cells)
    trades = sum(c.trade_count for c in cells)
    return {"year": year, "owner": owner,
            "annual_total": round(total, 2),
            "annual_trades": trades,
            "cells": [asdict(c) for c in cells]}
