"""P&L analytics — verify the _summarize aggregator + range helpers
return correct math on known inputs."""
from __future__ import annotations

from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest

from project003.oms.analytics import (
    DailyPnL, PnLReport, _summarize, daily_pnl,
)


def test_summarize_empty_list_returns_zero_report():
    r = _summarize([])
    assert r.realized_pnl == 0.0
    assert r.trade_count == 0
    assert r.win_count == 0
    assert r.loss_count == 0
    assert r.win_rate == 0.0


def test_summarize_all_wins():
    r = _summarize([100, 50, 200])
    assert r.realized_pnl == 350
    assert r.win_count == 3
    assert r.loss_count == 0
    assert r.win_rate == 1.0
    assert r.gross_profit == 350
    assert r.gross_loss == 0
    assert r.avg_win == pytest.approx(350 / 3, abs=0.01)
    assert r.largest_win == 200
    assert r.max_drawdown == 0


def test_summarize_all_losses():
    r = _summarize([-50, -100, -75])
    assert r.realized_pnl == -225
    assert r.win_count == 0
    assert r.loss_count == 3
    assert r.win_rate == 0.0
    assert r.gross_profit == 0
    assert r.gross_loss == -225
    # Profit factor with no wins → 0 (division by abs(loss), but
    # gross_profit is 0, so 0/x = 0)
    # Actually our impl returns inf if no losses, 0/x=0 if no wins
    assert r.profit_factor == 0
    assert r.largest_loss == -100
    # MDD on a pure-loss sequence is the full drawdown
    assert r.max_drawdown == 225


def test_summarize_mixed_with_drawdown():
    # Cumulative: 100, 50, 250, 220, 370, 290, 365
    # Peak after t3 = 250, trough after stop at t5 = 220 → DD from t3 → t5 = 30
    # Peak after t5 = 370, trough at t6 = 290 → DD = 80
    # Max DD = 80
    r = _summarize([100, -50, 200, -30, 150, -80, 75])
    assert r.realized_pnl == 365
    assert r.win_count == 4
    assert r.loss_count == 3
    assert abs(r.win_rate - 4 / 7) < 0.001
    assert r.gross_profit == 525
    assert r.gross_loss == -160
    assert r.profit_factor == pytest.approx(525 / 160, abs=0.01)
    assert r.largest_win == 200
    assert r.largest_loss == -80
    assert r.max_drawdown == 80


def test_summarize_breakeven_trades_classified_separately():
    r = _summarize([100, 0, -50, 0])
    assert r.win_count == 1
    assert r.loss_count == 1
    assert r.breakeven_count == 2
    # WR counts wins only (not breakevens)
    assert r.win_rate == 0.25


def test_summarize_profit_factor_inf_when_no_losses():
    r = _summarize([100, 50])
    # All wins → profit_factor returns None (our sentinel for inf, JSON-safe)
    assert r.profit_factor is None


def test_summarize_max_drawdown_zero_when_monotonic():
    r = _summarize([10, 20, 30, 40, 50])
    assert r.max_drawdown == 0


# ── DailyPnL — breakeven_count ────────────────────────────────────────


def test_dailypnl_breakeven_count_defaults_to_zero():
    """The new field must not break callers that build DailyPnL without
    specifying it (older code paths, tests, ad-hoc construction)."""
    d = DailyPnL(date="2026-05-18", realized_pnl=100.0,
                 trade_count=3, win_count=2, loss_count=1)
    assert d.breakeven_count == 0
    # Field survives serialization (UI reads JSON, so this matters).
    assert "breakeven_count" in asdict(d)


def test_dailypnl_breakeven_count_explicit():
    d = DailyPnL(date="2026-05-18", realized_pnl=50.0,
                 trade_count=4, win_count=2, loss_count=1,
                 breakeven_count=1)
    assert d.breakeven_count == 1


def test_daily_pnl_counts_breakeven_trades_per_day():
    """End-to-end: daily_pnl() reads from the trade log and must surface
    the count of pnl==0 trades per day. Today's $0 trade was invisible
    in the UI because this field wasn't populated; that's the regression
    we're guarding against."""
    fake_rows = [
        # day 1: 2 wins, 1 loss, 1 breakeven → wr=50%, be=1
        {"date": "2026-05-18", "model": "model002", "pnl_dollar": 60.0},
        {"date": "2026-05-18", "model": "model002", "pnl_dollar": -49.0},
        {"date": "2026-05-18", "model": "model002", "pnl_dollar": 34.0},
        {"date": "2026-05-18", "model": "model002", "pnl_dollar": 0.0},
        # day 2: all wins, no breakevens
        {"date": "2026-05-19", "model": "model002", "pnl_dollar": 10.0},
        {"date": "2026-05-19", "model": "model002", "pnl_dollar": 20.0},
    ]
    fake_cursor = MagicMock()
    fake_cursor.fetchall.return_value = fake_rows
    fake_conn = MagicMock()
    fake_conn.execute.return_value = fake_cursor
    fake_db = MagicMock()
    fake_db._conn.return_value = fake_conn

    with patch("project003.broker.trade_logger.get_trade_log_db",
               return_value=fake_db):
        out = daily_pnl("2026-05-18", "2026-05-19", paper_mode=0)

    by_date = {d.date: d for d in out}
    d1 = by_date["2026-05-18"]
    assert d1.trade_count == 4
    assert d1.win_count == 2
    assert d1.loss_count == 1
    assert d1.breakeven_count == 1
    d2 = by_date["2026-05-19"]
    assert d2.trade_count == 2
    assert d2.win_count == 2
    assert d2.loss_count == 0
    assert d2.breakeven_count == 0
