"""Shared module-level state for the manual-trade subsystem.

Owns the locks + state dicts that multiple manual.* modules need to
coordinate around. Behaviour (helpers, execution, snapshots) lives
in sibling modules that import these symbols.

Splitting state from behaviour avoids circular imports: every
manual.* module imports `state` first, then behaviour modules can
freely depend on each other.
"""
from __future__ import annotations

import threading
from pathlib import Path


# ── Locks ──
# Re-entrant: helpers nest under this for multi-step state mutations.
state_lock = threading.RLock()


# ── Live position (manual desk side) ──
# Mirrors what IBKR shows for the manual-owned position.
position: dict = {
    "active": False,
    "trade_id": None,
    "direction": None,
    "option_symbol": None,
    "avg_price": 0.0,
    "contracts_broker": 0,
    "breakeven": 0.0,
    "current_price": 0.0,
    "pnl_pct": 0.0,
}


# ── Entry-in-flight ──
# Set during execute_entry → cleared on fill OR cancel.
entry_state: dict = {
    "inflight": False,
    "trade_id": None,
    "direction": None,
    "option_symbol": None,
    "started_at": 0.0,
}


# ── Recovery tracking ──
recovery_state: dict = {"last_attempt": 0.0}


# ── Background reconcile loop state ──
# Stop signal + drift counters consumed by the background thread that
# polls IBKR for position drift.
reconcile_stop_event = threading.Event()
reconcile_state: dict = {
    "last_trade_id": None,
    "last_signature": None,
    "flat_checks": 0,
}


# ── Broker stop managers ──
# Maps trade_id → stop manager. Each holds an IBKR client ref and
# must be invalidated on mode swap.
broker_stop_managers: dict[str, object] = {}


# ── UI settings ──
# Operator-picked direction + position size + broker-flag. Updated
# by POST /api/settings; read by SSE event builder + execution path.
ui: dict = {
    "direction": "long",
    "position_pct": 0.0,
    "use_broker": True,
}


# ── Manual override flags ──
# UI buttons set + clear these to suspend the auto sell engine
# (`sell_enabled`), allow a manual buy mid-position (`buy_enabled`),
# or neutralize discipline checks (`discipline_neutralized`).
manual_override: dict = {
    "sell_enabled": False,
    "buy_enabled": False,
    "discipline_neutralized": False,
}


# ── Pending orders persistence ──
PENDING_ORDERS_PATH = Path("project003/runtime/pending_orders.json")
PENDING_ORDER_TIMEOUT = 60.0  # seconds before unconfirmed → failed
pending_orders: dict[str, dict] = {}


# ── Exit plan cache (per trade) ──
# Maps trade_id → {tranche_name: contracts}. Built once at entry,
# referenced by exit-time tranche execution.
exit_plan: dict[str, dict[str, int]] = {}


