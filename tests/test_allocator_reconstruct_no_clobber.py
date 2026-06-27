"""H7 from the 2026-05-13 audit: `_reconstruct_claims_from_registry`
must not silently overwrite when the registry has multiple open rows
for the same owner.

Pre-fix: `_claims[owner] = ClaimRecord(...)` in a loop kept only the
last row. A stale partial-close row + a fresh entry row both for the
same owner would erase one claim from allocator's view; that owner
could be charged twice or refused entry.

Post-fix: detect duplicates BEFORE writing, log CRIT, refuse to
populate claims. Operator must reconcile the registry first.
"""
from __future__ import annotations

from unittest.mock import patch


def _build_allocator_with_registry(rows):
    from project003.allocator.coordinator import CapitalAllocator
    a = CapitalAllocator()
    a._paper_mode = True
    a._pool = 5000.0
    a._session_budget = 5000.0
    with patch("project003.positions.get_open_positions",
               return_value=rows):
        a._reconstruct_claims_from_registry()
    return a


def test_reconstruct_one_row_per_owner_is_fine():
    """Baseline: one open row per owner reconstructs cleanly."""
    rows = [
        {"owner": "model001", "osi_symbol": "TSLA260513C00450000",
         "qty": 5, "avg_price": 2.40, "trade_id": "m1"},
        {"owner": "model002", "osi_symbol": "TSLA260513C00440000",
         "qty": 3, "avg_price": 1.80, "trade_id": "m2"},
    ]
    a = _build_allocator_with_registry(rows)
    assert "model001" in a._claims
    assert "model002" in a._claims
    assert a._claims["model001"].contracts == 5
    assert a._claims["model002"].contracts == 3


def test_reconstruct_duplicate_owner_rows_refuses_to_clobber():
    """If model001 has two open rows in the registry, the reconstructor
    must NOT pick one — it must page and refuse to write any claim
    so the operator reconciles."""
    rows = [
        {"owner": "model001", "osi_symbol": "TSLA260513C00450000",
         "qty": 5, "avg_price": 2.40, "trade_id": "m1a"},
        {"owner": "model001", "osi_symbol": "TSLA260513C00460000",
         "qty": 3, "avg_price": 1.20, "trade_id": "m1b"},
    ]
    alerts: list = []

    def _capture(level, code, msg, **kw):
        alerts.append({"level": level, "code": code, **kw})

    from project003.allocator.coordinator import CapitalAllocator
    a = CapitalAllocator()
    a._paper_mode = True
    a._pool = 5000.0
    with patch("project003.positions.get_open_positions",
               return_value=rows), \
         patch("project003.reliability.alert", side_effect=_capture):
        a._reconstruct_claims_from_registry()
    # No claims written
    assert "model001" not in a._claims
    # CRIT alert fired
    assert alerts and alerts[0]["level"] == "CRIT"
    assert alerts[0]["code"] == "multi_open_registry_rows"


def test_reconstruct_skips_invalid_rows():
    """Rows with qty=0 or avg=0 are silently skipped (not duplicates)."""
    rows = [
        {"owner": "model001", "osi_symbol": "X", "qty": 0,
         "avg_price": 2.40, "trade_id": "skip1"},
        {"owner": "model001", "osi_symbol": "Y", "qty": 5,
         "avg_price": 0.0, "trade_id": "skip2"},
        {"owner": "model001", "osi_symbol": "Z", "qty": 5,
         "avg_price": 2.40, "trade_id": "valid"},
    ]
    a = _build_allocator_with_registry(rows)
    assert "model001" in a._claims
    assert a._claims["model001"].osi_symbol == "Z"
