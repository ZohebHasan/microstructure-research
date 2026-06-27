"""Trade lifecycle + safety layer.

Despite the (renamed) history — this folder was originally the manual
operator's trading desk, now retired — this package is **load-bearing
live infrastructure** that every algo trade depends on.

What lives here:
  - `state.py`         — shared in-memory position + entry/recovery state
  - `position.py`      — position snapshot + state mutation helpers
                         (formerly `desk.py`)
  - `pending_orders.py`— pending-order state machine
  - `reconcile.py`     — the 2-second IBKR-vs-registry reconciler,
                         divergence monitor, restart recovery, and the
                         unconfirmed-order resolver
  - `broker_stops.py`  — broker-side StopOrder safety net for both the
                         (dead) manual desk and the algo models
                         (model001 cascade, model002)
  - `jobs.py`          — entry/exit job machinery
  - `execution.py`     — thin glue: trade finalization + unattended-mode
                         guards + a few small helpers
  - `helpers.py`       — pure formatting / math helpers
  - `trade_sessions.py`— UI session payload projection

The folder used to be named `manual/`; the rename matches what it
actually does today. The manual desk endpoints themselves are dead —
no operator-driven trades fire — but the reconcile/safety/execution
plumbing built around them is the live runtime.
"""
