"""OMS event types + subscriber registry.

Other modules (accounting, positions registry, allocator claim sync)
subscribe to OMS events instead of being called directly by the
schedulers. This inverts the dependency: accounting reacts to what
actually happened (filled, cancelled, rejected) rather than being told
what to record.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from project003.oms.order import Order, OrderState

log = logging.getLogger("oms.events")


@dataclass(frozen=True)
class OrderEvent:
    """Base event. Carries the order at the moment of the event."""
    order: Order


@dataclass(frozen=True)
class OrderSubmittedEvent(OrderEvent):
    """Fired right after a broker submit returns successfully."""
    pass


@dataclass(frozen=True)
class OrderFilledEvent(OrderEvent):
    """Fired on every fill (partial or full)."""
    fill_qty:   int
    fill_price: float


@dataclass(frozen=True)
class OrderTerminalEvent(OrderEvent):
    """Fired when an order reaches a terminal state (FILLED, CANCELLED,
    REJECTED, TIMED_OUT). The single fan-out point for accounting and
    position-registry updates."""
    final_state: OrderState


# Subscribers are plain callables that accept any OrderEvent. They run
# synchronously on the emitting thread; keep them fast or hand off to a
# queue inside the subscriber.
Subscriber = Callable[[OrderEvent], None]


class EventBus:
    def __init__(self):
        self._subs: list[Subscriber] = []
        self._lock = threading.Lock()

    def subscribe(self, fn: Subscriber) -> None:
        with self._lock:
            if fn not in self._subs:
                self._subs.append(fn)

    def unsubscribe(self, fn: Subscriber) -> None:
        with self._lock:
            try:
                self._subs.remove(fn)
            except ValueError:
                pass

    def emit(self, event: OrderEvent) -> None:
        with self._lock:
            subs = list(self._subs)
        for fn in subs:
            try:
                fn(event)
            except Exception:
                log.exception("OMS subscriber raised on %s", type(event).__name__)
