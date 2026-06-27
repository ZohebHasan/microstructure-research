"""H4 from the 2026-05-13 audit: submit_exit must guard against
bid<=0 or ask<=0 on limit-style exits. Entry path already does this;
exit didn't.

A stale L1 + EOD-watchdog combo could post a LMT SELL @ $0 that IBKR
rejects (or worse, partially fills at $0.01). The caller is expected
to retry with execution_style='market' when quotes have failed.

Market-style exits bypass the guard intentionally — they don't use
bid/ask for pricing.

The bad-quote guard fires BEFORE the broker is contacted, so these
tests run offline without any broker.
"""
from __future__ import annotations

import time
from unittest.mock import patch


def _fresh_allocator():
    """Yields a fresh allocator pinned to a $5,000 pool/budget. Offline,
    `initialize` can't reach IBKR, so `_pool`/`_session_budget` are set
    directly."""
    from project003.allocator import coordinator as _coord
    from project003.allocator.coordinator import CapitalAllocator
    with patch("project003.positions.get_open_positions", return_value=[]):
        a = CapitalAllocator()
        a.initialize(paper_mode=True)
        a._pool = 5000.0
        a._session_budget = 5000.0
        a._last_ibkr_sync_epoch = time.time() + 10_000.0
        a.register_owner(
            "model002", want_pct=0.30, min_pct=0.0,
            expected_daily_entries=1,
        )
        _coord._allocator_instance = a
    return a


def _plant_claim(a, contracts=5, dollars=1200.0,
                 osi="TSLA260514C00450000"):
    from project003.allocator.types import ClaimRecord
    a._claims["model002"] = ClaimRecord(
        owner="model002", dollars=dollars, osi_symbol=osi,
        trade_id="h4_test", contracts=contracts,
        opened_at_epoch=time.time(),
    )


def test_submit_exit_refuses_zero_bid_limit():
    a = _fresh_allocator()
    _plant_claim(a)
    r = a.submit_exit(
        owner="model002", osi_symbol="TSLA260514C00450000",
        bid=0.0, ask=0.05, exit_reason="bad_quote_test",
        execution_style="limit",
    )
    assert not r.success
    assert "bad_quote_for_limit_exit" in (r.error or "")
    # Claim must still be there — refused exits don't release.
    assert "model002" in a._claims


def test_submit_exit_refuses_zero_ask_limit():
    a = _fresh_allocator()
    _plant_claim(a)
    r = a.submit_exit(
        owner="model002", osi_symbol="TSLA260514C00450000",
        bid=2.55, ask=0.0, exit_reason="bad_quote_test",
        execution_style="limit",
    )
    assert not r.success
    assert "bad_quote_for_limit_exit" in (r.error or "")


def test_submit_exit_normal_bid_ask_passes_guard():
    """Sanity: with valid quotes the bad-quote guard does not fire
    (regression guard against over-restrictive predicates). The exit
    may still be refused for other reasons offline — we only assert
    the bad-quote guard itself stays silent."""
    a = _fresh_allocator()
    _plant_claim(a)
    r = a.submit_exit(
        owner="model002", osi_symbol="TSLA260514C00450000",
        bid=2.55, ask=2.65, exit_reason="normal",
        execution_style="limit",
    )
    # The bad-quote guard must NOT trip on valid quotes.
    assert "bad_quote_for_limit_exit" not in (r.error or "")
