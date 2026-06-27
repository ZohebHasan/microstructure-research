"""Tests for project003/services/paper_daily_reset.py.

Covers the gating logic — what makes the reset run vs. skip vs. defer.
The actual DB wipe (truncate calls on each subsystem's reset_state) is
exercised end-to-end by the integration suite.
"""
from __future__ import annotations

import datetime as _dt
import json
from unittest.mock import patch

import pytest


@pytest.fixture
def pdr(monkeypatch, tmp_path):
    """Fresh paper_daily_reset module with runtime dir redirected to
    tmp_path so the last-reset file doesn't leak across tests."""
    from project003.services import paper_daily_reset as _pdr
    monkeypatch.setattr(_pdr, "_runtime_dir", lambda: tmp_path)
    _pdr._last_reset_cached = None
    return _pdr


def test_live_mode_is_a_noop(pdr):
    """Live mode → skipped without touching anything."""
    with patch("project003.config.IBKR_LIVE", True):
        r = pdr.maybe_reset(_dt.date(2026, 5, 15))
    assert r["status"] == "skipped"
    assert r["reason"] == "live_mode"


def test_already_reset_today_skips(pdr, tmp_path):
    """If the on-disk last-reset date matches today, skip."""
    (tmp_path / "paper_last_reset.json").write_text(
        json.dumps({"date": "2026-05-15"}), encoding="utf-8",
    )
    with patch("project003.config.IBKR_LIVE", False):
        r = pdr.maybe_reset(_dt.date(2026, 5, 15))
    assert r["status"] == "skipped"
    assert r["reason"] == "already_reset_today"


def test_deferred_when_open_position(pdr):
    """A non-flat system → deferred + WARN, no wipe."""
    with patch("project003.config.IBKR_LIVE", False), \
         patch(
             "project003.positions.get_open_positions",
             return_value=[{"owner": "m1", "osi_symbol": "X",
                            "qty": 1, "avg_price": 1.0}],
         ), \
         patch(
             "project003.services.paper_daily_reset._wipe_paper_state"
         ) as wipe:
        r = pdr.maybe_reset(_dt.date(2026, 5, 15))
    assert r["status"] == "deferred"
    assert r["reason"] == "not_flat"
    assert "open position" in r["detail"]
    assert not wipe.called


def _force_flat():
    """Patches that make `_system_is_flat()` return True regardless of
    leaked singleton state from other tests in the same suite."""
    return [
        patch(
            "project003.positions.get_open_positions",
            return_value=[],
        ),
        patch(
            "project003.services.paper_daily_reset._system_is_flat",
            return_value=(True, ""),
        ),
    ]


def test_happy_path_wipes_and_stamps_date(pdr, tmp_path):
    """Paper + flat + new date → wipe runs, stamp file written."""
    patches = _force_flat() + [
        patch("project003.config.IBKR_LIVE", False),
        patch(
            "project003.services.paper_daily_reset._wipe_paper_state"
        ),
    ]
    for p in patches:
        p.start()
    try:
        r = pdr.maybe_reset(_dt.date(2026, 5, 15))
    finally:
        for p in patches:
            p.stop()
    assert r["status"] == "completed"
    assert r["date"] == "2026-05-15"
    stamped = json.loads(
        (tmp_path / "paper_last_reset.json").read_text(encoding="utf-8")
    )
    assert stamped == {"date": "2026-05-15"}


def test_in_memory_cache_skips_disk_read_after_first_reset(pdr):
    """After a successful reset, subsequent calls fast-path on the
    in-memory cache without touching the disk file."""
    patches = _force_flat() + [
        patch("project003.config.IBKR_LIVE", False),
        patch(
            "project003.services.paper_daily_reset._wipe_paper_state"
        ),
    ]
    for p in patches:
        p.start()
    try:
        pdr.maybe_reset(_dt.date(2026, 5, 15))
    finally:
        for p in patches:
            p.stop()
    # Second call: even if the disk file is removed, the in-memory
    # cache should still short-circuit.
    pdr._last_reset_path().unlink()
    with patch("project003.config.IBKR_LIVE", False):
        r = pdr.maybe_reset(_dt.date(2026, 5, 15))
    assert r["status"] == "skipped"
    assert r["reason"] == "already_reset_today"
