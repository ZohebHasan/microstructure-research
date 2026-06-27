"""OrderManager — the central authority for every order in the system.

Responsibilities:
  - Create orders, validate them, route to the broker, track lifecycle
  - Enforce idempotency: no two active orders for same owner+intent+trade_id
  - Enforce race protection: one active exit per trade_id
  - Persist every state transition to the orders table
  - Emit events on submit, fill, and terminal so subscribers (accounting,
    positions registry, allocator claim sync) can react

Threading model:
  - One RLock guards in-memory state. Held during state transitions
    only. Released before broker calls and before event emission so
    subscribers can re-enter the OMS safely.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from project003.oms.events import (
    EventBus, OrderEvent, OrderFilledEvent, OrderSubmittedEvent,
    OrderTerminalEvent, Subscriber,
)
from project003.oms.order import (
    Order, OrderIntent, OrderSide, OrderState, OrderType,
    can_transition, is_terminal,
)
from project003.oms.persistence import OrderStore

log = logging.getLogger("oms.manager")


class OrderManager:
    """One instance per process. Use `get_oms()` to access the singleton."""

    def __init__(self, store: OrderStore):
        self._lock = threading.RLock()
        self._store = store
        self._active: dict[str, Order] = {}        # order_id → Order
        self._events = EventBus()
        # Reconstitute any active orders from prior process incarnation
        for o in store.load_active():
            self._active[o.order_id] = o
        if self._active:
            print(f"[OMS] Rehydrated {len(self._active)} active orders from DB")
            # F26 fix (2026-05-14 audit): reconcile rehydrated orders
            # against the broker. Orders that filled/cancelled while
            # the process was down should be marked terminal here, NOT
            # treated as still-working. Best-effort: if the broker
            # query fails (no IBKR yet), leave them in their loaded
            # state and let the watchdog (verifier) catch them via
            # STUCK_TIMEOUT_S.
            try:
                self._reconcile_rehydrated_against_broker()
            except Exception:
                import traceback
                traceback.print_exc()

    def _reconcile_rehydrated_against_broker(self) -> None:
        """F26: query IBKR open orders + positions; mark active OMS
        orders that aren't found at the broker as TIMED_OUT_AT_BOOT.
        This prevents the post-crash state where a fill we missed is
        treated as a stuck working order forever."""
        try:
            from project003.broker.services import _get_ib_client, _ib_call
        except Exception:
            return

        def _query_broker():
            ib = _get_ib_client()
            if ib is None:
                return None, None
            open_orders = list(ib.openTrades() or [])
            open_order_ids = set()
            open_perm_ids = set()
            for t in open_orders:
                try:
                    oid = int(getattr(t.order, "orderId", 0) or 0)
                    pid = int(getattr(t.order, "permId", 0) or 0)
                except Exception:
                    continue
                if oid:
                    open_order_ids.add(oid)
                if pid:
                    open_perm_ids.add(pid)
            return open_order_ids, open_perm_ids

        try:
            ids, perm_ids = _ib_call(_query_broker, _timeout=5.0)
        except Exception:
            return
        if ids is None and perm_ids is None:
            return
        ids = ids or set()
        perm_ids = perm_ids or set()

        to_mark_terminal: list = []
        with self._lock:
            for oid_key, order in list(self._active.items()):
                broker_oid = getattr(order, "broker_order_id", None)
                broker_pid = getattr(order, "perm_id", None)
                try:
                    broker_oid = int(broker_oid) if broker_oid else 0
                except Exception:
                    broker_oid = 0
                try:
                    broker_pid = int(broker_pid) if broker_pid else 0
                except Exception:
                    broker_pid = 0
                # If we have NO broker id, we never made it to IBKR;
                # leave for the watchdog to clean.
                if broker_oid == 0 and broker_pid == 0:
                    continue
                # If broker doesn't show this order open anymore, it
                # either filled or was cancelled. Mark it terminal so
                # the OMS state reflects reality.
                if (broker_oid and broker_oid not in ids) and \
                   (broker_pid and broker_pid not in perm_ids):
                    to_mark_terminal.append(oid_key)
        for oid_key in to_mark_terminal:
            try:
                # Use mark_rejected for now — the actual outcome would
                # need a fill-history query to distinguish. Operator
                # reconciles via the audit trail.
                self.mark_rejected(oid_key,
                                   error="reconcile_at_boot:not_open_at_broker")
                print(f"[OMS] reconcile-at-boot marked {oid_key} terminal "
                      f"(not open at broker)")
            except Exception:
                pass

    # ── Subscriber registration ──────────────────────────────────────

    def subscribe(self, fn: Subscriber) -> None:
        self._events.subscribe(fn)

    def unsubscribe(self, fn: Subscriber) -> None:
        self._events.unsubscribe(fn)

    # ── Queries (lock-free reads from in-memory; consistent at the
    #   instant called, may go stale immediately after) ─────────────

    def get(self, order_id: str) -> Optional[Order]:
        with self._lock:
            o = self._active.get(order_id)
            if o is not None:
                return o
        # Fall through to disk for terminal orders
        return self._store.load(order_id)

    def reset_state(self) -> None:
        """Truncate the store + clear in-memory active orders.
        Paper-mode daily-reset only. Callers verify a flat system
        (no active orders) before calling; the underlying
        `OrderStore.reset_state` also enforces the paper-mode guard.
        Used by `services/paper_daily_reset.py`.
        """
        with self._lock:
            self._store.reset_state()
            self._active.clear()

    def get_active_orders(self, *, owner: Optional[str] = None,
                          trade_id: Optional[str] = None,
                          intent: Optional[OrderIntent] = None) -> list[Order]:
        with self._lock:
            out: list[Order] = []
            for o in self._active.values():
                if owner and o.owner != owner:
                    continue
                if trade_id and o.trade_id != trade_id:
                    continue
                if intent and o.intent != intent:
                    continue
                out.append(o)
        return out

    def has_active_exit(self, trade_id: str) -> bool:
        with self._lock:
            return any(
                o.intent in (OrderIntent.EXIT, OrderIntent.PARTIAL_CUT)
                for o in self._active.values()
                if o.trade_id == trade_id
            )

    def has_active_stop(self, trade_id: str) -> bool:
        with self._lock:
            return any(
                o.intent == OrderIntent.STOP
                for o in self._active.values()
                if o.trade_id == trade_id
            )

    # ── Submit ────────────────────────────────────────────────────────

    def submit(
        self, *, owner: str, intent: OrderIntent, trade_id: str,
        osi_symbol: str, side: OrderSide, order_type: OrderType,
        qty: int,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        force: bool = False,
    ) -> Order:
        """Create an order, validate it, persist it, return the Order
        record in its current state.

        Idempotency: refuses a second active order for the same
        (owner, intent, trade_id) unless `force=True`. With `force`, an
        existing active order with the same key is cancelled first
        before this one is created (replace semantics).

        Race protection: refuses a second EXIT/PARTIAL_CUT for the same
        trade_id while one is in flight (unless force=True).

        This call only creates the OMS-side record. The caller is
        responsible for invoking the broker submission afterwards via
        `mark_submitted_to_broker(...)` and reporting fills back.
        Allocator owns that sequencing; see allocator.submit_entry.
        """
        if qty <= 0:
            return self._fail_pre_flight(
                owner, intent, trade_id, osi_symbol, side, order_type, qty,
                limit_price, stop_price, error="invalid_qty",
            )

        with self._lock:
            # Idempotency: any active order with the same key?
            dup = self._find_active_for_key(owner, intent, trade_id)
            if dup is not None and not force:
                return self._fail_pre_flight(
                    owner, intent, trade_id, osi_symbol, side, order_type, qty,
                    limit_price, stop_price,
                    error=f"duplicate_active_order:{dup.order_id}",
                )

            # Race: one active exit (or cut) per trade_id at a time
            if intent in (OrderIntent.EXIT, OrderIntent.PARTIAL_CUT):
                ex = next((
                    o for o in self._active.values()
                    if o.trade_id == trade_id
                    and o.intent in (OrderIntent.EXIT, OrderIntent.PARTIAL_CUT)
                ), None)
                if ex is not None and not force:
                    return self._fail_pre_flight(
                        owner, intent, trade_id, osi_symbol, side, order_type, qty,
                        limit_price, stop_price,
                        error=f"exit_already_in_flight:{ex.order_id}",
                    )

            o = Order.new(
                owner=owner, intent=intent, trade_id=trade_id,
                osi_symbol=osi_symbol, side=side, order_type=order_type,
                qty=qty, limit_price=limit_price, stop_price=stop_price,
            )
            self._active[o.order_id] = o

        # Persist outside the lock (SQLite has its own lock)
        self._store.insert(o)
        return o

    def _find_active_for_key(self, owner: str, intent: OrderIntent,
                              trade_id: str) -> Optional[Order]:
        for o in self._active.values():
            if (o.owner == owner and o.intent == intent
                    and o.trade_id == trade_id):
                return o
        return None

    def _fail_pre_flight(self, owner, intent, trade_id, osi_symbol,
                          side, order_type, qty, limit_price, stop_price,
                          *, error: str) -> Order:
        """Build an Order in REJECTED state without entering active map.
        Persist for audit; emit terminal event for visibility."""
        o = Order.new(
            owner=owner, intent=intent, trade_id=trade_id,
            osi_symbol=osi_symbol, side=side, order_type=order_type,
            qty=qty, limit_price=limit_price, stop_price=stop_price,
        )
        o.state = OrderState.REJECTED
        o.error = error
        o.terminal_at = time.time()
        o.updated_at = o.terminal_at
        self._store.insert(o)
        self._events.emit(OrderTerminalEvent(order=o, final_state=o.state))
        return o

    # ── State transitions ────────────────────────────────────────────

    def mark_submitted_to_broker(self, order_id: str, *,
                                  ibkr_order_id: Optional[int] = None) -> Order:
        """Caller informs OMS: broker call returned (or is about to);
        order is now PENDING."""
        return self._transition(
            order_id, OrderState.PENDING,
            ibkr_order_id=ibkr_order_id,
            submitted_at_now=True,
        )

    def mark_working(self, order_id: str, *,
                     ibkr_order_id: Optional[int] = None) -> Order:
        """Broker acknowledged; order is live at IBKR."""
        return self._transition(
            order_id, OrderState.WORKING,
            ibkr_order_id=ibkr_order_id,
            acked_at_now=True,
        )

    def record_fill(self, order_id: str, *, fill_qty: int,
                    fill_price: float) -> Order:
        """Apply a (partial) fill. Auto-transitions PARTIAL/FILLED."""
        if fill_qty <= 0 or fill_price <= 0:
            raise ValueError(f"invalid fill: qty={fill_qty} price={fill_price}")

        with self._lock:
            o = self._active.get(order_id)
            if o is None:
                raise KeyError(f"unknown active order: {order_id}")

            prior_qty = o.filled_qty
            new_qty   = prior_qty + fill_qty
            if new_qty > o.qty:
                raise ValueError(
                    f"overfill: order {order_id} qty={o.qty} "
                    f"prior_filled={prior_qty} +fill={fill_qty}"
                )

            # F-SM-011: pre-compute everything in locals; validate the
            # transition BEFORE mutating `o`. The prior code wrote
            # `o.avg_fill_price` and `o.filled_qty` first and only
            # validated state afterward — so an invalid transition left
            # the order with corrupted fill data even though the state
            # didn't advance.
            prior_value = (o.avg_fill_price or 0.0) * prior_qty
            new_value   = prior_value + fill_price * fill_qty
            new_avg     = new_value / new_qty

            now = time.time()

            if new_qty == o.qty:
                next_state = OrderState.FILLED
                terminal_at_value = now
            else:
                next_state = OrderState.PARTIAL
                terminal_at_value = o.terminal_at  # leave unchanged

            if not can_transition(o.state, next_state):
                raise RuntimeError(
                    f"invalid fill-transition {o.state} → {next_state} "
                    f"for order {order_id}"
                )

            # Transition is valid — apply the mutation in one atomic block.
            o.avg_fill_price = new_avg
            o.filled_qty     = new_qty
            o.terminal_at    = terminal_at_value
            if o.first_fill_at is None:
                o.first_fill_at = now
            o.state = next_state
            o.updated_at = now

            if is_terminal(o.state):
                self._active.pop(order_id, None)

        self._store.update(o)
        self._events.emit(OrderFilledEvent(
            order=o, fill_qty=fill_qty, fill_price=fill_price,
        ))
        if is_terminal(o.state):
            self._events.emit(OrderTerminalEvent(order=o, final_state=o.state))
        return o

    def mark_cancelling(self, order_id: str) -> Order:
        """Cancel request sent; awaiting confirmation."""
        return self._transition(order_id, OrderState.CANCELLING)

    def mark_cancelled(self, order_id: str) -> Order:
        return self._transition(order_id, OrderState.CANCELLED,
                                 terminal=True)

    def mark_rejected(self, order_id: str, *, error: str) -> Order:
        return self._transition(order_id, OrderState.REJECTED,
                                 terminal=True, error=error)

    def mark_timed_out(self, order_id: str) -> Order:
        return self._transition(order_id, OrderState.TIMED_OUT,
                                 terminal=True, error="no_broker_ack")

    def _transition(self, order_id: str, dst: OrderState, *,
                    ibkr_order_id: Optional[int] = None,
                    submitted_at_now: bool = False,
                    acked_at_now: bool = False,
                    terminal: bool = False,
                    error: Optional[str] = None) -> Order:
        with self._lock:
            o = self._active.get(order_id)
            if o is None:
                raise KeyError(f"unknown active order: {order_id}")
            if not can_transition(o.state, dst):
                raise RuntimeError(
                    f"invalid transition {o.state} → {dst} for order {order_id}"
                )
            now = time.time()
            o.state = dst
            o.updated_at = now
            if ibkr_order_id is not None:
                o.ibkr_order_id = ibkr_order_id
            if submitted_at_now and o.submitted_at is None:
                o.submitted_at = now
            if acked_at_now and o.acked_at is None:
                o.acked_at = now
            if error:
                o.error = error
            if terminal:
                o.terminal_at = now
                self._active.pop(order_id, None)

        self._store.update(o)
        if terminal:
            self._events.emit(OrderTerminalEvent(order=o, final_state=o.state))
        elif dst == OrderState.WORKING:
            self._events.emit(OrderSubmittedEvent(order=o))
        return o


# ── Singleton accessor ──────────────────────────────────────────────────

_oms: Optional[OrderManager] = None
_oms_lock = threading.Lock()


def get_oms() -> OrderManager:
    global _oms
    if _oms is None:
        with _oms_lock:
            if _oms is None:
                from project003 import state_paths
                _oms = OrderManager(OrderStore(state_paths.oms_db()))
    return _oms


def _reset_for_tests() -> None:
    """Reset the singleton — test-only."""
    global _oms
    with _oms_lock:
        _oms = None
