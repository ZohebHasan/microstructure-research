"""Phase 2 — Integration tests.

Verify multi-component interactions. The happy-path tests that needed
a real broker fill to drive allocator → OMS → broker → DB now live in
the integration suite; what remains here is the pure-logic subset:
OMS restart rehydration, the pre-broker insufficient-cash refusal, and
the migration-alert status snapshot.

INT-005 — OMS rehydrates active orders after restart; lifecycle continues
INT-007 — Insufficient settled cash refuses gracefully at the gate
INT-009 — Migration alert at $40K propagates through status snapshot
"""
from __future__ import annotations

import datetime as dt
import sys
import time
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest


ET = ZoneInfo("America/New_York")
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))


@pytest.fixture
def fresh_system(tmp_path):
    """Builds a clean allocator + OMS pair in paper mode with both
    owners registered. Returns (allocator, oms).

    Offline, `initialize`/`start_session` can't reach IBKR, so the
    pool/budget are pinned directly and the periodic re-sync is parked
    far in the future so it can't clobber the pinned `_pool`."""
    from project003.allocator import CapitalAllocator
    from project003.oms.persistence import OrderStore
    from project003.oms.manager import OrderManager
    import project003.oms.manager as oms_mod

    oms_mod._oms = OrderManager(OrderStore(tmp_path / "oms.db"))

    with patch("project003.positions.get_open_positions", return_value=[]):
        a = CapitalAllocator()
        a.initialize(paper_mode=True)
        a.register_owner("model001", want_pct=0.30, min_pct=0.05,
                          expected_daily_entries=1)
        a.register_owner("model002", want_pct=0.15, min_pct=0.0,
                          expected_daily_entries=4, min_contracts_floor=1)
        a.start_session(dt.date(2026, 5, 13), budget_override=3000.0)
        a._pool = 3000.0
        a._session_budget = 3000.0
        a._last_ibkr_sync_epoch = time.time() + 10_000.0
        yield a, oms_mod._oms


def test_int_005_oms_rehydrates_active_orders_across_restart(tmp_path):
    """INT-005: Process crash mid-trade — OMS rehydrates active orders;
    lifecycle continues without data loss."""
    from project003.oms.persistence import OrderStore
    from project003.oms.manager import OrderManager
    from project003.oms import OrderIntent, OrderSide, OrderType, OrderState

    db = tmp_path / "oms.db"

    # Instance #1 — create order, leave in WORKING
    oms1 = OrderManager(OrderStore(db))
    o1 = oms1.submit(
        owner="model002", intent=OrderIntent.ENTRY, trade_id="int_005",
        osi_symbol="X", side=OrderSide.BUY, order_type=OrderType.LMT,
        qty=1, limit_price=6.0,
    )
    oms1.mark_submitted_to_broker(o1.order_id)
    oms1.mark_working(o1.order_id)
    # simulate crash — discard oms1
    del oms1

    # Instance #2 — rebuild from same DB
    oms2 = OrderManager(OrderStore(db))
    active = oms2.get_active_orders()
    assert len(active) == 1
    assert active[0].order_id == o1.order_id
    assert active[0].state == OrderState.WORKING

    # Continue lifecycle
    oms2.record_fill(o1.order_id, fill_qty=1, fill_price=6.0)
    final = oms2.get(o1.order_id)
    assert final.state == OrderState.FILLED


def test_int_007_insufficient_settled_cash_refused_at_gate(fresh_system):
    """INT-007: When live SettledCash < required, allocator refuses
    cleanly before any broker/OMS state changes."""
    a, oms = fresh_system

    # Drain pool to below 1-contract cost
    a._pool = 400.0

    r = a.submit_entry(
        owner="model002", direction="long", trade_id="int_007",
        osi_symbol="X", bid=5.95, ask=6.05,
    )
    assert not r.success
    assert r.error == "insufficient_settled_cash"

    # OMS has no entry order for this trade_id (refused at allocator gate)
    from project003.oms import OrderIntent
    orders = oms._store.query(trade_id="int_007", intent=OrderIntent.ENTRY)
    assert orders == []


def test_int_009_migration_alert_propagates_through_status(tmp_path):
    """INT-009: Pool ≥ $40K triggers migration_alert in status snapshot."""
    from project003.allocator import CapitalAllocator
    with patch("project003.positions.get_open_positions", return_value=[]):
        a = CapitalAllocator()
        a.initialize(paper_mode=True)
        a.start_session(dt.date(2026, 5, 13), budget_override=42_000.0)
        a._pool = 42_000.0
        a._last_ibkr_sync_epoch = time.time() + 10_000.0
        s = a.status()
    assert s["migration_alert"] is True
    assert s["session_budget"] == 42_000.0
    assert s["migration_alert_threshold"] == 40_000.0
