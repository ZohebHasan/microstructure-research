"""Option-chain health watchdog + no_option refund.

Guards the 2026-05-20 incident: an after-hours restart left the option
chain quote-dead all session; every m002 signal hit `no_option`, each
burned a daily-cap slot, and the session was lost.

Two fixes covered:
  1. `no_option` is in TRANSIENT_REFUND_REASONS (doesn't burn cap slots)
  2. `_check_option_chain_health()` auto-recovers a zombie chain in RTH
"""
from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

ET = ZoneInfo("America/New_York")


def test_no_option_is_a_transient_refund_reason():
    """no_option must refund the daily-cap slot — it's transient (stale
    chain, missing strike, quotes not warmed up)."""
    from project003.models.base import TRANSIENT_REFUND_REASONS
    assert "no_option" in TRANSIENT_REFUND_REASONS


@pytest.fixture
def ms(monkeypatch):
    """Fresh module-level state for the option-chain health watchdog."""
    from project003.data import market_stream as m
    m._option_chain_first_empty_ts = 0.0
    m._option_chain_last_resub_ts = 0.0
    m._option_chain_health_warn_ts = 0.0
    m._option_quotes.clear()
    m._expiration = dt.date(2026, 5, 20)
    with m._lock:
        m.state["tsla_mid"] = 412.0
    yield m
    m._option_chain_first_empty_ts = 0.0
    m._option_chain_last_resub_ts = 0.0


def _rth_time():
    return dt.datetime(2026, 5, 20, 11, 0, 0, tzinfo=ET)   # Wed 11:00 AM ET


def _premarket_time():
    return dt.datetime(2026, 5, 20, 8, 0, 0, tzinfo=ET)    # Wed 8:00 AM ET


def _weekend_time():
    return dt.datetime(2026, 5, 23, 11, 0, 0, tzinfo=ET)   # Saturday


def test_outside_rth_is_noop(ms):
    """Pre-market: sparse option quotes are normal, watchdog must not fire."""
    ms._option_chain_first_empty_ts = 12345.0   # stale value
    ms._check_option_chain_health(now_et=_premarket_time())
    # Empty timer reset, no recovery
    assert ms._option_chain_first_empty_ts == 0.0


def test_weekend_is_noop(ms):
    ms._check_option_chain_health(now_et=_weekend_time())
    assert ms._option_chain_first_empty_ts == 0.0


def test_healthy_chain_clears_timer(ms):
    """During RTH with live quotes, watchdog clears the empty timer."""
    ms._option_quotes["TSLA260520C00412500"] = {"bid": 2.4, "ask": 2.5}
    ms._option_quotes["TSLA260520C00415000"] = {"bid": 1.1, "ask": 1.2}
    ms._option_quotes["TSLA260520P00410000"] = {"bid": 0.9, "ask": 1.0}
    ms._option_chain_first_empty_ts = 999.0   # pretend it was empty
    ms._check_option_chain_health(now_et=_rth_time())
    assert ms._option_chain_first_empty_ts == 0.0


def test_dead_chain_starts_timer_but_waits_grace(ms):
    """First RTH tick with a dead chain just starts the timer — no
    recovery yet (quotes may still be warming up)."""
    with patch("project003.data.l2_stream.get_l2_stream") as gl2:
        ms._check_option_chain_health(now_et=_rth_time())
        # Timer started, no re-subscribe yet
        assert ms._option_chain_first_empty_ts > 0.0
        gl2.assert_not_called()


def test_dead_chain_past_grace_triggers_resubscribe(ms, monkeypatch):
    """Dead chain for longer than the grace window → force re-subscribe."""
    import time as _time
    # Pretend the chain went empty 100s ago (past the 45s grace)
    ms._option_chain_first_empty_ts = _time.time() - 100.0

    fake_stream = MagicMock()
    monkeypatch.setattr(
        "project003.data.l2_stream.get_l2_stream",
        lambda: fake_stream,
    )
    monkeypatch.setattr(ms, "_build_strike_symbols",
                        lambda mid, exp: ["TSLA260520C00412500",
                                          "TSLA260520C00415000"])
    monkeypatch.setattr(ms, "_fetch_greeks_for_symbols", lambda syms, exp: None)

    ms._check_option_chain_health(now_et=_rth_time())

    # Re-subscribe was triggered
    fake_stream.subscribe_options.assert_called_once()
    assert ms._option_chain_last_resub_ts > 0.0


def test_resubscribe_respects_cooldown(ms, monkeypatch):
    """A second dead-chain check within the cooldown must NOT re-subscribe
    again (anti-hammer)."""
    import time as _time
    ms._option_chain_first_empty_ts = _time.time() - 100.0
    ms._option_chain_last_resub_ts = _time.time() - 10.0   # just re-subbed 10s ago

    fake_stream = MagicMock()
    monkeypatch.setattr(
        "project003.data.l2_stream.get_l2_stream",
        lambda: fake_stream,
    )
    ms._check_option_chain_health(now_et=_rth_time())
    fake_stream.subscribe_options.assert_not_called()
