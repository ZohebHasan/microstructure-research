"""Order data model + state machine.

The state machine is the contract every other module relies on. It is
deliberately strict: only valid transitions are allowed. Any attempt to
move backward (e.g. FILLED → WORKING) or skip stages (NEW → FILLED)
raises immediately, surfacing bugs at the call site instead of letting
inconsistent state propagate.
"""
from __future__ import annotations

import enum
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional


class OrderState(str, enum.Enum):
    NEW         = "NEW"          # created in OMS, not yet submitted to broker
    PENDING     = "PENDING"      # submitted to broker, awaiting ack
    WORKING     = "WORKING"      # broker acknowledged, order is live
    PARTIAL     = "PARTIAL"      # one or more fills, qty not yet exhausted
    FILLED      = "FILLED"       # terminal: all qty filled
    CANCELLING  = "CANCELLING"   # cancel request sent, awaiting confirmation
    CANCELLED   = "CANCELLED"    # terminal: broker confirmed cancellation
    REJECTED    = "REJECTED"     # terminal: broker (or pre-flight) rejected
    TIMED_OUT   = "TIMED_OUT"    # terminal: no ack within deadline


_TERMINAL_STATES = frozenset({
    OrderState.FILLED, OrderState.CANCELLED,
    OrderState.REJECTED, OrderState.TIMED_OUT,
})


# Valid forward transitions. Anything not listed is rejected.
_VALID_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.NEW:        frozenset({OrderState.PENDING, OrderState.REJECTED}),
    OrderState.PENDING:    frozenset({OrderState.WORKING, OrderState.REJECTED,
                                       OrderState.TIMED_OUT,
                                       # Fast-path: paper-mode fills arrive synchronously
                                       OrderState.PARTIAL, OrderState.FILLED}),
    OrderState.WORKING:    frozenset({OrderState.PARTIAL, OrderState.FILLED,
                                       OrderState.CANCELLING, OrderState.REJECTED}),
    OrderState.PARTIAL:    frozenset({OrderState.PARTIAL, OrderState.FILLED,
                                       OrderState.CANCELLING}),
    OrderState.CANCELLING: frozenset({OrderState.CANCELLED, OrderState.FILLED,
                                       # Race: filled before cancel confirmed
                                       OrderState.PARTIAL}),
    OrderState.FILLED:     frozenset(),       # terminal
    OrderState.CANCELLED:  frozenset(),       # terminal
    OrderState.REJECTED:   frozenset(),       # terminal
    OrderState.TIMED_OUT:  frozenset(),       # terminal
}


def is_terminal(state: OrderState) -> bool:
    return state in _TERMINAL_STATES


def can_transition(src: OrderState, dst: OrderState) -> bool:
    return dst in _VALID_TRANSITIONS.get(src, frozenset())


class OrderIntent(str, enum.Enum):
    ENTRY        = "entry"          # opening position
    EXIT         = "exit"           # closing position (cascade target, force-close, etc)
    PARTIAL_CUT  = "partial_cut"    # selling a fraction of position
    STOP         = "stop"           # broker-side STP order, GTC


class OrderSide(str, enum.Enum):
    BUY  = "BUY"
    SELL = "SELL"


class OrderType(str, enum.Enum):
    LMT = "LMT"
    STP = "STP"
    MKT = "MKT"


def _new_order_id() -> str:
    return "ord_" + uuid.uuid4().hex[:12]


@dataclass
class Order:
    """A single working/terminal order. Mutable — the OrderManager
    is the only writer; everyone else reads."""
    # Identity
    order_id:        str                              # internal UUID
    ibkr_order_id:   Optional[int]                    # broker side, nullable until acked
    owner:           str                              # "model001" / "model002" / "manual" / "broker_stop"
    intent:          OrderIntent
    trade_id:        str                              # parent business trade (links to model_trades)
    parent_order_id: Optional[str]                    # for replacements
    # Order details
    osi_symbol:      str
    side:            OrderSide
    order_type:      OrderType
    qty:             int
    limit_price:     Optional[float]
    stop_price:      Optional[float]
    # State
    state:           OrderState
    filled_qty:      int                              = 0
    avg_fill_price:  Optional[float]                  = None
    error:           Optional[str]                    = None
    # Lifecycle timestamps (epoch seconds)
    created_at:      float                            = field(default_factory=time.time)
    submitted_at:    Optional[float]                  = None
    acked_at:        Optional[float]                  = None
    first_fill_at:   Optional[float]                  = None
    terminal_at:     Optional[float]                  = None
    updated_at:      float                            = field(default_factory=time.time)

    @classmethod
    def new(
        cls, *, owner: str, intent: OrderIntent, trade_id: str,
        osi_symbol: str, side: OrderSide, order_type: OrderType,
        qty: int,
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        parent_order_id: Optional[str] = None,
    ) -> "Order":
        now = time.time()
        return cls(
            order_id=_new_order_id(),
            ibkr_order_id=None,
            owner=owner, intent=intent, trade_id=trade_id,
            parent_order_id=parent_order_id,
            osi_symbol=osi_symbol, side=side, order_type=order_type,
            qty=qty, limit_price=limit_price, stop_price=stop_price,
            state=OrderState.NEW,
            created_at=now, updated_at=now,
        )

    def is_active(self) -> bool:
        return not is_terminal(self.state)
