"""Invariant: every option order placed by the system MUST have
`openClose` matching the action — BUY='O' (open long), SELL='C'
(close long). We do not short. The 2026-05-13 cash-mode test
hammered home why this matters: a single SELL without openClose='C'
got auto-cancelled by IBKR, left an orphan, and cost real money.

`_place_option_order` enforces this at the call site. These tests
pin the contract so a future refactor can't quietly regress it.
"""
from types import SimpleNamespace

import pytest

from project003.broker.services import _place_option_order


class _FakeIB:
    """Captures placeOrder calls; never touches the network."""
    def __init__(self):
        self.calls = []

    def placeOrder(self, contract, order):
        self.calls.append((contract, order))
        return SimpleNamespace(order=order, contract=contract)


def _opt(local="TSLA260513C00450000"):
    return SimpleNamespace(secType="OPT", localSymbol=local)


def _stk():
    return SimpleNamespace(secType="STK", localSymbol="TSLA")


def _order(action, open_close=""):
    return SimpleNamespace(action=action, openClose=open_close)


def test_buy_with_open_passes():
    ib = _FakeIB()
    _place_option_order(ib, _opt(), _order("BUY", "O"))
    assert len(ib.calls) == 1


def test_sell_with_close_passes():
    ib = _FakeIB()
    _place_option_order(ib, _opt(), _order("SELL", "C"))
    assert len(ib.calls) == 1


def test_buy_without_openclose_rejected():
    ib = _FakeIB()
    with pytest.raises(ValueError, match="openClose='O'"):
        _place_option_order(ib, _opt(), _order("BUY", ""))
    assert ib.calls == []  # never reached the wire


def test_sell_without_openclose_rejected():
    ib = _FakeIB()
    with pytest.raises(ValueError, match="openClose='C'"):
        _place_option_order(ib, _opt(), _order("SELL", ""))
    assert ib.calls == []


def test_sell_with_open_rejected_naked_short_protection():
    """The exact bug from 2026-05-13: SELL with openClose='O' would
    be interpreted by IBKR as opening a naked short — refused on
    cash accounts, leaking an orphan. Block it before the wire."""
    ib = _FakeIB()
    with pytest.raises(ValueError, match="openClose='C'"):
        _place_option_order(ib, _opt(), _order("SELL", "O"))
    assert ib.calls == []


def test_buy_with_close_rejected():
    ib = _FakeIB()
    with pytest.raises(ValueError, match="openClose='O'"):
        _place_option_order(ib, _opt(), _order("BUY", "C"))
    assert ib.calls == []


def test_non_option_contract_rejected():
    """Stock orders should go through `ib.placeOrder` directly. The
    option helper exists to enforce open/close semantics that don't
    apply to stocks."""
    ib = _FakeIB()
    with pytest.raises(ValueError, match="non-OPT"):
        _place_option_order(ib, _stk(), _order("BUY", "O"))
    assert ib.calls == []


def test_action_case_insensitive():
    """Some callers pass 'buy'/'sell' lowercase. Helper should
    normalize, not reject, as long as openClose is right."""
    ib = _FakeIB()
    _place_option_order(ib, _opt(), _order("buy", "O"))
    _place_option_order(ib, _opt(), _order("sell", "C"))
    assert len(ib.calls) == 2
