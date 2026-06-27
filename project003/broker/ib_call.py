"""Marshalled IBKR call dispatcher.

`_ib_call(fn, ...)` ships a callable to the persistent IB worker thread
(in `ib_client.py`), waits for the result with a timeout, and runs the
circuit breaker (in `circuit_breaker.py`) around the whole thing.

This is the single chokepoint every IBKR query goes through — so the
worker thread can own the asyncio loop and the breaker has one place to
record success/failure.
"""
from __future__ import annotations

import queue as _queue

from project003.broker.circuit_breaker import (
    _cb_check_or_raise,
    _cb_record_failure,
    _cb_record_success,
)
from project003.broker import ib_client as _ic


import logging as _logging
import threading as _threading

_log = _logging.getLogger("broker.ib_call")


def _drain_late_result(result_q: "_queue.Queue", fn_name: str,
                        grace_s: float) -> None:
    """F45 fix (2026-05-14 audit): after `_ib_call` times out, the
    inner work item is STILL on the worker thread and may complete
    later. Previously the result was put into a result_q with no
    consumer and silently discarded — if the work placed an order,
    the position landed at IBKR with no caller bookkeeping (orphan).

    This drainer keeps reading the abandoned queue for `grace_s`
    longer. A late result is logged LOUDLY (CRIT-level) so it
    correlates with the orphan-scanner / periodic-reconcile alert,
    and an operator can see exactly which call returned-after-timeout.
    """
    try:
        status, val = result_q.get(timeout=grace_s)
    except _queue.Empty:
        _log.warning(
            "ib_call: late-result drainer for %s gave up after %.0fs grace "
            "— inner work may still be running or genuinely hung",
            fn_name, grace_s,
        )
        return
    _log.critical(
        "ib_call: %s RETURNED AFTER TIMEOUT (status=%s). The caller has "
        "already unwound — if this call placed an order, the position is "
        "now an orphan and must be reconciled by the periodic reconciler. "
        "result=%r",
        fn_name, status, val,
    )
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "CRIT", "ib_call_late_result",
            f"{fn_name} returned after _ib_call timed out — caller already "
            f"unwound. Possible orphan position; periodic reconcile must "
            f"catch it.",
            fn=fn_name, status=status,
        )
    except Exception:
        pass


def _ib_call(fn, *args, _timeout: float = 30.0, _force: bool = False, **kwargs):
    """Run a function on the persistent IB worker thread.

    `_timeout` overrides the default 30s outer wait. Use longer when
    inner work can legitimately take longer (execute_exit needs 60s
    for limit-chase + market-fallback). Default 30s for fast queries.

    `_force=True` bypasses the circuit breaker — for the operator-
    triggered reconnect path that should run even when the breaker
    is open. Production code never sets this.

    Circuit breaker fails fast (raises `CircuitBreakerOpen`) when
    `_CB_FAILURE_THRESHOLD` consecutive calls have failed. Prevents
    cascading 30s waits when the IBKR Gateway is hung.

    F45: on timeout, a background drainer keeps watching the abandoned
    result queue so a late-arriving result (e.g. a placed order) is
    surfaced via a CRIT alert rather than silently discarded."""
    import time as _t
    if not _force:
        _cb_check_or_raise(_t)
    _ic._ensure_ib_thread()
    result_q: _queue.Queue = _queue.Queue()
    _ic._ib_call_latency.start_ns = _t.perf_counter_ns()
    _ic._ib_work_queue.put((fn, args, kwargs, result_q))
    try:
        status, val = result_q.get(timeout=_timeout)
    except _queue.Empty:
        _cb_record_failure(_t)
        # F45: spawn a daemon drainer to capture a late result.
        fn_name = getattr(fn, "__name__", repr(fn))
        _threading.Thread(
            target=_drain_late_result,
            args=(result_q, fn_name, 120.0),
            daemon=True,
            name=f"ib-late-drain-{fn_name}",
        ).start()
        raise TimeoutError(f"IB call timed out after {_timeout:.0f}s")
    finally:
        _ic._ib_call_latency.end_ns = _t.perf_counter_ns()
    if status == "error":
        _cb_record_failure(_t)
        raise val
    _cb_record_success()
    return val


def get_last_ib_call_ns() -> tuple[int, int]:
    """Return `(start_ns, end_ns)` of the most recent `_ib_call` on this
    thread. Returns `(0, 0)` if none yet."""
    return (
        getattr(_ic._ib_call_latency, "start_ns", 0),
        getattr(_ic._ib_call_latency, "end_ns", 0),
    )
