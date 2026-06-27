"""L2 auto-recovery escalator state machine.

Covers project003/services/l2_recovery.py:
  - threshold-driven stage selection (60s / 120s / 180s)
  - anti-thrash cooldown (45s between fires)
  - monotonic escalation (never regress to a lower stage until reset)
  - stage 1 + 2 require fresh L1; otherwise skip to stage 3
  - reset() clears state when L2 recovers
  - stage 3 refuses with open positions (won't bounce gateway out from
    under live exposure)

The stage runners themselves (L2Stream method calls, docker subprocess)
are mocked — those are integration concerns. This file is the unit-level
guard on the escalation logic.
"""
from __future__ import annotations

import time
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _reset_state():
    """Wipe the escalator's module-level state before AND after each test."""
    from project003.services import l2_recovery as r
    r.reset()
    r._state["stage_3_in_flight"] = False
    yield
    r.reset()
    r._state["stage_3_in_flight"] = False


@pytest.fixture
def fresh_l1(monkeypatch):
    """L1 ticks happened recently — stages 1+2 are allowed."""
    monkeypatch.setattr(
        "project003.services.l2_recovery._l1_is_fresh", lambda: True,
    )


@pytest.fixture
def stale_l1(monkeypatch):
    """L1 also dead — escalator should skip stages 1+2 and go to 3."""
    monkeypatch.setattr(
        "project003.services.l2_recovery._l1_is_fresh", lambda: False,
    )


@pytest.fixture
def stub_stages(monkeypatch):
    """Replace the three _fire_stage_N runners with recorders. Returns
    a dict that maps stage → number of times fired."""
    calls = {1: 0, 2: 0, 3: 0}
    monkeypatch.setattr(
        "project003.services.l2_recovery._fire_stage_1",
        lambda: calls.__setitem__(1, calls[1] + 1),
    )
    monkeypatch.setattr(
        "project003.services.l2_recovery._fire_stage_2",
        lambda: calls.__setitem__(2, calls[2] + 1),
    )
    monkeypatch.setattr(
        "project003.services.l2_recovery._fire_stage_3",
        lambda: calls.__setitem__(3, calls[3] + 1),
    )
    return calls


def test_below_threshold_no_action(fresh_l1, stub_stages):
    from project003.services.l2_recovery import maybe_recover
    assert maybe_recover(l2_gap_s=30.0) is None
    assert maybe_recover(l2_gap_s=59.9) is None
    assert stub_stages == {1: 0, 2: 0, 3: 0}


def test_stage_1_fires_at_60s_gap(fresh_l1, stub_stages):
    from project003.services.l2_recovery import maybe_recover
    assert maybe_recover(l2_gap_s=60.0) == 1
    assert stub_stages[1] == 1


def test_stage_2_fires_at_120s_gap(fresh_l1, stub_stages):
    """Stage 2 should fire when gap >= 120s — but only after the
    anti-thrash cooldown has elapsed since the (implicit) stage 1."""
    from project003.services import l2_recovery as r
    # Simulate that stage 1 fired a long time ago — cooldown elapsed.
    r._state["last_attempt_ts"] = time.time() - 100.0
    r._state["last_stage_fired"] = 1
    assert r.maybe_recover(l2_gap_s=120.0) == 2
    assert stub_stages[2] == 1


def test_stage_3_fires_at_180s_gap(fresh_l1, stub_stages):
    from project003.services import l2_recovery as r
    r._state["last_attempt_ts"] = time.time() - 100.0
    r._state["last_stage_fired"] = 2
    assert r.maybe_recover(l2_gap_s=180.0) == 3
    assert stub_stages[3] == 1


def test_cooldown_prevents_immediate_refire(fresh_l1, stub_stages):
    """Two calls within the 45s cooldown — only the first fires."""
    from project003.services.l2_recovery import maybe_recover
    assert maybe_recover(l2_gap_s=60.0) == 1
    # Same instant, same gap — cooldown blocks
    assert maybe_recover(l2_gap_s=65.0) is None
    assert stub_stages[1] == 1


def test_escalation_is_monotonic(fresh_l1, stub_stages):
    """Once stage 2 has fired, a later call with a small gap (60s)
    must not regress back to stage 1 — escalator only moves forward
    until reset()."""
    from project003.services import l2_recovery as r
    r._state["last_attempt_ts"] = time.time() - 100.0
    r._state["last_stage_fired"] = 2
    # Gap dropped a bit but L2 still isn't healthy enough to call recovered.
    # Without monotonicity, the candidate stage would be 1.
    result = r.maybe_recover(l2_gap_s=60.0)
    # Either fires stage 3 (max(1, 2+1)) or skips if >3. max(1, 3)=3.
    assert result == 3
    assert stub_stages[1] == 0


def test_stage_3_holds_during_repeat_cooldown(fresh_l1, stub_stages):
    """After stage 3 fired, within the 10-min repeat cooldown, no re-fire."""
    from project003.services import l2_recovery as r
    r._state["last_attempt_ts"] = time.time() - 100.0   # 100s ago < 600s
    r._state["last_stage_fired"] = 3
    assert r.maybe_recover(l2_gap_s=300.0) is None
    assert stub_stages == {1: 0, 2: 0, 3: 0}


def test_stage_3_repeats_forever_after_cooldown(fresh_l1, stub_stages):
    """NEVER GIVES UP: once past the 10-min repeat cooldown, stage 3
    re-fires — and keeps re-firing until L2 recovers."""
    from project003.services import l2_recovery as r
    # Pretend stage 3 last fired 11 minutes ago (> 600s cooldown)
    r._state["last_attempt_ts"] = time.time() - 660.0
    r._state["last_stage_fired"] = 3
    assert r.maybe_recover(l2_gap_s=300.0) == 3
    assert stub_stages[3] == 1
    # And again, 11 more minutes later — still re-fires
    r._state["last_attempt_ts"] = time.time() - 660.0
    assert r.maybe_recover(l2_gap_s=300.0) == 3
    assert stub_stages[3] == 2


def test_stale_l1_skips_to_stage_3(stale_l1, stub_stages):
    """If L1 is dead too, the gateway itself is broken — depth
    resubscribe (stage 1) and in-process reconnect (stage 2) won't
    help. Skip directly to stage 3."""
    from project003.services.l2_recovery import maybe_recover
    assert maybe_recover(l2_gap_s=60.0) == 3
    assert stub_stages == {1: 0, 2: 0, 3: 1}


def test_reset_allows_fresh_escalation(fresh_l1, stub_stages):
    """After L2 recovers and reset() is called, a new incident starts
    cleanly from stage 1."""
    from project003.services.l2_recovery import maybe_recover, reset
    assert maybe_recover(l2_gap_s=60.0) == 1
    reset()
    # Past cooldown by virtue of reset (which zeros last_attempt_ts)
    assert maybe_recover(l2_gap_s=60.0) == 1
    assert stub_stages[1] == 2


def test_stage_3_refuses_with_open_positions(fresh_l1, monkeypatch, capsys):
    """Stage 3 must not auto-bounce the gateway when a position is open —
    that would abandon real exposure. Refuses + CRIT alerts instead."""
    from project003.services import l2_recovery as r

    # Open position present
    monkeypatch.setattr(
        "project003.positions.registry.get_open_positions",
        lambda: [{"osi_symbol": "TSLA260518C00420000", "qty": 1,
                  "owner": "model001"}],
    )
    alerts: list = []
    monkeypatch.setattr(
        r, "_alert",
        lambda level, msg, **kw: alerts.append((level, msg)),
    )

    # Drive directly to stage 3
    r._fire_stage_3()
    # Must NOT have spawned the worker (in_flight cleared)
    assert r._state["stage_3_in_flight"] is False
    assert any(level == "CRIT" and "refused" in msg.lower()
               for level, msg in alerts)


def test_get_state_returns_snapshot():
    from project003.services.l2_recovery import get_state, _state
    _state["attempts_count"] = 7
    s = get_state()
    assert s["attempts_count"] == 7
    # Mutating snapshot doesn't affect internal state
    s["attempts_count"] = 99
    assert get_state()["attempts_count"] == 7
