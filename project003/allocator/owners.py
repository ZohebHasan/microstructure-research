"""Owner-profile registry helpers.

The coordinator owns the `_owners` dict; this module exposes the
helpers that operate on it. Splitting these out lets the coordinator
stay focused on the entry/exit orchestration while keeping the
owner-policy logic in its own file.

The "policy override" rules (caller-supplied want_pct/min_pct/cap
override the registered profile, but never above the ceiling) live
in `resolve_effective_policy()`.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from project003.allocator.types import OwnerProfile


@dataclass(frozen=True)
class EffectivePolicy:
    """Resolved per-call sizing parameters. `want_pct` is the lesser
    of the caller's request and the registered ceiling; `min_pct`
    and `contracts_cap` are caller overrides if provided, else the
    registered profile's value."""
    want_pct: float
    min_pct: float
    contracts_cap: int
    floor: int


def resolve_effective_policy(
    profile: Optional[OwnerProfile],
    *,
    want_pct: Optional[float],
    min_pct: Optional[float],
    contracts_cap: Optional[int],
) -> Optional[EffectivePolicy]:
    """Return the resolved policy for this call, or None if the
    owner isn't registered AND the caller didn't pass enough
    overrides (want_pct + min_pct both required to bypass registry).

    Rules:
      - want_pct: caller can lower (e.g. verification cap drops to 3%),
        never raise above the registered ceiling. None → use ceiling.
      - min_pct: caller override wins. None → profile's value.
      - contracts_cap: caller override wins. None → profile's value
        (defaulting to 2000 if no profile).
      - floor: always from profile; 0 if unregistered.
    """
    if profile is None:
        if want_pct is None or min_pct is None:
            return None
        return EffectivePolicy(
            want_pct=want_pct,
            min_pct=min_pct,
            contracts_cap=contracts_cap if contracts_cap is not None else 2000,
            floor=0,
        )
    ceiling = profile.want_pct
    effective_want = ceiling if want_pct is None else min(want_pct, ceiling)
    effective_min = profile.min_pct if min_pct is None else min_pct
    effective_cap = profile.contracts_cap if contracts_cap is None else contracts_cap
    return EffectivePolicy(
        want_pct=effective_want,
        min_pct=effective_min,
        contracts_cap=effective_cap,
        floor=profile.min_contracts_floor,
    )


def total_committed_pct(owners: dict[str, OwnerProfile]) -> float:
    """Sum of (want_pct × expected_daily_entries) across all owners.
    The boot-time integrity check uses this — if total exceeds 1.0,
    the configured policies can't all be honored simultaneously."""
    total = 0.0
    for profile in owners.values():
        total += profile.want_pct * max(1, profile.expected_daily_entries)
    return total
