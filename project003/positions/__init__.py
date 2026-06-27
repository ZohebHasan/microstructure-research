"""Position ownership registry.

Single source of truth for "who owns which broker position." Every BUY/SELL
that goes through `project003.broker.services` writes its fill to this
registry tagged with an owner ("manual" / "model001" / future model owners).

Reconcilers, exit engines, and orphan-discovery code consult the registry
instead of independently scanning IBKR — that prevents the manual side from
hijacking the algo's positions and vice versa.

Phase 1 (mechanical): the broker layer writes to the registry; callers pass
an `owner` argument. Phase 2 will migrate orphan-recovery / reconcilers to
read from it.
"""
from .owners import MANUAL, MODEL001, KNOWN_OWNERS, validate_owner
from .registry import (
    record_open,
    record_close,
    record_partial_close,
    get_owner_of,
    get_owned_osis,
    get_open_positions,
    get_unowned_broker_positions,
    init_db,
)

__all__ = [
    "MANUAL", "MODEL001", "KNOWN_OWNERS", "validate_owner",
    "record_open", "record_close", "record_partial_close",
    "get_owner_of", "get_owned_osis", "get_open_positions",
    "get_unowned_broker_positions",
    "init_db",
]
