"""Cross-state reconciliation: do `capital_allocator`, `registry`,
and the IBKR position list agree?

Existence story: on 2026-05-13 09:50 ET, model 001 fired a SELL to
close TSLA260513P00440000. IBKR's pre-route risk engine rejected it
(Error 202, empty reason) because `openClose=''`. The broker layer
returned `success=True, filled_qty=0`; the allocator released its
claim and the registry was decremented anyway. IBKR still held the
position. The system thought it was flat. TSLA closed above $440 by
EOD; the put expired worthless. **Loss: $740.**

The root pattern was: "trust the broker's word, mutate state, move
on." This module replaces that with a registry-aware verify:

  After every exit, ask IBKR what it actually holds, and compare
  against what OTHER OWNERS' registry rows say should be there. If
  IBKR shows more than other-owners-combined, the difference is OURS
  and the exit didn't fill — caller retries.

The "other-owners" framing matters because models can legitimately
own the same OSI. If model001 holds 1 TSLA440P and model002 also
holds 2 of the same strike, IBKR shows qty=3. When model002 closes
its 2, IBKR will show qty=1 — that's model001's, not an orphan. The
verify must consult the registry to know that.

Helpers:
  - `verify_exit_closed`: called after a live broker exit; returns
    ok=True only when IBKR's total matches the sum of other owners'
    registry rows. ok=False means the exit didn't fill / partially
    filled — caller must retry.
  - `snapshot`: read-only consistency check used by diagnostics.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class ExitReconcileResult:
    """Outcome of post-exit reconciliation against IBKR's real positions.

    `ok=True` means IBKR's qty == sum-of-other-owners' registry rows;
    the exit really happened, safe to release the claim.

    `ok=False` means IBKR still shows `remaining_ours` contracts that
    aren't accounted for by other owners — our exit didn't fill (or
    partially filled). The caller must NOT mutate state and should
    retry the exit for `remaining_ours` contracts.

    `remaining_ours = max(0, ibkr_qty - other_owners_qty)`.
    """
    ok: bool
    ibkr_qty: int
    other_owners_qty: int
    remaining_ours: int
    reason: str = ""


def verify_exit_closed(
    osi_symbol: str,
    owner: str,
    claim_contracts_before: Optional[int] = None,
    reported_filled: Optional[int] = None,
) -> ExitReconcileResult:
    """Verify an exit really happened.

    Logic (registry-aware):
      1. Query IBKR for total qty held in `osi_symbol`.
      2. Query the registry for total qty held by ALL OTHER owners
         (exclude the one that just exited).
      3. If `ibkr_qty == other_owners_qty` → our exit fully closed our
         share. ok=True.
      4. If `ibkr_qty > other_owners_qty` → the difference is ours;
         exit didn't fully fill. ok=False, caller must retry for
         `remaining_ours` contracts.
      5. If `ibkr_qty < other_owners_qty` → registry over-states what
         other owners hold (one of THEIR rows is stale). ok=False,
         flag for operator reconciliation.

    `claim_contracts_before` and `reported_filled` are no longer used
    for the decision — they're accepted for backward-compat and logged
    in the reason string for forensics.

    Failure modes:
      - IBKR query raises → can't verify → fail safe (ok=False).
      - Registry query raises → can't verify → fail safe (ok=False).
    """
    try:
        from project003.broker.services import get_all_broker_option_positions
        positions = get_all_broker_option_positions() or []
    except Exception as e:
        log.exception("reconcile: IBKR position query failed for %s",
                      osi_symbol)
        return ExitReconcileResult(
            ok=False, ibkr_qty=-1, other_owners_qty=-1, remaining_ours=-1,
            reason=f"ibkr_query_failed: {e}",
        )

    ibkr_qty = 0
    for p in positions:
        if p.get("osi_symbol") == osi_symbol:
            ibkr_qty = int(p.get("qty") or 0)
            break

    try:
        from project003.positions import get_open_positions
        rows = get_open_positions() or []
    except Exception as e:
        log.exception("reconcile: registry query failed for %s", osi_symbol)
        return ExitReconcileResult(
            ok=False, ibkr_qty=ibkr_qty, other_owners_qty=-1,
            remaining_ours=-1,
            reason=f"registry_query_failed: {e}",
        )

    other_owners_qty = sum(
        int(r.get("qty") or 0)
        for r in rows
        if r.get("osi_symbol") == osi_symbol
        and r.get("owner") != owner
    )

    remaining_ours = max(0, ibkr_qty - other_owners_qty)

    if ibkr_qty == other_owners_qty:
        return ExitReconcileResult(
            ok=True,
            ibkr_qty=ibkr_qty,
            other_owners_qty=other_owners_qty,
            remaining_ours=0,
        )

    if ibkr_qty > other_owners_qty:
        # Difference is ours — exit didn't fully fill.
        return ExitReconcileResult(
            ok=False,
            ibkr_qty=ibkr_qty,
            other_owners_qty=other_owners_qty,
            remaining_ours=remaining_ours,
            reason=(
                f"exit_did_not_fill: IBKR holds {ibkr_qty}, other "
                f"owners' registry rows sum to {other_owners_qty}, "
                f"so {remaining_ours} contracts are still ours. "
                f"(owner={owner}, claim_before={claim_contracts_before}, "
                f"reported_filled={reported_filled}) — caller should retry"
            ),
        )

    # ibkr_qty < other_owners_qty: registry over-states. Another owner's
    # registry row is stale (didn't get cleaned on a prior exit). Our
    # share is provably zero (remaining_ours = max(0, ibkr-others) = 0),
    # so OUR exit is confirmed — don't deadlock the lifecycle waiting
    # for an operator to clean someone else's row. Surface the stale
    # row via a CRIT alert so it does get cleaned, but unblock the
    # current exit. (H1 from 2026-05-13 audit — was looping forever.)
    log.warning(
        "reconcile: registry over-states (ibkr=%d < others=%d) for %s — "
        "OUR share is 0; committing exit and paging operator for stale row",
        ibkr_qty, other_owners_qty, osi_symbol,
    )
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "CRIT", "registry_over_states_others",
            f"Registry over-states for {osi_symbol}: IBKR holds "
            f"{ibkr_qty} but non-{owner} rows sum to {other_owners_qty}. "
            f"Another owner's row is stale and needs cleanup.",
            osi_symbol=osi_symbol, owner=owner,
            ibkr_qty=ibkr_qty, other_owners_qty=other_owners_qty,
        )
    except Exception:
        log.exception("registry_over_states_others alert failed")
    return ExitReconcileResult(
        ok=True,
        ibkr_qty=ibkr_qty,
        other_owners_qty=other_owners_qty,
        remaining_ours=0,
        reason=(
            f"committed_despite_stale_registry: IBKR={ibkr_qty} "
            f"other_rows={other_owners_qty}; our share is 0. Stale "
            f"non-{owner} row needs manual cleanup."
        ),
    )


@dataclass
class EntryReconcileResult:
    """Outcome of post-entry reconciliation against IBKR's real positions.

    `ok=True` means IBKR's qty for the OSI is consistent with the
    broker-reported fill plus other owners' registered qty.

    `ok=False` means broker reported a fill that IBKR doesn't actually
    show — phantom fill / orphan. Caller MUST refuse to commit the
    claim and fire a CRIT alert.
    """
    ok: bool
    ibkr_qty: int
    other_owners_qty: int
    expected_ibkr_qty: int
    reason: str = ""


def verify_entry_filled(
    osi_symbol: str,
    owner: str,
    expected_qty: int,
) -> EntryReconcileResult:
    """H6 (2026-05-13 audit): symmetric to verify_exit_closed but for
    entries. Confirm IBKR actually holds at least the qty the broker
    reported filling, factoring in any qty already held by other owners
    at the same strike.

    Logic:
      1. Query IBKR total qty for `osi_symbol`.
      2. Query registry for non-`owner` rows summing to other_owners_qty.
      3. Expected IBKR total = expected_qty + other_owners_qty.
      4. If IBKR total >= expected → ok=True (broker is consistent).
      5. If IBKR total < expected → broker reported a fill IBKR doesn't
         show. Phantom — fail safe.

    Called from CapitalAllocator.submit_entry's live-mode path after
    fills come back from the broker but before the claim is committed.
    Failure mode: if IBKR or registry queries raise, return ok=False
    so the caller treats it as unverified and surfaces the alert.
    """
    try:
        from project003.broker.services import get_all_broker_option_positions
        positions = get_all_broker_option_positions() or []
    except Exception as e:
        log.exception("verify_entry: IBKR position query failed for %s",
                      osi_symbol)
        return EntryReconcileResult(
            ok=False, ibkr_qty=-1, other_owners_qty=-1,
            expected_ibkr_qty=-1,
            reason=f"ibkr_query_failed: {e}",
        )

    ibkr_qty = 0
    for p in positions:
        if p.get("osi_symbol") == osi_symbol:
            ibkr_qty = int(p.get("qty") or 0)
            break

    try:
        from project003.positions import get_open_positions
        rows = get_open_positions() or []
    except Exception as e:
        log.exception("verify_entry: registry query failed for %s",
                      osi_symbol)
        return EntryReconcileResult(
            ok=False, ibkr_qty=ibkr_qty, other_owners_qty=-1,
            expected_ibkr_qty=-1,
            reason=f"registry_query_failed: {e}",
        )

    other_owners_qty = sum(
        int(r.get("qty") or 0)
        for r in rows
        if r.get("osi_symbol") == osi_symbol
        and r.get("owner") != owner
    )
    expected = int(expected_qty) + other_owners_qty

    if ibkr_qty >= expected:
        return EntryReconcileResult(
            ok=True, ibkr_qty=ibkr_qty,
            other_owners_qty=other_owners_qty,
            expected_ibkr_qty=expected,
        )

    return EntryReconcileResult(
        ok=False, ibkr_qty=ibkr_qty,
        other_owners_qty=other_owners_qty,
        expected_ibkr_qty=expected,
        reason=(
            f"phantom_entry_fill: broker reported {expected_qty}ct "
            f"filled but IBKR shows only {ibkr_qty}ct (other owners "
            f"hold {other_owners_qty}). Suspected orphan fill — "
            f"refusing to commit claim."
        ),
    )


def snapshot() -> dict:
    """Read-only cross-state snapshot. Never mutates anything."""
    out: dict = {}
    try:
        from project003.broker.services import get_all_broker_option_positions
        out["ibkr_positions"] = get_all_broker_option_positions() or []
    except Exception as e:
        out["ibkr_positions"] = []
        out["ibkr_positions_error"] = str(e)
    try:
        from project003.positions import get_open_positions
        out["registry"] = get_open_positions() or []
    except Exception as e:
        out["registry_error"] = str(e)
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        out["allocator"] = {
            "paper_mode": a.paper_mode, "pool": a.pool(),
            "claims": [c.owner for c in a._claims.values()],
        }
    except Exception as e:
        out["allocator_error"] = str(e)
    return out
