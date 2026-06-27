"""P&L analytics — query layer over model_trades.

All numbers here come from CLOSED trades (status='closed') with non-null
pnl_dollar. Open positions are NOT counted (their P&L is unrealized).

Designed as a thin SQL-over-existing-tables layer rather than a separate
materialized rollup, because the trade volume is small (<1000/year) and
on-demand queries are fast enough.

Conventions:
  - All date params are YYYY-MM-DD strings, matching model_trades.date
  - `owner` filters by model column; None = all models combined
  - `paper_mode` filters by paper_mode column (0/1); None = both
  - Returns pure dicts so they serialize cleanly to JSON
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass, field
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("oms.analytics")
ET = ZoneInfo("America/New_York")


@dataclass
class PnLReport:
    """Aggregate P&L for a period. All dollar values net of slippage
    and commissions (model_trades.pnl_dollar already accounts for them
    via the broker fill prices).

    Sharpe/Sortino are computed PER-TRADE (not per-day) when there are
    enough trades to make the number meaningful. They are annualized
    assuming ~252 trading days × ~2 trades/day = ~500 trades/year.
    """
    realized_pnl:   float = 0.0
    trade_count:    int = 0
    win_count:      int = 0
    loss_count:     int = 0
    breakeven_count: int = 0
    win_rate:       float = 0.0
    profit_factor:  Optional[float] = None  # None = no losses (∞) or no trades
    gross_profit:   float = 0.0
    gross_loss:     float = 0.0
    avg_win:        float = 0.0
    avg_loss:       float = 0.0
    largest_win:    float = 0.0
    largest_loss:   float = 0.0
    max_drawdown:   float = 0.0           # peak-to-trough on cumulative pnl
    # Risk-adjusted (None when too few trades to be meaningful):
    sharpe:         Optional[float] = None    # annualized; assumes ~500 trades/yr
    sortino:        Optional[float] = None    # same, downside-only
    calmar:         Optional[float] = None    # realized_pnl / max_drawdown
    expectancy:     float = 0.0           # avg pnl per trade
    period_start:   Optional[str] = None
    period_end:     Optional[str] = None
    owner:          Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DailyPnL:
    date:           str                   # YYYY-MM-DD
    realized_pnl:   float
    trade_count:    int
    win_count:      int
    loss_count:     int
    breakeven_count: int = 0              # pnl == 0 exactly (e.g. fill at same price)
    largest_win:    float = 0.0
    largest_loss:   float = 0.0
    by_model:       dict[str, float] = field(default_factory=dict)


@dataclass
class EquityPoint:
    """One point on the equity curve."""
    date:           str                   # YYYY-MM-DD
    equity:         float                 # cumulative pnl + starting (optional)
    daily_pnl:      float
    drawdown:       float                 # peak − equity, non-negative
    drawdown_pct:   float                 # drawdown as % of peak


@dataclass
class MonthlyCell:
    """One cell in a year × month returns matrix."""
    year:           int
    month:          int                   # 1..12
    realized_pnl:   float
    trade_count:    int
    win_rate:       float


# ── Helpers ─────────────────────────────────────────────────────────────


def _today_iso() -> str:
    return dt.datetime.now(ET).date().isoformat()


def _build_where(owner: Optional[str], paper_mode: Optional[int],
                  extra: str = "") -> tuple[str, list]:
    """Construct WHERE clause + param list for the common filters."""
    clauses = ["status = 'closed'", "pnl_dollar IS NOT NULL"]
    params: list = []
    if owner is not None:
        clauses.append("model = ?")
        params.append(owner)
    if paper_mode is not None:
        clauses.append("paper_mode = ?")
        params.append(int(paper_mode))
    if extra:
        clauses.append(extra)
    return (" WHERE " + " AND ".join(clauses), params)


# ── Public API ─────────────────────────────────────────────────────────


def pnl_for_date(date: str, *, owner: Optional[str] = None,
                  paper_mode: Optional[int] = None) -> PnLReport:
    """All closed trades whose `date` column = `date` (YYYY-MM-DD)."""
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    where, params = _build_where(owner, paper_mode, "date = ?")
    params.append(date)
    rows = db._conn().execute(
        f"SELECT pnl_dollar FROM model_trades{where}", params
    ).fetchall()
    return _summarize([float(r["pnl_dollar"] or 0) for r in rows],
                      period_start=date, period_end=date, owner=owner)


def pnl_today(*, owner: Optional[str] = None,
              paper_mode: Optional[int] = None) -> PnLReport:
    return pnl_for_date(_today_iso(), owner=owner, paper_mode=paper_mode)


def pnl_for_range(start: str, end: str, *,
                  owner: Optional[str] = None,
                  paper_mode: Optional[int] = None) -> PnLReport:
    """Inclusive date range [start, end]."""
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    where, params = _build_where(
        owner, paper_mode, "date >= ? AND date <= ?"
    )
    params.extend([start, end])
    rows = db._conn().execute(
        f"SELECT pnl_dollar FROM model_trades{where}", params
    ).fetchall()
    return _summarize([float(r["pnl_dollar"] or 0) for r in rows],
                      period_start=start, period_end=end, owner=owner)


def pnl_for_month(year: int, month: int, *,
                  owner: Optional[str] = None,
                  paper_mode: Optional[int] = None) -> PnLReport:
    first = dt.date(year, month, 1)
    # End of month: take last day
    if month == 12:
        last = dt.date(year, 12, 31)
    else:
        last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    return pnl_for_range(first.isoformat(), last.isoformat(),
                         owner=owner, paper_mode=paper_mode)


def pnl_for_year(year: int, *,
                  owner: Optional[str] = None,
                  paper_mode: Optional[int] = None) -> PnLReport:
    return pnl_for_range(f"{year}-01-01", f"{year}-12-31",
                          owner=owner, paper_mode=paper_mode)


def pnl_lifetime(*, owner: Optional[str] = None,
                  paper_mode: Optional[int] = None) -> PnLReport:
    """Every closed trade, ever."""
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    where, params = _build_where(owner, paper_mode)
    rows = db._conn().execute(
        f"SELECT pnl_dollar, date FROM model_trades{where} ORDER BY date ASC",
        params,
    ).fetchall()
    pnls = [float(r["pnl_dollar"] or 0) for r in rows]
    start = rows[0]["date"] if rows else None
    end = rows[-1]["date"] if rows else None
    return _summarize(pnls, period_start=start, period_end=end, owner=owner)


def calendar_for_month(year: int, month: int, *,
                       owner: Optional[str] = None,
                       paper_mode: Optional[int] = None
                       ) -> list[DailyPnL]:
    """One row per calendar day in the month. Days with no trades are
    represented with realized_pnl=0 trade_count=0 so the calendar
    grid renders consistently."""
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()

    first = dt.date(year, month, 1)
    if month == 12:
        last = dt.date(year, 12, 31)
    else:
        last = dt.date(year, month + 1, 1) - dt.timedelta(days=1)

    where, params = _build_where(
        owner, paper_mode, "date >= ? AND date <= ?"
    )
    params.extend([first.isoformat(), last.isoformat()])
    rows = db._conn().execute(
        f"SELECT date, model, pnl_dollar FROM model_trades{where}",
        params,
    ).fetchall()

    # Bucket by date
    by_date: dict[str, list[tuple[str, float]]] = {}
    for r in rows:
        d = r["date"]
        by_date.setdefault(d, []).append(
            (r["model"], float(r["pnl_dollar"] or 0))
        )

    out: list[DailyPnL] = []
    cur = first
    while cur <= last:
        iso = cur.isoformat()
        entries = by_date.get(iso, [])
        pnls = [p for _, p in entries]
        wins = sum(1 for p in pnls if p > 0)
        losses = sum(1 for p in pnls if p < 0)
        by_model: dict[str, float] = {}
        for m, p in entries:
            by_model[m] = by_model.get(m, 0.0) + p
        out.append(DailyPnL(
            date=iso,
            realized_pnl=round(sum(pnls), 2),
            trade_count=len(pnls),
            win_count=wins,
            loss_count=losses,
            largest_win=round(max(pnls), 2) if pnls else 0.0,
            largest_loss=round(min(pnls), 2) if pnls else 0.0,
            by_model={k: round(v, 2) for k, v in by_model.items()},
        ))
        cur += dt.timedelta(days=1)
    return out


def equity_curve(start: str, end: str, *,
                  owner: Optional[str] = None,
                  paper_mode: Optional[int] = None,
                  starting_equity: float = 0.0) -> list[EquityPoint]:
    """Cumulative P&L equity curve, one point per day with trades.

    Returns ascending by date. `starting_equity` shifts the baseline so
    callers that know the starting capital can plot equity ($3k → $X)
    instead of pure P&L (0 → P&L). Drawdown is computed against the
    running peak of the equity curve.
    """
    days = daily_pnl(start, end, owner=owner, paper_mode=paper_mode)
    out: list[EquityPoint] = []
    equity = starting_equity
    peak = starting_equity
    for d in days:
        equity += d.realized_pnl
        peak = max(peak, equity)
        dd = peak - equity
        dd_pct = (dd / peak * 100.0) if peak > 0 else 0.0
        out.append(EquityPoint(
            date=d.date,
            equity=round(equity, 2),
            daily_pnl=d.realized_pnl,
            drawdown=round(dd, 2),
            drawdown_pct=round(dd_pct, 2),
        ))
    return out


def monthly_matrix(year: int, *,
                    owner: Optional[str] = None,
                    paper_mode: Optional[int] = None
                    ) -> list[MonthlyCell]:
    """12 cells (Jan..Dec) for a given year. Empty months show
    realized_pnl=0 trade_count=0 so the matrix renders cleanly."""
    out: list[MonthlyCell] = []
    for month in range(1, 13):
        r = pnl_for_month(year, month, owner=owner, paper_mode=paper_mode)
        out.append(MonthlyCell(
            year=year, month=month,
            realized_pnl=r.realized_pnl,
            trade_count=r.trade_count,
            win_rate=r.win_rate,
        ))
    return out


def daily_pnl(start: str, end: str, *,
              owner: Optional[str] = None,
              paper_mode: Optional[int] = None) -> list[DailyPnL]:
    """One row per day that had ≥1 trade, ascending date."""
    from project003.broker.trade_logger import get_trade_log_db
    db = get_trade_log_db()
    where, params = _build_where(
        owner, paper_mode, "date >= ? AND date <= ?"
    )
    params.extend([start, end])
    rows = db._conn().execute(
        f"SELECT date, model, pnl_dollar FROM model_trades{where} "
        f"ORDER BY date ASC",
        params,
    ).fetchall()
    by_date: dict[str, list[tuple[str, float]]] = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(
            (r["model"], float(r["pnl_dollar"] or 0))
        )
    out: list[DailyPnL] = []
    for d in sorted(by_date.keys()):
        entries = by_date[d]
        pnls = [p for _, p in entries]
        wins = sum(1 for p in pnls if p > 0)
        losses = sum(1 for p in pnls if p < 0)
        breakevens = sum(1 for p in pnls if p == 0)
        by_model: dict[str, float] = {}
        for m, p in entries:
            by_model[m] = by_model.get(m, 0.0) + p
        out.append(DailyPnL(
            date=d, realized_pnl=round(sum(pnls), 2),
            trade_count=len(pnls), win_count=wins, loss_count=losses,
            breakeven_count=breakevens,
            largest_win=round(max(pnls), 2) if pnls else 0.0,
            largest_loss=round(min(pnls), 2) if pnls else 0.0,
            by_model={k: round(v, 2) for k, v in by_model.items()},
        ))
    return out


# ── Aggregation core ───────────────────────────────────────────────────


def _summarize(pnls: list[float], *, period_start: Optional[str] = None,
                period_end: Optional[str] = None,
                owner: Optional[str] = None) -> PnLReport:
    if not pnls:
        return PnLReport(period_start=period_start,
                          period_end=period_end, owner=owner)

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    breakeven = [p for p in pnls if p == 0]
    gross_profit = sum(wins)
    gross_loss = sum(losses)

    profit_factor: Optional[float] = (
        gross_profit / abs(gross_loss) if losses else None
    )
    if not wins:
        profit_factor = 0.0  # zero when there are losses but no wins

    # Max drawdown on the cumulative curve
    cum = 0.0
    peak = 0.0
    mdd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)

    # Risk-adjusted metrics (annualized per-trade Sharpe/Sortino).
    # Need ≥ 20 trades for the number to mean anything; below that
    # the per-trade variance dominates and the ratio is noise.
    sharpe: Optional[float] = None
    sortino: Optional[float] = None
    if len(pnls) >= 20:
        mean = sum(pnls) / len(pnls)
        var = sum((p - mean) ** 2 for p in pnls) / len(pnls)
        std = var ** 0.5
        if std > 0:
            # Annualize: ~500 trades/year (~2/day × 252 days)
            sharpe = (mean / std) * (500 ** 0.5)
        # Sortino uses downside deviation only
        downside = [p for p in pnls if p < 0]
        if len(downside) >= 5:
            dvar = sum(p ** 2 for p in downside) / len(downside)
            dstd = dvar ** 0.5
            if dstd > 0:
                sortino = (mean / dstd) * (500 ** 0.5)

    calmar: Optional[float] = (
        sum(pnls) / mdd if mdd > 0 else None
    )

    return PnLReport(
        realized_pnl=round(sum(pnls), 2),
        trade_count=len(pnls),
        win_count=len(wins),
        loss_count=len(losses),
        breakeven_count=len(breakeven),
        win_rate=round(len(wins) / len(pnls), 4) if pnls else 0.0,
        profit_factor=(round(profit_factor, 3)
                       if profit_factor is not None else None),
        gross_profit=round(gross_profit, 2),
        gross_loss=round(gross_loss, 2),
        avg_win=round(gross_profit / len(wins), 2) if wins else 0.0,
        avg_loss=round(gross_loss / len(losses), 2) if losses else 0.0,
        largest_win=round(max(wins), 2) if wins else 0.0,
        largest_loss=round(min(losses), 2) if losses else 0.0,
        max_drawdown=round(mdd, 2),
        sharpe=round(sharpe, 3) if sharpe is not None else None,
        sortino=round(sortino, 3) if sortino is not None else None,
        calmar=round(calmar, 3) if calmar is not None else None,
        expectancy=round(sum(pnls) / len(pnls), 2) if pnls else 0.0,
        period_start=period_start, period_end=period_end, owner=owner,
    )
