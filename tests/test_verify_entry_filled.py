"""H6 from the 2026-05-13 audit: symmetric entry-side verification.

The exit side already has `verify_exit_closed` (which caught the
2026-05-13 silent SELL bug). The entry side trusted the broker's
`success=True` blindly — if the broker reported a fill IBKR didn't
actually have, the allocator would still write a claim. This is a
phantom-fill / orphan-row scenario that would only surface later.

Fix: `verify_entry_filled` in services/reconcile.py runs the same
registry-aware comparison after entry. submit_entry (live-mode) calls
it after fills come back; on mismatch, the claim is released and a
CRIT alert fires.
"""
from __future__ import annotations

from unittest.mock import patch


def _mock_positions(ibkr_positions, registry_rows):
    return (
        patch("project003.broker.services.get_all_broker_option_positions",
              return_value=ibkr_positions),
        patch("project003.positions.get_open_positions",
              return_value=registry_rows),
    )


def test_verify_entry_filled_ok_when_ibkr_matches():
    """IBKR shows 5, other owners 0, we expected 5 → ok."""
    from project003.services.reconcile import verify_entry_filled
    ibkr = [{"osi_symbol": "TSLA260514C00450000", "qty": 5}]
    reg = []
    p1, p2 = _mock_positions(ibkr, reg)
    with p1, p2:
        ev = verify_entry_filled(
            osi_symbol="TSLA260514C00450000",
            owner="model002", expected_qty=5,
        )
    assert ev.ok is True
    assert ev.ibkr_qty == 5
    assert ev.other_owners_qty == 0
    assert ev.expected_ibkr_qty == 5


def test_verify_entry_filled_ok_when_other_owners_already_hold():
    """model001 already has 3, model002 just filled 2 → IBKR should
    show 5. With IBKR showing 5, ok."""
    from project003.services.reconcile import verify_entry_filled
    ibkr = [{"osi_symbol": "TSLA260514C00450000", "qty": 5}]
    reg = [
        {"owner": "model001", "osi_symbol": "TSLA260514C00450000", "qty": 3},
    ]
    p1, p2 = _mock_positions(ibkr, reg)
    with p1, p2:
        ev = verify_entry_filled(
            osi_symbol="TSLA260514C00450000",
            owner="model002", expected_qty=2,
        )
    assert ev.ok is True


def test_verify_entry_filled_fails_on_phantom_fill():
    """Broker said we filled 5, but IBKR shows 0 → phantom. Refuse."""
    from project003.services.reconcile import verify_entry_filled
    ibkr = []   # IBKR shows nothing
    reg = []
    p1, p2 = _mock_positions(ibkr, reg)
    with p1, p2:
        ev = verify_entry_filled(
            osi_symbol="TSLA260514C00450000",
            owner="model002", expected_qty=5,
        )
    assert ev.ok is False
    assert "phantom_entry_fill" in ev.reason
    assert ev.ibkr_qty == 0
    assert ev.expected_ibkr_qty == 5


def test_verify_entry_filled_fails_safe_on_ibkr_error():
    """If IBKR query raises, treat as unverified → ok=False."""
    from project003.services.reconcile import verify_entry_filled
    with patch("project003.broker.services.get_all_broker_option_positions",
               side_effect=RuntimeError("simulated IBKR timeout")):
        ev = verify_entry_filled(
            osi_symbol="X", owner="model002", expected_qty=3,
        )
    assert ev.ok is False
    assert "ibkr_query_failed" in ev.reason


def test_verify_entry_filled_fails_safe_on_registry_error():
    from project003.services.reconcile import verify_entry_filled
    ibkr = [{"osi_symbol": "X", "qty": 3}]
    with patch("project003.broker.services.get_all_broker_option_positions",
               return_value=ibkr), \
         patch("project003.positions.get_open_positions",
               side_effect=RuntimeError("simulated DB lock")):
        ev = verify_entry_filled(
            osi_symbol="X", owner="model002", expected_qty=3,
        )
    assert ev.ok is False
    assert "registry_query_failed" in ev.reason
