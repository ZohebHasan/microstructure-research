"""Broker layer facade (re-export shim).

The real implementations live in focused modules:
  - `circuit_breaker.py` — IB-call breaker state + helpers
  - `ib_client.py` — worker thread, lazy connection, log filter,
    competing-session signal
  - `ib_call.py` — marshalled call dispatcher (`_ib_call`)
  - `contracts.py` — option contract construction
  - `account.py` — buying power, settled cash, positions
  - `pricing.py` — negotiation-ladder math + FV / momentum queries
  - `negotiation.py` — IBKR placement + repricing (`FillResult`,
    `_ibkr_place_*`)
  - `orders.py` — public API: `execute_entry`, `execute_exit`,
    `place_disaster_stop`, `cancel_order`, registry helpers
  - `order_invariant.py` — `_place_option_order` open/close invariant

This module exists so existing imports continue to work without churn:
  `from project003.broker.services import execute_entry` still resolves
  here, but the function body lives in `orders.py`.

New code should prefer importing from the focused modules.
"""
from __future__ import annotations

# ── Circuit breaker ────────────────────────────────────────────────────
from project003.broker.circuit_breaker import (  # noqa: F401
    CircuitBreakerOpen,
    _CB_FAILURE_THRESHOLD,
    _CB_OPEN_DURATION_S,
    _cb_check_or_raise,
    _cb_lock,
    _cb_record_failure,
    _cb_record_success,
    _cb_state,
    circuit_breaker_state,
)

# ── IB client lifecycle ────────────────────────────────────────────────
from project003.broker.ib_client import (  # noqa: F401
    _SuppressBenignIBErrors,
    _competing_session_state,
    _ensure_ib_thread,
    _ib_call_latency,
    _ib_client,
    _ib_thread,
    _ib_work_queue,
    _ib_worker_loop,
    _install_ib_log_filter,
    _get_ib_client,
    clear_competing_session_state,
    disconnect_ib_client,
    get_competing_session_state,
)

# ── Marshalled call dispatcher ─────────────────────────────────────────
from project003.broker.ib_call import (  # noqa: F401
    _ib_call,
    get_last_ib_call_ns,
)

# ── Contract construction ──────────────────────────────────────────────
from project003.broker.contracts import (  # noqa: F401
    _contract_to_osi,
    _make_option_contract,
)

# ── Open/close invariant (option order safety) ─────────────────────────
from project003.broker.order_invariant import _place_option_order  # noqa: F401

# ── Account queries ────────────────────────────────────────────────────
from project003.broker.account import (  # noqa: F401
    get_account_summary,
    get_all_broker_option_positions,
    get_buying_power,
    get_effective_account_summary,
    get_ibkr_buying_power,
    get_option_position,
    get_settled_cash,
)

# ── Pricing / FV / momentum helpers ────────────────────────────────────
from project003.broker.pricing import (  # noqa: F401
    _build_negotiation_plan,
    _compute_entry_try_price,
    _exit_urgency,
    _fallback_option_increment,
    _get_fair_value_limit,
    _get_live_quote,
    _get_precomputed_fv,
    _is_adverse_momentum,
    _is_open_burst,
    _last_good_quote,
    _refresh_reference_prices,
    _resolve_step_price,
    _round_to_increment,
    _snap_nickel,
)

# ── IBKR placement ─────────────────────────────────────────────────────
from project003.broker.negotiation import (  # noqa: F401
    FillResult,
    _ibkr_place_and_negotiate,
    _ibkr_place_market,
)

# ── Public order API ───────────────────────────────────────────────────
from project003.broker.orders import (  # noqa: F401
    _alert_orphan_fills,
    _register_entry_fills,
    _register_exit_fills,
    cancel_order,
    execute_entry,
    execute_entry_parallel,
    execute_exit,
    make_accounting_step_recorder,
    place_disaster_stop,
)

# F46 fix (2026-05-14 audit): last-fill timestamp. account.get_settled_cash
# reads this — if a fill happened in the last ~5s it forces a fresh
# IBKR accountSummary so position sizing doesn't run off a stale
# (pre-fill) cash snapshot. Updated by the fill-recording paths.
_last_fill_ts: float = 0.0


def mark_fill_observed() -> None:
    """Called by entry/exit fill bookkeeping when a broker fill lands.
    Cheap — just bumps the module-level timestamp."""
    global _last_fill_ts
    import time as _t
    _last_fill_ts = _t.time()
