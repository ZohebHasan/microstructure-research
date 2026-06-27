"""Typed builders for option orders — the ONLY way an option order
gets constructed in this codebase.

Why this module exists: on 2026-05-13 09:50 ET, model 001's cascade
fired a SELL to close a TSLA260513P00440000 long. The order was built
as `LimitOrder("SELL", qty, price)` followed by `order.openClose = "C"
if is_exit else "O"`. Somewhere along the path, `is_exit` defaulted
to False — the SELL went to IBKR with `openClose=""`, which IBKR's
cash-account risk engine interpreted as "open a naked short" and
silently cancelled (Error 202, empty reason). The cascade thought it
had locked in +$251; the put was still held; TSLA closed above $440;
the position expired worthless. **Loss: ~$740.**

The post-mortem: the failure surface was a runtime parameter
(`is_exit`) that callers could get wrong. A guardrail (`place_option_
order` in `order_invariant.py`) was added to catch this AT THE
NETWORK BOUNDARY, but the user correctly pointed out that "detect at
the network boundary" is still admitting the design is broken.

This module's contract:

  - `buy_to_open_*` and `sell_to_close_*` are the ONLY ways an option
    order gets constructed. The action and `openClose` flag are
    inseparable in the function name. No caller-supplied parameter
    controls the open/close direction.
  - We do not short. There is no `sell_to_open` or `buy_to_close`
    builder — those aren't reachable code paths on a cash account.
  - A static test (`tests/test_option_order_construction.py`)
    enforces this by grepping the codebase: any raw
    `LimitOrder("SELL", ...)`, `MarketOrder("SELL", ...)`, or
    `StopOrder("SELL", ...)` outside this module fails the test.

The pre-existing `_place_option_order` guard in `order_invariant.py`
remains as a belt-and-suspenders check at the IBKR boundary, but
should be dead code if every caller uses these builders.
"""
from __future__ import annotations


def buy_to_open_limit(qty: int, limit_price: float, tif: str = "DAY"):
    """Limit BUY that opens a new long option position.
    `openClose='O'` is set unconditionally."""
    from ib_insync import LimitOrder
    o = LimitOrder("BUY", qty, limit_price, tif=tif)
    o.openClose = "O"
    return o


def sell_to_close_limit(qty: int, limit_price: float, tif: str = "DAY"):
    """Limit SELL that closes an existing long option position.
    `openClose='C'` is set unconditionally — without it, IBKR's cash-
    account risk engine rejects the order as a naked short attempt
    (Error 202, empty reason)."""
    from ib_insync import LimitOrder
    o = LimitOrder("SELL", qty, limit_price, tif=tif)
    o.openClose = "C"
    return o


def buy_to_open_market(qty: int, tif: str = "DAY"):
    """Market BUY that opens a new long option position."""
    from ib_insync import MarketOrder
    o = MarketOrder("BUY", qty)
    o.tif = tif
    o.openClose = "O"
    return o


def sell_to_close_market(qty: int, tif: str = "DAY"):
    """Market SELL that closes an existing long option position.
    Used by the 30s limit-chase fallback in `negotiation` and by
    operator-triggered market exits."""
    from ib_insync import MarketOrder
    o = MarketOrder("SELL", qty)
    o.tif = tif
    o.openClose = "C"
    return o


def sell_to_close_stop(qty: int, stop_price: float, tif: str = "DAY"):
    """Stop SELL that closes an existing long option position when the
    price drops through `stop_price`. Used by `BrokerStopManager` as
    the broker-native disaster stop."""
    from ib_insync import StopOrder
    o = StopOrder("SELL", qty, round(float(stop_price), 2), tif=tif)
    o.openClose = "C"
    return o
