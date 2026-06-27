"""Circuit breaker invariants for `_ib_call`.

Verifies: 3 consecutive failures open the breaker; subsequent calls
fail-fast (no 30s wait); after the cooldown, a successful call closes
the breaker. Pinned to lock in the protective behavior that today's
hung-gateway scenario needed.
"""
from __future__ import annotations

import time

import pytest


@pytest.fixture(autouse=True)
def _reset_breaker():
    """Reset breaker state before each test."""
    from project003.broker import services as bs
    with bs._cb_lock:
        bs._cb_state["state"] = "closed"
        bs._cb_state["failure_count"] = 0
        bs._cb_state["opened_at"] = 0.0
    yield
    with bs._cb_lock:
        bs._cb_state["state"] = "closed"
        bs._cb_state["failure_count"] = 0


def test_circuit_breaker_initially_closed():
    from project003.broker.services import circuit_breaker_state
    s = circuit_breaker_state()
    assert s["state"] == "closed"
    assert s["failure_count"] == 0


def test_circuit_breaker_opens_after_threshold_failures():
    """Three consecutive failures must open the breaker."""
    from project003.broker import services as bs
    with bs._cb_lock:
        bs._cb_state["state"] = "closed"
        bs._cb_state["failure_count"] = 0
    for _ in range(3):
        bs._cb_record_failure(time)
    s = bs.circuit_breaker_state()
    assert s["state"] == "open"
    assert s["failure_count"] == 3


def test_circuit_breaker_short_circuits_when_open():
    """When open, _cb_check_or_raise must raise immediately (no wait)."""
    from project003.broker import services as bs
    with bs._cb_lock:
        bs._cb_state["state"] = "open"
        bs._cb_state["opened_at"] = time.time()
        bs._cb_state["failure_count"] = 3
    with pytest.raises(bs.CircuitBreakerOpen):
        bs._cb_check_or_raise(time)


def test_circuit_breaker_transitions_to_half_open_after_cooldown():
    """Past the cooldown, the next call should transition state to
    half_open rather than fail-fast."""
    from project003.broker import services as bs
    with bs._cb_lock:
        bs._cb_state["state"] = "open"
        bs._cb_state["opened_at"] = time.time() - bs._CB_OPEN_DURATION_S - 1
        bs._cb_state["failure_count"] = 3
    # Should NOT raise — transitions to half_open.
    bs._cb_check_or_raise(time)
    assert bs._cb_state["state"] == "half_open"


def test_circuit_breaker_closes_on_success():
    """A successful call resets the failure counter and closes the
    breaker."""
    from project003.broker import services as bs
    with bs._cb_lock:
        bs._cb_state["state"] = "half_open"
        bs._cb_state["failure_count"] = 3
    bs._cb_record_success()
    assert bs._cb_state["state"] == "closed"
    assert bs._cb_state["failure_count"] == 0


def test_single_failure_does_not_open_breaker():
    """Below threshold, the breaker stays closed."""
    from project003.broker import services as bs
    bs._cb_record_failure(time)
    assert bs._cb_state["state"] == "closed"
    assert bs._cb_state["failure_count"] == 1
