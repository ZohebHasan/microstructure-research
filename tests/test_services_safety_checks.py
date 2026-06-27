"""Tests for the broker-layer safety checks in services.execute_exit.

The broker pipeline enforces three invariants before any SELL is fired:

  1. owner is in KNOWN_OWNERS (validate_owner)
  2. registry says the caller actually owns the OSI (no cross-owner SELLs)
  3. IBKR actually holds qty > 0 of that OSI (no naked-short attempts)

If (3) fails, the registry is auto-reconciled (stale row closed).

These tests stub get_option_position + _ib_call so we don't need a live
IBKR connection. The registry uses a temp SQLite DB.
"""
from __future__ import annotations

import pathlib
import threading
from unittest.mock import patch

import pytest

from project003.broker.services import FillResult, execute_exit


@pytest.fixture
def registry(tmp_path, monkeypatch):
    from project003.positions import registry as r
    from project003 import state_paths
    test_db = pathlib.Path(tmp_path) / "test.db"
    monkeypatch.setattr(state_paths, "accounting_db", lambda: test_db)
    monkeypatch.setattr(r, "_RUNTIME", pathlib.Path(tmp_path))
    monkeypatch.setattr(r, "_local", threading.local())
    monkeypatch.setattr(r, "_inited_modes", set())
    r.init_db()
    return r


# ─── Check 1: owner validation ────────────────────────────────────────

def test_execute_exit_unknown_owner_raises(registry):
    with pytest.raises(ValueError, match="unknown owner"):
        execute_exit(
            osi_symbol="X", contracts=1, bid=5.0, ask=5.1,
            owner="bogus_owner",
        )


# ─── Check 2: registry ownership mismatch ─────────────────────────────

def test_execute_exit_cross_owner_refused(registry):
    """Manual cannot SELL a position the registry says belongs to model001."""
    registry.record_open(
        owner="model001", trade_id="t1", broker="ibkr",
        osi_symbol="ALGOPOS", qty=2, avg_price=5.0,
    )

    fills = execute_exit(
        osi_symbol="ALGOPOS", contracts=2, bid=5.0, ask=5.1,
        owner="manual",
    )
    assert len(fills) == 1
    f = fills[0]
    assert f.success is False
    assert "ownership_mismatch" in (f.error or "")
    # Registry untouched — algo still owns it.
    assert registry.get_owner_of("ibkr", "ALGOPOS") == "model001"


# ─── Check 3: broker-flat (would-be naked short) ──────────────────────

def test_execute_exit_broker_flat_refused_and_registry_reconciled(registry):
    """If broker reports qty=0, the SELL is refused and the stale registry
    row is auto-closed so the next entry isn't blocked."""
    registry.record_open(
        owner="manual", trade_id="m1", broker="ibkr",
        osi_symbol="STALE", qty=1, avg_price=5.0,
    )

    with patch(
        "project003.broker.orders.get_option_position",
        return_value={"qty": 0, "avg_price": 0.0, "last_price": 0.0},
    ):
        fills = execute_exit(
            osi_symbol="STALE", contracts=1, bid=5.0, ask=5.1,
            owner="manual",
        )

    assert len(fills) == 1
    f = fills[0]
    assert f.success is False
    assert f.error == "broker_flat_no_long_to_close"
    # Stale row auto-cleaned.
    assert registry.get_open_positions() == []


def test_execute_exit_broker_flat_with_no_registry_row_still_refused(registry):
    """Defensive — even if registry has nothing, we refuse the SELL when
    broker is flat. This is the catch-all that prevents accidental naked
    shorts even if registry-side bookkeeping is bypassed somehow."""
    with patch(
        "project003.broker.orders.get_option_position",
        return_value={"qty": 0, "avg_price": 0.0, "last_price": 0.0},
    ):
        fills = execute_exit(
            osi_symbol="NEVER_OPENED", contracts=1, bid=5.0, ask=5.1,
            owner="manual",
        )
    assert len(fills) == 1
    assert fills[0].success is False
    assert fills[0].error == "broker_flat_no_long_to_close"


# ─── Happy path: all guards pass, broker call would proceed ───────────

def test_execute_exit_all_guards_pass_proceeds_to_broker(registry):
    """When owner is valid, registry agrees, and broker has the long, the
    function proceeds to the IBKR call. We stub _ib_call to confirm it's
    invoked rather than short-circuited."""
    registry.record_open(
        owner="manual", trade_id="m1", broker="ibkr",
        osi_symbol="LONG_HELD", qty=2, avg_price=5.0,
    )

    fake_fill = FillResult(
        broker="ibkr", success=True,
        order_id="123", filled_qty=2, filled_price=5.50,
        latency_ms=12.3, phase="paper_market",
    )

    with patch(
        "project003.broker.orders.get_option_position",
        return_value={"qty": 2, "avg_price": 5.0, "last_price": 5.0},
    ), patch(
        "project003.broker.orders._ib_call",
        return_value=fake_fill,
    ), patch(
        "project003.broker.pricing._is_adverse_momentum", return_value=False,
    ):
        fills = execute_exit(
            osi_symbol="LONG_HELD", contracts=2, bid=5.4, ask=5.6,
            owner="manual", execution_style="market",
        )

    assert len(fills) == 1
    assert fills[0].success is True
    assert fills[0].filled_qty == 2

    # Registry decremented to closed (qty=2 fill closed the position).
    assert registry.get_open_positions() == []


def test_execute_exit_partial_fill_decrements_registry_but_keeps_open(registry):
    registry.record_open(
        owner="manual", trade_id="m1", broker="ibkr",
        osi_symbol="HELD", qty=3, avg_price=5.0,
    )
    partial_fill = FillResult(
        broker="ibkr", success=True, order_id="x",
        filled_qty=1, filled_price=5.5, latency_ms=10.0, phase="paper_market",
    )
    with patch(
        "project003.broker.orders.get_option_position",
        return_value={"qty": 3, "avg_price": 5.0, "last_price": 5.0},
    ), patch(
        "project003.broker.orders._ib_call", return_value=partial_fill,
    ), patch(
        "project003.broker.pricing._is_adverse_momentum", return_value=False,
    ):
        execute_exit(
            osi_symbol="HELD", contracts=1, bid=5.4, ask=5.6,
            owner="manual", execution_style="market",
        )

    rows = registry.get_open_positions()
    assert len(rows) == 1
    assert rows[0]["qty"] == 2  # 3 - 1


# ─── exit_pct fractional handling ─────────────────────────────────────

def test_execute_exit_zero_qty_returns_empty(registry):
    """contracts × exit_pct/100 rounds to 0 → no order placed at all."""
    registry.record_open(
        owner="manual", trade_id="m1", broker="ibkr",
        osi_symbol="X", qty=1, avg_price=5.0,
    )
    # exit_pct=0 means zero contracts to sell.
    with patch(
        "project003.broker.orders.get_option_position",
        return_value={"qty": 1, "avg_price": 5.0, "last_price": 5.0},
    ):
        fills = execute_exit(
            osi_symbol="X", contracts=1, bid=5.0, ask=5.1,
            exit_pct=0.0, owner="manual",
        )
    assert fills == []
    # Registry unchanged.
    assert len(registry.get_open_positions()) == 1


# ─── _register_entry_fills (registry write side of entries) ───────────

def test_register_entry_fills_writes_registry_only_for_success(registry):
    from project003.broker.services import _register_entry_fills

    success_fill = FillResult(
        broker="ibkr", success=True, order_id="ok",
        filled_qty=2, filled_price=5.50, latency_ms=10.0, phase="paper",
    )
    failed_fill = FillResult(
        broker="ibkr", success=False, error="paper_timeout",
    )

    _register_entry_fills(
        [success_fill, failed_fill],
        owner="manual", trade_id="t1", osi="X",
    )

    rows = registry.get_open_positions()
    assert len(rows) == 1
    assert rows[0]["qty"] == 2  # only the success counted
    assert rows[0]["avg_price"] == 5.50


def test_register_entry_fills_skips_zero_qty_fills(registry):
    from project003.broker.services import _register_entry_fills
    zero_fill = FillResult(
        broker="ibkr", success=True, filled_qty=0, filled_price=0.0,
    )
    _register_entry_fills(
        [zero_fill], owner="manual", trade_id="t1", osi="X",
    )
    assert registry.get_open_positions() == []
