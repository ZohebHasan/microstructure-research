"""
Trading rules engine.

- One trade per day
- 9:30 AM – 11:15 AM ET window only
- Cash account — no PDT restrictions, trade as long as cash is settled
"""
import datetime
import json
import os
from zoneinfo import ZoneInfo

from project003.config import (
    MAX_DAILY_LOSS_DOLLAR,
    MAX_DAILY_LOSING_TRADES,
    TRADING_WINDOW_CLOSE_ET,
    TRADING_WINDOW_OPEN_ET,
)

ET = ZoneInfo("America/New_York")

from project003 import state_paths as _state_paths


def _state_file() -> str:
    return str(_state_paths.strategy_state())


# In-memory cache to avoid reading disk on every SSE push.
# Per-mode keyed so paper and cash never share entries.
_state_cache: dict | None = None
_state_cache_mode: str | None = None
_state_cache_time = 0.0
_STATE_CACHE_TTL = 1.0  # seconds


def _invalidate_cache() -> None:
    global _state_cache, _state_cache_mode, _state_cache_time
    _state_cache = None
    _state_cache_mode = None
    _state_cache_time = 0.0


_state_paths.register_invalidator(_invalidate_cache)
# No PDT limits — cash account, trade freely as long as cash is settled


def _default_state() -> dict:
    return {
        "state_date": None,
        "trades_today": 0,
        "last_trade_date": None,
        "day_trades": [],
        "window_override": False,
        "daily_realized_pnl": 0.0,
        "losing_trades_today": 0,
        "daily_locked": False,
        "daily_lock_reason": None,
    }


def _parse_et_time(label: str) -> datetime.time:
    hour, minute = [int(part) for part in str(label).split(":", 1)]
    return datetime.time(hour, minute)


WINDOW_OPEN = _parse_et_time(TRADING_WINDOW_OPEN_ET)
WINDOW_CLOSE = _parse_et_time(TRADING_WINDOW_CLOSE_ET)


def _roll_state_day(state: dict) -> dict:
    today = today_et()
    if state.get("state_date") == today:
        return state
    state["state_date"] = today
    state["trades_today"] = 0
    state["last_trade_date"] = None
    state["window_override"] = False
    state["daily_realized_pnl"] = 0.0
    state["losing_trades_today"] = 0
    state["daily_locked"] = False
    state["daily_lock_reason"] = None
    return state


def _normalize_state(state: dict) -> dict:
    normalized = _default_state()
    normalized.update(state or {})
    return _roll_state_day(normalized)


def _ensure_runtime_dir():
    os.makedirs(os.path.dirname(_state_file()), exist_ok=True)


def _load_state() -> dict:
    global _state_cache, _state_cache_mode, _state_cache_time
    import time
    now = time.time()
    suffix = _state_paths.mode_suffix()
    if (
        _state_cache is not None
        and _state_cache_mode == suffix
        and now - _state_cache_time < _STATE_CACHE_TTL
    ):
        return _state_cache
    _ensure_runtime_dir()
    path = _state_file()
    if os.path.exists(path):
        with open(path) as f:
            _state_cache = _normalize_state(json.load(f))
    else:
        _state_cache = _normalize_state({})
    _state_cache_mode = suffix
    _state_cache_time = now
    return _state_cache


def _save_state(state: dict):
    global _state_cache, _state_cache_mode, _state_cache_time
    _ensure_runtime_dir()
    state = _normalize_state(state)
    with open(_state_file(), "w") as f:
        json.dump(state, f, indent=2)
    _state_cache = state
    _state_cache_mode = _state_paths.mode_suffix()
    _state_cache_time = 0.0  # force reload on next read


def now_et() -> datetime.datetime:
    return datetime.datetime.now(ET)


def today_et() -> str:
    return now_et().strftime("%Y-%m-%d")


# ── Trading window ──────────────────────────────────────────

def in_trading_window() -> bool:
    """True if current time is within the configured intraday entry window."""
    state = _load_state()
    if state.get("window_override", False):
        return True
    t = now_et().time()
    return WINDOW_OPEN <= t <= WINDOW_CLOSE


def trading_window_status() -> dict:
    state = _load_state()
    t = now_et()
    current = t.time()
    override = bool(state.get("window_override", False))
    return {
        "in_window": override or (WINDOW_OPEN <= current <= WINDOW_CLOSE),
        "current_time_et": current.strftime("%H:%M:%S"),
        "window": "OVERRIDE" if override else f"{TRADING_WINDOW_OPEN_ET} – {TRADING_WINDOW_CLOSE_ET} ET",
    }


# ── One trade per day ──────────────────────────────────────

def can_trade_today() -> bool:
    state = _load_state()
    if state.get("daily_locked"):
        return False
    return state.get("last_trade_date") != today_et()


def get_risk_status() -> dict:
    state = _load_state()
    return {
        "daily_realized_pnl": float(state.get("daily_realized_pnl", 0.0) or 0.0),
        "losing_trades_today": int(state.get("losing_trades_today", 0) or 0),
        "daily_locked": bool(state.get("daily_locked", False)),
        "daily_lock_reason": state.get("daily_lock_reason"),
        "last_trade_date": state.get("last_trade_date"),
    }


def reset_trade_lock():
    """Clear the one-trade-per-day lock so a new entry is allowed.

    Called when reconciliation confirms the previous trade is fully flat
    (orphaned position recovered and closed, or trade abandoned with no
    broker positions remaining).
    """
    state = _load_state()
    if state.get("last_trade_date") == today_et():
        state["last_trade_date"] = None
        _save_state(state)


def record_trade():
    state = _load_state()
    state["last_trade_date"] = today_et()
    state["trades_today"] = state.get("trades_today", 0) + 1
    _save_state(state)


def record_trade_result(realized_pnl_dollar: float):
    state = _load_state()
    pnl = round(float(realized_pnl_dollar or 0.0), 2)
    state["daily_realized_pnl"] = round(float(state.get("daily_realized_pnl", 0.0) or 0.0) + pnl, 2)
    if pnl < 0:
        state["losing_trades_today"] = int(state.get("losing_trades_today", 0) or 0) + 1

    reason = None
    if state["daily_realized_pnl"] <= -float(MAX_DAILY_LOSS_DOLLAR):
        reason = f"Daily loss limit hit ({state['daily_realized_pnl']:.2f})"
    elif int(state.get("losing_trades_today", 0) or 0) >= int(MAX_DAILY_LOSING_TRADES):
        reason = f"Daily losing-trade limit hit ({state['losing_trades_today']})"

    state["daily_locked"] = bool(reason)
    state["daily_lock_reason"] = reason
    _save_state(state)


# ── Broker availability (cash account — no PDT) ──────────

def get_broker_availability(use_broker: bool = True) -> dict:
    state = _load_state()
    can = can_trade_today()
    broker_available = use_broker and can

    reason = None
    if state.get("daily_locked"):
        reason = state.get("daily_lock_reason") or "Daily risk lock active"
    elif not can:
        reason = "Already traded today"

    return {
        "can_trade": can,
        "broker_available": broker_available,
        "reason": reason,
        "daily_locked": bool(state.get("daily_locked", False)),
        "daily_lock_reason": state.get("daily_lock_reason"),
        "daily_realized_pnl": float(state.get("daily_realized_pnl", 0.0) or 0.0),
        "losing_trades_today": int(state.get("losing_trades_today", 0) or 0),
    }


