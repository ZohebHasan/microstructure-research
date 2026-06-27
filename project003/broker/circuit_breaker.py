"""Circuit breaker around `_ib_call`.

When the IBKR Gateway is flaky (Docker container hung, network glitch),
every `_ib_call` sits for its full timeout — 30-60s. That blocks
everything: cascade ticks, force-exits, the reconcile watcher. By the
time the operator notices, we've burned minutes of mid-trade silence.

States:
  - CLOSED: calls go through normally.
  - OPEN: after `FAILURE_THRESHOLD` consecutive timeouts/errors, all
          calls fail-fast with `CircuitBreakerOpen` for
          `OPEN_DURATION_S` seconds.
  - HALF_OPEN: after the open window, the next call is allowed through.
               Success → close. Failure → re-open.

Pure protection: no application logic changes. Operators that want to
bypass (e.g. force-reconnect) pass `_force=True` to `_ib_call`.
"""
from __future__ import annotations

import threading

_CB_FAILURE_THRESHOLD = 3
_CB_OPEN_DURATION_S = 30.0
_cb_state: dict = {"state": "closed", "failure_count": 0, "opened_at": 0.0}
_cb_lock = threading.Lock()


class CircuitBreakerOpen(Exception):
    """Raised when `_ib_call` is short-circuited due to recent failures."""
    pass


def _cb_record_success() -> None:
    with _cb_lock:
        _cb_state["failure_count"] = 0
        _cb_state["state"] = "closed"


def _cb_record_failure(_t) -> None:
    with _cb_lock:
        _cb_state["failure_count"] += 1
        if _cb_state["failure_count"] >= _CB_FAILURE_THRESHOLD:
            _cb_state["state"] = "open"
            _cb_state["opened_at"] = _t.time()


def _cb_check_or_raise(_t) -> None:
    """If breaker is open, either short-circuit OR transition to half-open
    if the cooldown elapsed."""
    with _cb_lock:
        if _cb_state["state"] != "open":
            return
        if _t.time() - _cb_state["opened_at"] >= _CB_OPEN_DURATION_S:
            _cb_state["state"] = "half_open"
            return
        elapsed = _t.time() - _cb_state["opened_at"]
        raise CircuitBreakerOpen(
            f"IB call circuit breaker OPEN ({elapsed:.0f}s of "
            f"{_CB_OPEN_DURATION_S:.0f}s remaining). "
            f"Last {_cb_state['failure_count']} calls failed."
        )


def circuit_breaker_state() -> dict:
    """Diagnostic snapshot for `/api/system/status`."""
    import time as _t
    with _cb_lock:
        snap = dict(_cb_state)
    if snap["state"] == "open":
        snap["remaining_s"] = max(
            0.0, _CB_OPEN_DURATION_S - (_t.time() - snap["opened_at"]),
        )
    return snap
