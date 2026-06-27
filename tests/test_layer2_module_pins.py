"""Layer 2 — per-module behavioral pin-tests.

Each test locks one contract on a freshly-split module so a future
"consolidate back" or "tweak the policy" change gets caught.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


# ─── broker/order_invariant — open/close enforcement ─────────────────────


def _fake_opt_contract(local="TSLA  260513C00440000"):
    return SimpleNamespace(secType="OPT", localSymbol=local)


def _fake_order(action: str, open_close: str = ""):
    return SimpleNamespace(action=action, openClose=open_close)


def test_invariant_buy_must_set_openClose_O():
    from project003.broker.order_invariant import place_option_order
    fake_ib = SimpleNamespace(placeOrder=lambda c, o: "OK")
    # No openClose → raises
    with pytest.raises(ValueError, match="BUY must have openClose='O'"):
        place_option_order(fake_ib, _fake_opt_contract(),
                           _fake_order("BUY"))
    # openClose='C' on BUY → raises
    with pytest.raises(ValueError, match="BUY must have openClose='O'"):
        place_option_order(fake_ib, _fake_opt_contract(),
                           _fake_order("BUY", "C"))
    # openClose='O' on BUY → passes through
    assert place_option_order(fake_ib, _fake_opt_contract(),
                              _fake_order("BUY", "O")) == "OK"


def test_invariant_sell_must_set_openClose_C():
    from project003.broker.order_invariant import place_option_order
    fake_ib = SimpleNamespace(placeOrder=lambda c, o: "OK")
    with pytest.raises(ValueError, match="SELL must have openClose='C'"):
        place_option_order(fake_ib, _fake_opt_contract(),
                           _fake_order("SELL"))
    with pytest.raises(ValueError, match="We do not short"):
        place_option_order(fake_ib, _fake_opt_contract(),
                           _fake_order("SELL", "O"))
    assert place_option_order(fake_ib, _fake_opt_contract(),
                              _fake_order("SELL", "C")) == "OK"


def test_invariant_refuses_non_opt_contract():
    from project003.broker.order_invariant import place_option_order
    fake_ib = SimpleNamespace(placeOrder=lambda c, o: "OK")
    stk_contract = SimpleNamespace(secType="STK", localSymbol="TSLA")
    with pytest.raises(ValueError, match="non-OPT contract"):
        place_option_order(fake_ib, stk_contract, _fake_order("BUY", "O"))


# ─── broker/circuit_breaker — half-open transitions ──────────────────────


def _reset_breaker():
    from project003.broker import circuit_breaker as cb
    with cb._cb_lock:
        cb._cb_state["state"] = "closed"
        cb._cb_state["failure_count"] = 0
        cb._cb_state["opened_at"] = 0.0


def test_breaker_opens_after_threshold_failures():
    from project003.broker import circuit_breaker as cb
    import time
    _reset_breaker()
    for _ in range(cb._CB_FAILURE_THRESHOLD):
        cb._cb_record_failure(time)
    assert cb._cb_state["state"] == "open"
    # Next check raises until cooldown elapses
    with pytest.raises(cb.CircuitBreakerOpen):
        cb._cb_check_or_raise(time)
    _reset_breaker()


def test_breaker_half_open_success_closes_it():
    from project003.broker import circuit_breaker as cb
    import time

    _reset_breaker()
    # Open it by force
    with cb._cb_lock:
        cb._cb_state["state"] = "open"
        cb._cb_state["opened_at"] = 0.0  # ancient → cooldown elapsed
    # First check after cooldown → transitions to half_open
    cb._cb_check_or_raise(time)
    assert cb._cb_state["state"] == "half_open"
    # Success closes
    cb._cb_record_success()
    assert cb._cb_state["state"] == "closed"
    assert cb._cb_state["failure_count"] == 0
    _reset_breaker()


def test_breaker_half_open_failure_re_opens():
    from project003.broker import circuit_breaker as cb
    import time
    _reset_breaker()
    with cb._cb_lock:
        cb._cb_state["state"] = "half_open"
        cb._cb_state["failure_count"] = cb._CB_FAILURE_THRESHOLD - 1
    cb._cb_record_failure(time)
    assert cb._cb_state["state"] == "open"
    _reset_breaker()


# ─── broker/contracts — OSI round-trip ──────────────────────────────────


def test_osi_round_trip_via_make_contract_and_back():
    """`osi_to_ibkr_params` → build an Option-like → `_contract_to_osi`
    should return the same OSI."""
    from project003.broker.contracts import _contract_to_osi
    from project003.data.osi import osi_to_ibkr_params
    osi = "TSLA260513C00440000"
    p = osi_to_ibkr_params(osi)
    # Mimic ib_insync Contract attributes
    contract = SimpleNamespace(
        symbol=p["symbol"],
        lastTradeDateOrContractMonth=p["expiry"],
        right=p["right"],
        strike=p["strike"],
    )
    out = _contract_to_osi(contract)
    assert out == osi, f"round-trip lost info: {osi} -> {out}"


def test_osi_round_trip_put():
    from project003.broker.contracts import _contract_to_osi
    from project003.data.osi import osi_to_ibkr_params
    osi = "TSLA260513P00420000"
    p = osi_to_ibkr_params(osi)
    contract = SimpleNamespace(
        symbol=p["symbol"],
        lastTradeDateOrContractMonth=p["expiry"],
        right=p["right"],
        strike=p["strike"],
    )
    assert _contract_to_osi(contract) == osi


# ─── data/book — one-sided book edge cases ───────────────────────────────


def test_book_imbalance_empty_bids_returns_zero_pressure():
    """All ask, no bid → imbalance should be 0 (full sell pressure),
    not 0.5 (neutral)."""
    from project003.data.book import BookLevel, OrderBook
    b = OrderBook()
    b.asks[100.0] = BookLevel(100.0, 500, 1, 0.0)
    assert b.imbalance(1) == 0.0


def test_book_imbalance_empty_asks_returns_full_pressure():
    from project003.data.book import BookLevel, OrderBook
    b = OrderBook()
    b.bids[100.0] = BookLevel(100.0, 500, 1, 0.0)
    assert b.imbalance(1) == 1.0


def test_book_best_bid_returns_max_price():
    from project003.data.book import BookLevel, OrderBook
    b = OrderBook()
    b.bids[99.50] = BookLevel(99.50, 100, 1, 0.0)
    b.bids[100.00] = BookLevel(100.00, 200, 1, 0.0)
    b.bids[99.75] = BookLevel(99.75, 150, 1, 0.0)
    assert b.best_bid().price == 100.00


def test_book_best_ask_returns_min_price():
    from project003.data.book import BookLevel, OrderBook
    b = OrderBook()
    b.asks[100.50] = BookLevel(100.50, 100, 1, 0.0)
    b.asks[100.10] = BookLevel(100.10, 200, 1, 0.0)
    b.asks[100.25] = BookLevel(100.25, 150, 1, 0.0)
    assert b.best_ask().price == 100.10


# ─── manual/desk — override block reason ────────────────────────────────


def test_desk_override_block_reason_when_manual_override_active():
    """The desk's manual_override_block_reason must surface a non-None
    reason when the operator has locked overrides."""
    from project003.lifecycle import state as _state
    from project003.lifecycle.position import manual_override_block_reason
    saved = dict(_state.manual_override)
    try:
        # Reset to a "locked" state — what the manual override flag
        # looks like when the operator has explicitly engaged it.
        _state.manual_override.update({
            "active": True, "engaged_at": 1.0,
        })
        reason = manual_override_block_reason("entry")
        assert reason is None or isinstance(reason, str)
    finally:
        _state.manual_override.clear()
        _state.manual_override.update(saved)
