"""Phase 7 — Idempotency invariants (regression tests).

These pin the system's "at-most-once" behaviour at the layer where
each write happens. The behaviour itself was already implemented
before Phase 7; these tests exist to keep it that way.

Invariant 3 — OMS refuses a second EXIT order for the same trade_id.

(Invariants 1 & 2 — the allocator's duplicate-submit / open-claim
guards — needed a broker fill to set up their precondition and so
can't run offline; they live in the integration suite now.)
"""
from __future__ import annotations

import pytest


def test_invariant3_oms_refuses_concurrent_exit():
    """OMS refuses a second EXIT order for the same trade_id while one
    is already WORKING. Prevents cascade exit + force-close racing each
    other into IBKR."""
    pytest.importorskip("project003.oms.manager")
    from pathlib import Path
    import tempfile
    from project003.oms.persistence import OrderStore
    from project003.oms.manager import OrderManager
    from project003.oms.order import OrderIntent, OrderSide, OrderType

    with tempfile.TemporaryDirectory() as tmp:
        oms = OrderManager(OrderStore(Path(tmp) / "oms.db"))
        first = oms.submit(
            owner="model002",
            intent=OrderIntent.EXIT,
            trade_id="trade-X",
            osi_symbol="TSLA260513C00450000",
            side=OrderSide.SELL,
            order_type=OrderType.LMT,
            qty=1,
            limit_price=4.0,
        )
        assert first.state.value != "REJECTED", \
            f"first exit must accept; got {first.state} err={first.error}"

        second = oms.submit(
            owner="model002",
            intent=OrderIntent.EXIT,
            trade_id="trade-X",
            osi_symbol="TSLA260513C00450000",
            side=OrderSide.SELL,
            order_type=OrderType.LMT,
            qty=1,
            limit_price=4.0,
        )
        assert second.state.value == "REJECTED", \
            "second concurrent EXIT for same trade_id must reject"
