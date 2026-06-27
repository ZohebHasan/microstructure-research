"""Allocator dataclasses — value objects shared across the package.

No logic here. Putting these in their own file lets every other
allocator module import them without dragging in the coordinator.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ClaimRecord:
    """An active capital claim against a single open position.

    `dollars` is what's currently deployed (cost basis × contracts ×
    100). Released back to the pool / routed to unsettled at exit.
    """
    owner: str
    dollars: float
    osi_symbol: str
    trade_id: str
    contracts: int
    opened_at_epoch: float


@dataclass
class ReservationRecord:
    """Pre-claimed capital for a future trade. Auto-expires.

    Used by model001 to hold 30% of the pool during its entry window
    (9:30–10:04 ET). If the model doesn't fire, the reservation
    expires and capital is freed back to other owners.
    """
    owner: str
    dollars: float
    expires_at_epoch: float


@dataclass(frozen=True)
class OwnerProfile:
    """Per-owner capital policy, registered once at startup.

    `want_pct` is the default sizing target (e.g. 0.30 = 30% of the
    morning session_budget) AND the hard ceiling — a caller cannot
    pass a higher override to submit_entry; lower is allowed.

    `min_contracts_floor` overrides the want_pct math from BELOW: when
    `want_pct × budget` can't even buy one option but the model still
    wants to participate, set this to N to force "at least N contracts
    if cash and the available slice both fit." Refused otherwise.
    Use 0 to disable.

    `expected_daily_entries` is informational + a boot-time sum-check:
    the allocator logs CRIT if `sum(want_pct × entries/day) > 100%`.
    """
    owner: str
    want_pct: float
    min_pct: float
    contracts_cap: int = 2000
    expected_daily_entries: int = 1
    min_contracts_floor: int = 0


@dataclass
class EntryResult:
    """What submit_entry returns to the caller."""
    success: bool
    fills: list = field(default_factory=list)
    contracts_filled: int = 0
    avg_fill_price: float = 0.0
    claimed_dollars: float = 0.0
    approved_pct: float = 0.0
    osi_symbol: Optional[str] = None
    error: Optional[str] = None
    pool_at_request: float = 0.0
    available_at_request: float = 0.0


@dataclass
class ExitResult:
    """What submit_exit returns to the caller."""
    success: bool
    fills: list = field(default_factory=list)
    contracts_filled: int = 0
    avg_fill_price: float = 0.0
    realized_pnl_dollars: float = 0.0
    error: Optional[str] = None
