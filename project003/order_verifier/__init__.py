"""Order Verifier — independent observer that sits between every caller and
the broker, recording (intent → placed → terminal-state) for every order
the system fires.

Built 2026-05-13 after a day of trust failures:
- Morning bug: broker filled, registry rejected the owner, no exception
  propagated → orphan position for 22 minutes.
- Afternoon bug: broker-side stop got stuck in PendingSubmit, no watcher
  noticed, every subsequent SELL got rejected as "uncovered" until I ran
  `reqGlobalCancel` manually.

Both bugs would have been caught in seconds if a verifier had been
watching the order lifecycle independently of the caller. This module is
that watcher.

Contract:
  - Every order placement goes through `verifier.record_intent()` BEFORE
    the broker call.
  - The broker call returns; the caller transitions the intent via
    `verifier.record_placed()` (with the IBKR orderId/permId).
  - A daemon thread subscribes to `ib.orderStatusEvent` and writes every
    status change to the audit row.
  - A watchdog thread cancels any order stuck in non-terminal state for
    `STUCK_TIMEOUT_S` (default 30s).
  - A drift reconciler compares the audit table to `ib.positions()` and
    `ib.openTrades()` every `DRIFT_INTERVAL_S` (default 60s); any
    mismatch fires CRIT.

Module surface kept tiny on purpose:
    record_intent(...)   → audit_id
    record_placed(audit_id, ibkr_order_id, ibkr_perm_id)
    record_status(audit_id, status, filled_qty, avg_fill_price)
    record_terminal(audit_id, final_state, error=None)
    start_watchdog()
    stop_watchdog()
    get_recent(limit=50)
"""
from .verifier import (
    OrderIntent,
    OrderVerifier,
    get_verifier,
    record_intent,
    record_placed,
    record_status,
    record_terminal,
    start_watchdog,
    stop_watchdog,
    get_recent,
)

__all__ = [
    "OrderIntent",
    "OrderVerifier",
    "get_verifier",
    "record_intent",
    "record_placed",
    "record_status",
    "record_terminal",
    "start_watchdog",
    "stop_watchdog",
    "get_recent",
]
