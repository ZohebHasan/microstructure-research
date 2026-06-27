"""Order Management System — central order lifecycle authority.

Every order in the system (entry, exit, partial cut, broker stop) is
created, tracked, and terminalized here. The OMS owns:

  - The order state machine (NEW → WORKING → FILLED/CANCELLED/...)
  - Idempotency (no duplicate active order for same owner+intent+trade_id)
  - Race protection (one active exit per trade_id)
  - Persistence (every transition written to oms_<mode>.db)
  - Event emission (subscribers react on terminal states)

The allocator submits orders here; broker.services becomes a pure
execution layer that the OMS calls into.
"""
from __future__ import annotations

from project003.oms.order import (
    Order, OrderState, OrderIntent, OrderSide, OrderType,
    is_terminal, can_transition,
)
from project003.oms.events import (
    OrderEvent, OrderSubmittedEvent, OrderFilledEvent,
    OrderTerminalEvent,
)
from project003.oms.manager import OrderManager, get_oms

__all__ = [
    "Order", "OrderState", "OrderIntent", "OrderSide", "OrderType",
    "is_terminal", "can_transition",
    "OrderEvent", "OrderSubmittedEvent", "OrderFilledEvent",
    "OrderTerminalEvent",
    "OrderManager", "get_oms",
]
