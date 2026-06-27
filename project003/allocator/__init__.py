"""Central capital allocator package.

Single source of truth for capital distribution across all trading
models. Models call `submit_entry` / `submit_exit` on the singleton
returned by `get_capital_allocator()`; the allocator handles capital
accounting AND routes to the broker layer, keeping the two in sync.

Package layout:

  types.py          ClaimRecord, ReservationRecord, OwnerProfile,
                    EntryResult, ExitResult — dataclasses only
  owners.py         owner-profile registry helpers
  sizing.py         pure sizing math (want_pct → contracts, caps)
  pool.py           settled-cash + unsettled-cash bookkeeping
  executor.py       broker handoff (one path — mode only picks the
                    gateway + database, never the order logic)
  coordinator.py    `CapitalAllocator` class — orchestrates the above
                    and exposes the public API

This `__init__` re-exports the public API — import the allocator from
`project003.allocator` directly.
"""
from project003.allocator.types import (
    ClaimRecord,
    ReservationRecord,
    OwnerProfile,
    EntryResult,
    ExitResult,
)
from project003.allocator.coordinator import (
    CapitalAllocator,
    get_capital_allocator,
)

__all__ = [
    "ClaimRecord", "ReservationRecord", "OwnerProfile",
    "EntryResult", "ExitResult",
    "CapitalAllocator", "get_capital_allocator",
]
