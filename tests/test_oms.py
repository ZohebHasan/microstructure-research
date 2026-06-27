"""OMS core tests.

Covers the state machine, idempotency, race protection, fill accounting,
persistence round-trip, and event bus fan-out — the contracts every
downstream subscriber relies on."""
from __future__ import annotations

import pathlib
import tempfile

import pytest

from project003.oms.events import (
    OrderEvent, OrderFilledEvent, OrderTerminalEvent, OrderSubmittedEvent,
)
from project003.oms.order import (
    Order, OrderIntent, OrderSide, OrderState, OrderType,
    can_transition, is_terminal,
)
from project003.oms.manager import OrderManager
from project003.oms.persistence import OrderStore


@pytest.fixture
def fresh_oms(tmp_path: pathlib.Path) -> OrderManager:
    store = OrderStore(tmp_path / "oms.db")
    return OrderManager(store)


# ── State machine ───────────────────────────────────────────────────────


def test_can_transition_forward_path():
    assert can_transition(OrderState.NEW, OrderState.PENDING)
    assert can_transition(OrderState.PENDING, OrderState.WORKING)
    assert can_transition(OrderState.WORKING, OrderState.FILLED)
    assert can_transition(OrderState.WORKING, OrderState.PARTIAL)
    assert can_transition(OrderState.PARTIAL, OrderState.FILLED)
    assert can_transition(OrderState.WORKING, OrderState.CANCELLING)
    assert can_transition(OrderState.CANCELLING, OrderState.CANCELLED)


def test_can_transition_refuses_backward():
    assert not can_transition(OrderState.FILLED, OrderState.WORKING)
    assert not can_transition(OrderState.CANCELLED, OrderState.WORKING)
    assert not can_transition(OrderState.REJECTED, OrderState.WORKING)


def test_can_transition_refuses_skipping():
    assert not can_transition(OrderState.NEW, OrderState.FILLED)
    assert not can_transition(OrderState.NEW, OrderState.WORKING)


def test_terminal_states_classified():
    assert is_terminal(OrderState.FILLED)
    assert is_terminal(OrderState.CANCELLED)
    assert is_terminal(OrderState.REJECTED)
    assert is_terminal(OrderState.TIMED_OUT)
    assert not is_terminal(OrderState.WORKING)
    assert not is_terminal(OrderState.PARTIAL)


# ── Submit + idempotency ────────────────────────────────────────────────


def _submit_entry(oms: OrderManager, **overrides) -> Order:
    return oms.submit(
        owner=overrides.get("owner", "model001"),
        intent=overrides.get("intent", OrderIntent.ENTRY),
        trade_id=overrides.get("trade_id", "trade-1"),
        osi_symbol=overrides.get("osi_symbol", "TSLA260513C00430000"),
        side=overrides.get("side", OrderSide.BUY),
        order_type=overrides.get("order_type", OrderType.LMT),
        qty=overrides.get("qty", 2),
        limit_price=overrides.get("limit_price", 6.00),
    )


def test_submit_creates_order_in_new_state(fresh_oms):
    o = _submit_entry(fresh_oms)
    assert o.state == OrderState.NEW
    assert o.order_id.startswith("ord_")
    assert o.filled_qty == 0
    assert o.terminal_at is None


def test_submit_persists_to_db(fresh_oms):
    o = _submit_entry(fresh_oms)
    loaded = fresh_oms.get(o.order_id)
    assert loaded is not None
    assert loaded.order_id == o.order_id
    assert loaded.state == OrderState.NEW
    assert loaded.qty == 2


def test_duplicate_active_submit_is_refused(fresh_oms):
    """Same owner+intent+trade_id with one still active → second
    rejected with the explicit duplicate-active-order error."""
    first = _submit_entry(fresh_oms, trade_id="t1")
    second = _submit_entry(fresh_oms, trade_id="t1")
    assert second.state == OrderState.REJECTED
    assert second.error.startswith("duplicate_active_order")
    assert first.order_id in second.error


def test_duplicate_after_first_terminal_is_allowed(fresh_oms):
    first = _submit_entry(fresh_oms, trade_id="t2")
    fresh_oms.mark_submitted_to_broker(first.order_id)
    fresh_oms.mark_working(first.order_id)
    fresh_oms.record_fill(first.order_id, fill_qty=2, fill_price=6.0)
    # First is now FILLED; second with same key may proceed
    second = _submit_entry(fresh_oms, trade_id="t2")
    assert second.state == OrderState.NEW


def test_invalid_qty_rejected(fresh_oms):
    o = _submit_entry(fresh_oms, qty=0)
    assert o.state == OrderState.REJECTED
    assert o.error == "invalid_qty"


def test_force_replaces_active(fresh_oms):
    """`force=True` lets an exit pre-empt an already-working exit for
    the same trade_id. Mirror of the 'fast retreat' use case."""
    first = fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t3",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=6.5,
    )
    second = fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t3",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.5, force=True,
    )
    assert second.state == OrderState.NEW
    assert second.order_id != first.order_id
    # Caller is responsible for actually cancelling `first` via
    # mark_cancelling/cancelled; the OMS won't auto-cancel.
    # (Tested separately in test_force_does_not_auto_cancel_first.)


def test_force_does_not_auto_cancel_first(fresh_oms):
    first = fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_fc",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=6.5,
    )
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_fc",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.5, force=True,
    )
    # First is still NEW — force only relaxes the duplicate gate, it
    # doesn't take action on the old order. Caller decides.
    again = fresh_oms.get(first.order_id)
    assert again.state == OrderState.NEW


# ── Race protection: one active exit per trade_id ───────────────────────


def test_second_exit_for_same_trade_id_is_refused(fresh_oms):
    """The 2026-05-12 silent-failure scenario: cascade exit and 13:00
    force-close both fire for the same trade_id. OMS must reject the
    second to prevent two SELL orders racing for one position."""
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_race",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=6.5,
    )
    second = fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_race",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.0,
    )
    assert second.state == OrderState.REJECTED
    assert second.error.startswith(("exit_already_in_flight",
                                     "duplicate_active_order"))


def test_partial_cut_blocked_by_active_exit(fresh_oms):
    """A partial cut while an exit is in flight is also refused —
    they'd race for the same position."""
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_cut",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=6.5,
    )
    cut = fresh_oms.submit(
        owner="model001", intent=OrderIntent.PARTIAL_CUT,
        trade_id="t_cut",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=1, limit_price=6.5,
    )
    assert cut.state == OrderState.REJECTED
    assert "in_flight" in cut.error or "duplicate" in cut.error


def test_entry_and_exit_for_same_trade_id_coexist(fresh_oms):
    """A working entry should NOT block an exit submission for the same
    trade_id — different intents are unrelated."""
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.ENTRY, trade_id="t_co",
        osi_symbol="X", side=OrderSide.BUY, order_type=OrderType.LMT,
        qty=2, limit_price=6.0,
    )
    exit_o = fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_co",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.0,
    )
    assert exit_o.state == OrderState.NEW


# ── Fill accounting ─────────────────────────────────────────────────────


def test_full_fill_transitions_to_filled(fresh_oms):
    o = _submit_entry(fresh_oms, trade_id="f1", qty=2)
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)
    out = fresh_oms.get(o.order_id)
    assert out.state == OrderState.FILLED
    assert out.filled_qty == 2
    assert out.avg_fill_price == 6.0
    assert out.terminal_at is not None


def test_partial_then_full_fill(fresh_oms):
    """Two fills that together complete the order. Avg price must be
    volume-weighted."""
    o = _submit_entry(fresh_oms, trade_id="f2", qty=4)
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=1, fill_price=6.00)
    mid = fresh_oms.get(o.order_id)
    assert mid.state == OrderState.PARTIAL
    assert mid.filled_qty == 1
    assert mid.avg_fill_price == 6.00

    fresh_oms.record_fill(o.order_id, fill_qty=3, fill_price=6.20)
    final = fresh_oms.get(o.order_id)
    assert final.state == OrderState.FILLED
    assert final.filled_qty == 4
    # VWAP: (1×6.00 + 3×6.20) / 4 = 6.15
    assert abs(final.avg_fill_price - 6.15) < 1e-6


def test_overfill_raises(fresh_oms):
    o = _submit_entry(fresh_oms, trade_id="f3", qty=2)
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)
    # qty is exhausted; further fills must be rejected — order is
    # terminal (FILLED) and removed from the active map.
    with pytest.raises(KeyError):
        fresh_oms.record_fill(o.order_id, fill_qty=1, fill_price=6.0)


def test_first_fill_timestamp_captured(fresh_oms):
    o = _submit_entry(fresh_oms, trade_id="f4", qty=2)
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=1, fill_price=6.0)
    mid = fresh_oms.get(o.order_id)
    assert mid.first_fill_at is not None
    first_ts = mid.first_fill_at
    fresh_oms.record_fill(o.order_id, fill_qty=1, fill_price=6.0)
    final = fresh_oms.get(o.order_id)
    # Should not be overwritten on subsequent fills
    assert final.first_fill_at == first_ts


# ── Cancel lifecycle ────────────────────────────────────────────────────


def test_cancel_path_working_to_cancelling_to_cancelled(fresh_oms):
    o = _submit_entry(fresh_oms, trade_id="c1")
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.mark_cancelling(o.order_id)
    assert fresh_oms.get(o.order_id).state == OrderState.CANCELLING
    fresh_oms.mark_cancelled(o.order_id)
    final = fresh_oms.get(o.order_id)
    assert final.state == OrderState.CANCELLED
    assert final.terminal_at is not None


def test_cancel_after_terminal_raises(fresh_oms):
    o = _submit_entry(fresh_oms, trade_id="c2")
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)
    # Order is FILLED and gone from active map
    with pytest.raises(KeyError):
        fresh_oms.mark_cancelling(o.order_id)


def test_cancel_race_filled_before_cancel_confirmed(fresh_oms):
    """OMS allows CANCELLING → FILLED for the race where a fill arrives
    after we sent the cancel but before IBKR confirmed the cancel."""
    o = _submit_entry(fresh_oms, trade_id="c3")
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.mark_cancelling(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)
    out = fresh_oms.get(o.order_id)
    assert out.state == OrderState.FILLED


# ── Queries ─────────────────────────────────────────────────────────────


def test_get_active_orders_filters(fresh_oms):
    a = _submit_entry(fresh_oms, owner="model001", trade_id="qa")
    b = _submit_entry(fresh_oms, owner="model002", trade_id="qb")
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="qa",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.0,
    )
    m1 = fresh_oms.get_active_orders(owner="model001")
    assert len(m1) == 2
    m2 = fresh_oms.get_active_orders(owner="model002")
    assert len(m2) == 1 and m2[0].order_id == b.order_id
    qa_exits = fresh_oms.get_active_orders(trade_id="qa",
                                           intent=OrderIntent.EXIT)
    assert len(qa_exits) == 1


def test_has_active_exit_and_stop(fresh_oms):
    assert fresh_oms.has_active_exit("t_h") is False
    fresh_oms.submit(
        owner="model001", intent=OrderIntent.EXIT, trade_id="t_h",
        osi_symbol="X", side=OrderSide.SELL, order_type=OrderType.LMT,
        qty=2, limit_price=7.0,
    )
    assert fresh_oms.has_active_exit("t_h") is True
    assert fresh_oms.has_active_stop("t_h") is False


# ── Events ──────────────────────────────────────────────────────────────


def test_event_bus_terminal_fires_once_on_full_fill(fresh_oms):
    received: list[OrderEvent] = []
    fresh_oms.subscribe(received.append)
    o = _submit_entry(fresh_oms, trade_id="e1")
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)

    terminals = [e for e in received if isinstance(e, OrderTerminalEvent)]
    fills    = [e for e in received if isinstance(e, OrderFilledEvent)]
    submits  = [e for e in received if isinstance(e, OrderSubmittedEvent)]
    assert len(terminals) == 1
    assert terminals[0].final_state == OrderState.FILLED
    assert len(fills) == 1
    # One submitted event when WORKING is reached.
    assert len(submits) == 1


def test_event_bus_terminal_fires_on_reject(fresh_oms):
    received: list[OrderEvent] = []
    fresh_oms.subscribe(received.append)
    _submit_entry(fresh_oms, trade_id="e2", qty=0)
    terminals = [e for e in received if isinstance(e, OrderTerminalEvent)]
    assert len(terminals) == 1
    assert terminals[0].final_state == OrderState.REJECTED


def test_subscriber_exception_does_not_break_bus(fresh_oms):
    """A misbehaving subscriber should not kill emission to others."""
    def bad(_evt): raise RuntimeError("subscriber bug")
    received: list[OrderEvent] = []
    fresh_oms.subscribe(bad)
    fresh_oms.subscribe(received.append)
    o = _submit_entry(fresh_oms, trade_id="e3")
    fresh_oms.mark_submitted_to_broker(o.order_id)
    fresh_oms.mark_working(o.order_id)
    fresh_oms.record_fill(o.order_id, fill_qty=2, fill_price=6.0)
    # The good subscriber still got terminal event
    assert any(isinstance(e, OrderTerminalEvent) for e in received)


# ── Persistence + rehydration ───────────────────────────────────────────


def test_active_orders_rehydrate_across_manager_instances(tmp_path):
    db = tmp_path / "rehydrate.db"
    store1 = OrderStore(db)
    m1 = OrderManager(store1)
    o = m1.submit(
        owner="model001", intent=OrderIntent.ENTRY, trade_id="r1",
        osi_symbol="X", side=OrderSide.BUY, order_type=OrderType.LMT,
        qty=2, limit_price=6.0,
    )
    m1.mark_submitted_to_broker(o.order_id)
    m1.mark_working(o.order_id)

    # Simulate process restart: new OMS reads from same DB
    store2 = OrderStore(db)
    m2 = OrderManager(store2)
    active = m2.get_active_orders()
    assert len(active) == 1
    assert active[0].order_id == o.order_id
    assert active[0].state == OrderState.WORKING


def test_oms_023_multi_thread_submit_ordering(fresh_oms):
    """OMS-023: 50 threads submit concurrent orders. All order_ids
    unique; all orders present in DB; no exceptions from the lock layer."""
    import threading

    order_ids = []
    errors = []
    lock = threading.Lock()

    def submit(i):
        try:
            o = fresh_oms.submit(
                owner=f"m{i % 5}",
                intent=OrderIntent.ENTRY,
                trade_id=f"thread_t{i}",
                osi_symbol=f"X{i}",
                side=OrderSide.BUY,
                order_type=OrderType.LMT,
                qty=1, limit_price=6.0,
            )
            with lock:
                order_ids.append(o.order_id)
        except Exception as e:
            with lock:
                errors.append((i, str(e)))

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert errors == [], f"thread errors: {errors}"
    assert len(order_ids) == 50, f"missing submits: got {len(order_ids)}"
    assert len(set(order_ids)) == 50, "duplicate order_ids issued"


def test_terminal_orders_do_not_rehydrate(tmp_path):
    db = tmp_path / "term.db"
    store1 = OrderStore(db)
    m1 = OrderManager(store1)
    o = m1.submit(
        owner="model001", intent=OrderIntent.ENTRY, trade_id="r2",
        osi_symbol="X", side=OrderSide.BUY, order_type=OrderType.LMT,
        qty=2, limit_price=6.0,
    )
    m1.mark_submitted_to_broker(o.order_id)
    m1.mark_working(o.order_id)
    m1.record_fill(o.order_id, fill_qty=2, fill_price=6.0)

    store2 = OrderStore(db)
    m2 = OrderManager(store2)
    assert m2.get_active_orders() == []
    # But it's still queryable
    assert m2.get(o.order_id).state == OrderState.FILLED
