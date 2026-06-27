"""Pure capital-sizing math.

No state. No locks. Every function takes the relevant numbers in and
returns the answer. Splitting these out from the allocator coordinator
makes them trivially testable AND makes the coordinator readable.

The sizing pipeline for a single entry:

  1. `compute_target_dollars` — what the owner wants based on their
     want_pct and the session budget.
  2. `compute_approved_dollars` — capped at what's actually available
     to this owner (after subtracting other owners' claims).
  3. `contracts_from_dollars` — convert dollar budget into integer
     contracts at the current premium.
  4. `apply_contracts_floor` — if the policy demands "at least N
     contracts," enforce it (returns a `FloorOutcome`).
  5. Final `min` with contracts_cap.

The coordinator stitches these together. Each function returns clean
values OR a typed reason-for-refusal — never silently clamps.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class FloorOutcome:
    """Result of `apply_contracts_floor`. Exactly one of `contracts`
    or `refuse_reason` is meaningful."""
    contracts: int
    refuse_reason: Optional[str]  # None on success, error code on refusal


def compute_target_dollars(budget: float, want_pct: float) -> float:
    """How much the owner WANTS to deploy based on their want_pct."""
    return max(0.0, budget) * max(0.0, want_pct)


def compute_approved_dollars(target: float, available: float) -> float:
    """How much the owner actually GETS — capped by what's available
    after other owners' claims + reservations."""
    return min(max(0.0, target), max(0.0, available))


def contracts_from_dollars(dollars: float, premium_per_contract: float) -> int:
    """Integer contracts that fit in `dollars` at the given premium.
    Floor division — never rounds up."""
    if premium_per_contract <= 0:
        return 0
    return int(dollars // premium_per_contract)


def apply_contracts_floor(
    contracts: int,
    floor: int,
    *,
    premium_per_contract: float,
    available: float,
    live_settled: float,
) -> FloorOutcome:
    """If the policy demands `min_contracts_floor` and the want_pct math
    underflowed a single contract, force `floor` contracts — but only
    if both the owner's slice AND live settled cash can cover them.

    Returns a `FloorOutcome` with either the corrected contract count
    or a refusal reason. The caller is responsible for translating
    the reason into an `EntryResult(error=...)`.
    """
    if floor <= 0 or contracts >= floor:
        return FloorOutcome(contracts=contracts, refuse_reason=None)
    floor_cost = floor * premium_per_contract
    if floor_cost > available:
        return FloorOutcome(
            contracts=0, refuse_reason="cant_afford_floor_in_slice",
        )
    if floor_cost > live_settled:
        return FloorOutcome(
            contracts=0, refuse_reason="insufficient_settled_cash",
        )
    return FloorOutcome(contracts=floor, refuse_reason=None)


def apply_contracts_cap(contracts: int, cap: Optional[int]) -> int:
    """Clamp to `cap` if set. None / 0 means no cap."""
    if cap is None or cap <= 0:
        return contracts
    return min(contracts, cap)


def premium_per_contract(bid: float, ask: float) -> float:
    """Round-trip helper: mid × 100. Returns 0.0 if quotes are invalid
    so callers can refuse on `<= 0`."""
    if bid <= 0 or ask <= 0:
        return 0.0
    mid = (bid + ask) / 2.0
    return mid * 100.0
