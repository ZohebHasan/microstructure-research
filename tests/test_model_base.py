"""StrategyModel — the shared model pipeline.

These tests exercise `project003/models/base.py` directly through a
minimal `_FakeModel`, so the pipeline contract is verified independently
of model001/model002 strategy code. They are the regression guard for
the 2026-05-14 wedge bug: position identity is now reconstructed from
the registry, so a mid-trade restart can never strand a model.
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest

from project003.allocator.types import EntryResult, ExitResult
from project003.models.base import ModelState, StrategyModel


# ─────────────────────────────────────────────────────────────────────
# Fakes
# ─────────────────────────────────────────────────────────────────────

class _FakeAllocator:
    """Records calls; returns pre-programmed results."""

    def __init__(self):
        self.entry_result = EntryResult(
            success=True, contracts_filled=5, avg_fill_price=2.50,
            osi_symbol="TSLA260514C00450000", fills=[],
        )
        self.exit_result = ExitResult(
            success=True, contracts_filled=5, avg_fill_price=3.10,
            realized_pnl_dollars=300.0, fills=[],
        )
        self.entry_calls = []
        self.exit_calls = []

    def submit_entry(self, **kw):
        self.entry_calls.append(kw)
        return self.entry_result

    def submit_exit(self, **kw):
        self.exit_calls.append(kw)
        return self.exit_result

    # Touched by status_dict / _tick_preamble — harmless stubs.
    def pool(self):
        return 3000.0

    def start_session(self, *_a, **_k):
        pass


class _FakeModel(StrategyModel):
    owner = "fakemodel"
    owner_short = "fk"
    want_pct = 0.30
    contracts_cap = 100
    max_daily_entries = 2
    force_exit_min = 390.0

    def __init__(self):
        self.events = []
        self.arm_should_raise = False
        self.option_tick_result = None
        self.force_close_result = {"exit_reason": "eod_force_close"}
        super().__init__()

    # ── required hooks ──
    def _load_weights(self):
        return True

    def _register_owner(self):
        self.events.append("register_owner")

    def _load_paper_bp(self):
        return 3000.0

    def _arm_strategy(self, signal, direction, result, ctx):
        self.events.append("arm")
        if self.arm_should_raise:
            raise RuntimeError("simulated arm failure")

    def _strategy_on_option_tick(self, osi, bid, ask):
        return self.option_tick_result

    def _strategy_force_close(self, option_mid):
        return dict(self.force_close_result)

    def _rearm_strategy_on_recovery(self, row):
        self.events.append("rearm_recovery")

    def _mark_closed(self):
        self.events.append("mark_closed")

    def _on_exit_confirmed(self, exit_result, result, bid, ask, exit_pct):
        self.events.append("exit_confirmed")

    # ── overridable hooks ──
    def _resolve_option(self, direction, override_osi, override_bid,
                        override_ask):
        return ("TSLA260514C00450000", 2.45, 2.55)

    def _before_exit(self, result, exit_pct):
        self.events.append("before_exit")
        return {"snapshot": True}

    def _after_exit_failed(self, result, exit_pct, snapshot):
        self.events.append("after_exit_failed")

    def _on_entry_refused(self, signal, reason):
        self.events.append(f"entry_refused:{reason}")


@pytest.fixture
def model():
    m = _FakeModel()
    m._session_started = True
    alloc = _FakeAllocator()
    with patch("project003.allocator.get_capital_allocator",
               return_value=alloc):
        m._alloc = alloc
        yield m
    # (Model-layer retry timer was deleted 2026-05-15 — no teardown
    # needed.)


# ─────────────────────────────────────────────────────────────────────
# Entry
# ─────────────────────────────────────────────────────────────────────

def test_entry_closed_to_open_on_confirmed_fill(model):
    assert model.state is ModelState.CLOSED
    ok = model.submit_entry("long")
    assert ok is True
    assert model.state is ModelState.OPEN
    assert model._active_osi == "TSLA260514C00450000"
    assert model._contracts == 5
    assert model._entry_price == 2.50
    assert model._active_trade_id and model._active_trade_id.startswith("fk_")
    assert "arm" in model.events
    assert len(model._alloc.entry_calls) == 1


def test_entry_refused_returns_to_closed(model):
    model._alloc.entry_result = EntryResult(success=False, error="no_pool")
    ok = model.submit_entry("long")
    assert ok is False
    assert model.state is ModelState.CLOSED
    assert "entry_refused:no_pool" in model.events


def test_transient_refusal_refunds_the_daily_cap(model):
    model._alloc.entry_result = EntryResult(success=False, error="no_pool")
    assert model._entries_today == 0
    model.submit_entry("long")
    # `no_pool` is transient — the slot is refunded.
    assert model._entries_today == 0


def test_nontransient_refusal_keeps_the_cap_charged(model):
    model._alloc.entry_result = EntryResult(
        success=False, error="broker_rejected_order")
    model.submit_entry("long")
    # A real broker attempt consumed a slot — not refunded.
    assert model._entries_today == 1


def test_daily_cap_refuses_before_the_allocator(model):
    model._entries_today = model.max_daily_entries
    import datetime as _dt
    from zoneinfo import ZoneInfo
    model._entries_today_date = _dt.datetime.now(
        ZoneInfo("America/New_York")).date()
    ok = model.submit_entry("long")
    assert ok is False
    assert model.state is ModelState.CLOSED
    assert model._alloc.entry_calls == []
    assert "entry_refused:daily_cap" in model.events


def test_no_double_fire_when_not_closed(model):
    assert model.submit_entry("long") is True
    assert model.state is ModelState.OPEN
    # A second entry while OPEN must be refused without an allocator call.
    n_calls = len(model._alloc.entry_calls)
    assert model.submit_entry("long") is False
    assert len(model._alloc.entry_calls) == n_calls


def test_test_mode_suppresses_auto_entry(model):
    """In test_mode, a strategy-driven entry (operator=False) is refused
    before the allocator is ever called."""
    model._test_mode = True
    ok = model.submit_entry("long")  # operator defaults False
    assert ok is False
    assert model.state is ModelState.CLOSED
    assert model._alloc.entry_calls == []
    assert "entry_refused:test_mode_auto_entry_suppressed" in model.events


def test_test_mode_allows_operator_entry(model):
    """In test_mode, an operator entry (operator=True, what force_entry
    passes) still goes through the full pipeline."""
    model._test_mode = True
    ok = model.submit_entry("long", operator=True)
    assert ok is True
    assert model.state is ModelState.OPEN
    assert len(model._alloc.entry_calls) == 1


def test_test_mode_off_allows_auto_entry(model):
    """With test_mode off (default), a strategy-driven entry proceeds."""
    model._test_mode = False
    ok = model.submit_entry("long")
    assert ok is True
    assert model.state is ModelState.OPEN


def test_arm_failure_emergency_flattens(model):
    model.arm_should_raise = True
    ok = model.submit_entry("long")
    assert ok is False
    # The emergency flatten succeeded (fake allocator returns success) →
    # the model ends CLOSED, not stranded OPEN.
    assert model.state is ModelState.CLOSED
    # The emergency flatten went through the allocator as a market exit.
    assert model._alloc.exit_calls
    assert model._alloc.exit_calls[-1]["execution_style"] == "market"


# ─────────────────────────────────────────────────────────────────────
# Exit
# ─────────────────────────────────────────────────────────────────────

def _open_position(model):
    assert model.submit_entry("long") is True
    assert model.state is ModelState.OPEN
    model.events.clear()


def test_exit_full_fill_closes_position(model):
    _open_position(model)
    ok = model.submit_exit({"exit_reason": "target2"}, 3.05, 3.15)
    assert ok is True
    assert model.state is ModelState.CLOSED
    assert model._active_osi is None
    assert model._contracts == 0
    assert model.events == ["before_exit", "exit_confirmed", "mark_closed"]


def test_exit_partial_fill_reverts_to_open_and_records_failure(model):
    """Partial fill reverts to OPEN, records the failure for
    observability + alert, but does NOT schedule a model-layer retry
    (that loop was deleted 2026-05-15; broker layer now owns retry
    via its limit-then-market fallback)."""
    _open_position(model)
    model._alloc.exit_result = ExitResult(
        success=True, contracts_filled=2, avg_fill_price=3.10)  # of 5
    ok = model.submit_exit({"exit_reason": "stop"}, 3.05, 3.15)
    assert ok is False
    assert model.state is ModelState.OPEN
    assert model._failed_exit_count == 1
    assert "after_exit_failed" in model.events


def test_exit_zero_fill_reverts_to_open(model):
    _open_position(model)
    model._alloc.exit_result = ExitResult(success=False, error="rejected")
    ok = model.submit_exit({"exit_reason": "stop"}, 3.05, 3.15)
    assert ok is False
    assert model.state is ModelState.OPEN
    assert model._failed_exit_count == 1


def test_exit_throttled_after_recent_failure(model):
    _open_position(model)
    model._last_failed_exit_at = time.time()  # a failure just happened
    n = len(model._alloc.exit_calls)
    ok = model.submit_exit({"exit_reason": "stop"}, 3.05, 3.15)
    assert ok is False
    # Throttled — no allocator call.
    assert len(model._alloc.exit_calls) == n
    assert model.state is ModelState.OPEN


# (`test_exit_market_escalation_after_repeated_failures` was deleted
# 2026-05-15 along with the model-layer retry loop it tested. The
# broker layer's limit-then-market fallback now owns escalation.)


# ─────────────────────────────────────────────────────────────────────
# Restart recovery — the wedge-bug regression guard
# ─────────────────────────────────────────────────────────────────────

def test_reconstruct_on_boot_adopts_open_registry_position(model):
    row = {
        "owner": "fakemodel", "osi_symbol": "TSLA260514C00450000",
        "trade_id": "fk_recovered", "qty": 7, "avg_price": 2.80,
        "opened_at": "2026-05-14T10:30:00-04:00",
    }
    with patch("project003.positions.get_open_positions",
               return_value=[row]):
        model.reconstruct_on_boot()
    assert model.state is ModelState.OPEN
    assert model._active_osi == "TSLA260514C00450000"
    assert model._active_trade_id == "fk_recovered"
    assert model._contracts == 7
    assert model._entry_price == 2.80
    assert "rearm_recovery" in model.events


def test_reconstruct_then_exit_succeeds(model):
    """The whole point of the refactor: a position adopted from the
    registry can be sold — `submit_sell` is no longer gated on an
    in-memory-only trade dict that a restart wiped."""
    row = {
        "owner": "fakemodel", "osi_symbol": "TSLA260514C00450000",
        "trade_id": "fk_recovered", "qty": 5, "avg_price": 2.80,
        "opened_at": "2026-05-14T10:30:00-04:00",
    }
    with patch("project003.positions.get_open_positions",
               return_value=[row]):
        model.reconstruct_on_boot()
    assert model.state is ModelState.OPEN
    ok = model.submit_exit({"exit_reason": "manual"}, 3.0, 3.1)
    assert ok is True
    assert model.state is ModelState.CLOSED


def test_reconstruct_no_op_when_no_owned_row(model):
    other = {"owner": "someoneelse", "osi_symbol": "X", "qty": 1,
             "avg_price": 1.0, "trade_id": "x", "opened_at": None}
    with patch("project003.positions.get_open_positions",
               return_value=[other]):
        model.reconstruct_on_boot()
    assert model.state is ModelState.CLOSED


def test_reconstruct_does_not_clobber_a_live_position(model):
    _open_position(model)
    live_osi = model._active_osi
    row = {"owner": "fakemodel", "osi_symbol": "DIFFERENT", "qty": 9,
           "avg_price": 9.9, "trade_id": "other", "opened_at": None}
    with patch("project003.positions.get_open_positions",
               return_value=[row]):
        model.reconstruct_on_boot()
    # Already OPEN — adoption is refused, the live position is untouched.
    assert model._active_osi == live_osi
    assert model._contracts == 5


# ─────────────────────────────────────────────────────────────────────
# EOD watchdog
# ─────────────────────────────────────────────────────────────────────

def test_eod_watchdog_force_closes_past_force_exit_min(model):
    _open_position(model)
    model.force_exit_min = -10_000.0   # always "past" the threshold
    model._eod_watchdog_tick()
    # Force-close fired through `submit_exit` → position closed.
    assert model.state is ModelState.CLOSED
    assert model._alloc.exit_calls


def test_eod_watchdog_noop_when_not_open(model):
    model.force_exit_min = -10_000.0
    model._eod_watchdog_tick()
    assert model._alloc.exit_calls == []
    assert model.state is ModelState.CLOSED
