"""C8 from the 2026-05-13 audit: closing a position must NEVER be
blocked by the circuit breaker.

The breaker exists to short-circuit cascading bad reads (a hung
gateway returning 30 s timeouts on each query). But the exact failure
mode that opens the breaker — a sluggish IBKR — is also when a panic
exit is most needed. Blocking the SELL because earlier READS failed
is the wrong tradeoff.

Fix: `broker.orders.execute_exit` calls `_ib_call(..., _force=True)`
so the breaker check is bypassed for exit submissions.
"""
from __future__ import annotations

from unittest.mock import patch


def test_execute_exit_source_uses_force_true():
    """Static source check: `broker/orders.py:execute_exit` must call
    `_ib_call(_inner, _timeout=60.0, _force=True)`. This is the C8
    bypass — encoded as a single line that grep can verify. If anyone
    changes it back to the default `_force=False`, this test breaks.
    """
    import inspect
    from project003.broker import orders as _orders
    src = inspect.getsource(_orders.execute_exit)
    assert "_force=True" in src, (
        "execute_exit must call _ib_call with _force=True so SELL-to-"
        "close bypasses the circuit breaker."
    )
    # And the only _ib_call invocation inside execute_exit should be
    # the one with _force=True (catch a regression where someone adds
    # a second _ib_call site without forcing).
    ib_call_lines = [
        line for line in src.splitlines()
        if "_ib_call(" in line and "_force" not in line and not line.strip().startswith("#")
    ]
    assert not ib_call_lines, (
        f"execute_exit has _ib_call sites without _force=True: "
        f"{ib_call_lines}"
    )


def test_circuit_breaker_open_still_allows_force():
    """Even when the breaker is OPEN, an `_ib_call(..., _force=True)`
    must pass through (it skips `_cb_check_or_raise`). This is the
    contract that C8 relies on."""
    from project003.broker import circuit_breaker as _cb
    from project003.broker.ib_call import _ib_call

    # Force breaker open
    with _cb._cb_lock:
        _cb._cb_state["state"] = "open"
        _cb._cb_state["failure_count"] = _cb._CB_FAILURE_THRESHOLD
        import time as _t
        _cb._cb_state["opened_at"] = _t.time()

    try:
        # Without _force this should raise CircuitBreakerOpen.
        try:
            _ib_call(lambda: "should_not_run", _timeout=0.5)
            raised = False
        except _cb.CircuitBreakerOpen:
            raised = True
        except Exception:
            # Non-CB exception means we got past the breaker; not what
            # we want for this leg.
            raised = False
        assert raised, "breaker should have raised CircuitBreakerOpen"

        # With _force=True we expect to NOT be blocked by the breaker.
        # The call may still fail for other reasons (no IBKR), but
        # it must not be CircuitBreakerOpen.
        try:
            _ib_call(lambda: "ok", _timeout=0.5, _force=True)
            cb_raised = False
        except _cb.CircuitBreakerOpen:
            cb_raised = True
        except Exception:
            cb_raised = False  # other errors are fine, just not CB
        assert cb_raised is False, (
            "with _force=True the breaker must not block the call"
        )
    finally:
        # Reset breaker so we don't poison other tests.
        with _cb._cb_lock:
            _cb._cb_state["state"] = "closed"
            _cb._cb_state["failure_count"] = 0
            _cb._cb_state["opened_at"] = 0.0
