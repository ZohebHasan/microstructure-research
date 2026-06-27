"""C2 from the 2026-05-13 audit: a partial-cut request that rounds
to zero contracts must NOT be silently promoted to a full close.

  - `CapitalAllocator.submit_exit(exit_pct=70)` on a 1-ct claim must
    return `ExitResult(success=False, error="qty_rounds_to_zero: …")`.

The original bug: `int(1 * 70/100)==0` → fallback set qty=claim.contracts
(full close), so model001's 70/30 cascade silently sold the entire
position then continued operating on a non-existent runner.

The `qty_rounds_to_zero` refusal is a pure sizing-math guard — it
fires before the broker is contacted, so it runs offline.
"""
from __future__ import annotations

import time
from unittest.mock import patch


def _fresh_allocator(*, paper: bool = True, starting_pool: float = 3000.0):
    from project003.allocator import coordinator as _coord
    from project003.allocator.coordinator import CapitalAllocator
    with patch("project003.positions.get_open_positions", return_value=[]):
        a = CapitalAllocator()
        a.initialize(paper_mode=paper)
        a._pool = starting_pool
        a._session_budget = starting_pool
        a._last_ibkr_sync_epoch = time.time() + 10_000.0
        a.register_owner(
            "model001", want_pct=0.30, min_pct=0.05,
            expected_daily_entries=1, contracts_cap=2000,
        )
    _coord._allocator_instance = a
    return a


def test_allocator_refuses_partial_that_rounds_to_zero():
    """1-contract claim + exit_pct=70 must return qty_rounds_to_zero,
    NOT silently full-close. The refusal fires before any broker call."""
    from project003.allocator.types import ClaimRecord
    a = _fresh_allocator(paper=True)
    # Plant a 1-contract claim directly so we don't need a 1-ct entry path.
    a._claims["model001"] = ClaimRecord(
        owner="model001", dollars=240.0,
        osi_symbol="TSLA260514C00450000",
        trade_id="m001_c2",
        contracts=1, opened_at_epoch=time.time(),
    )
    r = a.submit_exit(
        owner="model001",
        osi_symbol="TSLA260514C00450000",
        bid=2.55, ask=2.65,
        exit_reason="protect_cut",
        exit_pct=70.0,
        entry_price=2.40,
    )
    assert not r.success
    assert "qty_rounds_to_zero" in (r.error or ""), (
        f"expected qty_rounds_to_zero error, got: {r.error}"
    )
    # Claim must still be intact — the 1ct is still ours.
    assert "model001" in a._claims
    assert a._claims["model001"].contracts == 1
