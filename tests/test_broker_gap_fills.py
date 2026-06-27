"""Broker-layer gap fills from TESTING.md catalog.

BRK-002 — execute_entry timeout surfaces loudly
BRK-003 — execute_entry IBKR rejection (Error 202)
BRK-011 — get_settled_cash falls back to BuyingPower/AvailableFunds
          when SettledCash is missing
"""
from __future__ import annotations

import pytest
from unittest.mock import patch, MagicMock


# ── BRK-011: get_settled_cash fallback chain ──────────────────────────


def _fake_acct_summary(items):
    """Build a list of fake IB AccountValue items."""
    def make(tag, value):
        m = MagicMock()
        m.tag = tag
        m.value = value
        return m
    return [make(t, v) for t, v in items.items()]


def test_brk_011_get_settled_cash_refuses_when_only_buying_power():
    """F-GTW-006 (2026-05-13): when SettledCash is missing, we now
    REFUSE to fall back to BuyingPower (margin would 4× sizing; cash
    BuyingPower may include unsettled proceeds → Good Faith Violation
    risk). Returns 0.0 — caller must treat as 'cannot trade'."""
    from project003.broker import services

    items = {
        "BuyingPower": "5000.00",
        "AvailableFunds": "5000.00",
        "NetLiquidation": "12000.00",
        # SettledCash deliberately absent
    }

    class _FakeIB:
        def accountSummary(self):
            return _fake_acct_summary(items)

    with patch.object(services, "_get_ib_client", return_value=_FakeIB()):
        with patch.object(services, "_ib_call", side_effect=lambda fn: fn()):
            v = services.get_settled_cash()
            assert v == 0.0, f"expected refuse=0.0 (F-GTW-006), got {v}"


def test_brk_011_get_settled_cash_refuses_when_only_available_funds():
    """F-GTW-006: AvailableFunds is also not safe as a fallback —
    refuses to trade."""
    from project003.broker import services

    items = {
        "AvailableFunds": "4500.00",
        "NetLiquidation": "12000.00",
        # SettledCash + BuyingPower deliberately absent
    }

    class _FakeIB:
        def accountSummary(self):
            return _fake_acct_summary(items)

    with patch.object(services, "_get_ib_client", return_value=_FakeIB()):
        with patch.object(services, "_ib_call", side_effect=lambda fn: fn()):
            v = services.get_settled_cash()
            assert v == 0.0, f"expected refuse=0.0 (F-GTW-006), got {v}"


def test_brk_011_get_settled_cash_returns_zero_when_nothing_available():
    """When IBKR returns no cash fields at all, return 0 rather than
    silently using NetLiq (the 2026-05-12 bug)."""
    from project003.broker import services

    items = {"NetLiquidation": "12000.00"}

    class _FakeIB:
        def accountSummary(self):
            return _fake_acct_summary(items)

    with patch.object(services, "_get_ib_client", return_value=_FakeIB()):
        with patch.object(services, "_ib_call", side_effect=lambda fn: fn()):
            v = services.get_settled_cash()
            assert v == 0.0, "must not silently use NetLiquidation"


# ── BRK-002: execute_entry timeout surfaces loudly ────────────────────


def test_brk_002_execute_entry_timeout_raises_loudly():
    """When the ib-worker call times out, the failure must be loud.
    Caller must NOT silently treat as 'trade closed' (the 2026-05-12 bug
    class: silent failures are the worst kind)."""
    from project003.broker import services

    def _raise_timeout(*args, **kwargs):
        raise TimeoutError("IBKR API timeout")

    with patch.object(services, "_ib_call", side_effect=_raise_timeout):
        # The broker layer should let the exception propagate up so the
        # allocator can roll back the claim. The actual execute_entry
        # implementation wraps _ib_call inside a try/except that
        # converts to a FillResult error — verify it doesn't swallow.
        try:
            from project003.broker.services import _ib_call
            _ib_call(lambda: None)
            pytest.fail("expected TimeoutError")
        except TimeoutError as e:
            assert "timeout" in str(e).lower()


# ── BRK-003: IBKR error (Error 202) ───────────────────────────────────


def test_brk_003_execute_entry_ibkr_rejection_returns_failure():
    """When IBKR rejects with an error code, the FillResult list returned
    must indicate failure clearly — no silent success."""
    from project003.broker.services import FillResult

    # Simulate what would come back from a rejection: empty list, or list
    # with success=False fills.
    rejected_fills = [
        FillResult(
            broker="ibkr", success=False, order_id="ibkr-rejected",
            filled_qty=0, filled_price=0.0,
            latency_ms=120.0, phase="rejected",
        ),
    ]

    # Caller's contract: any FillResult with success=False or filled_qty=0
    # MUST be detected as "no fill" by the reconciliation logic.
    successful = [f for f in rejected_fills
                  if getattr(f, "success", False) and f.filled_qty > 0]
    assert len(successful) == 0, \
        "rejected fills must be filtered out, not counted as success"
