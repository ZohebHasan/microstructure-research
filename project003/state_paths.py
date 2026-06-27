"""Mode-aware persistent state file paths.

Paper and cash modes write to physically separate files so neither
trade log, P&L, position registry, nor in-flight trade state can leak
across modes. The active mode is determined by `config.IBKR_LIVE`.

Filenames are suffixed `_paper` or `_live`. Directories are unchanged
from the pre-isolation layout, so each subsystem keeps its own runtime
folder.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from project003 import config as _cfg

_PROJECT_ROOT = Path(__file__).resolve().parent
_RUNTIME = _PROJECT_ROOT / "runtime"
_MANUAL_RUNTIME = _PROJECT_ROOT / "manual" / "runtime"
_BROKER_RUNTIME = _PROJECT_ROOT / "broker" / "runtime"


def mode_suffix() -> str:
    return "live" if getattr(_cfg, "IBKR_LIVE", False) else "paper"


def accounting_db() -> Path:
    return _RUNTIME / f"accounting_{mode_suffix()}.db"


def trade_log_db() -> Path:
    return _RUNTIME / f"trade_log_{mode_suffix()}.db"


def oms_db() -> Path:
    return _RUNTIME / f"oms_{mode_suffix()}.db"


def order_audit_db() -> Path:
    """F1 fix (2026-05-14 audit): mode-aware order audit DB.
    Previously a single shared file; the verifier watchdog could call
    reqGlobalCancel against the live account from a paper-side stuck row.
    """
    return _RUNTIME / f"order_audit_{mode_suffix()}.db"


def halt_state_file() -> Path:
    return _RUNTIME / "halt_state.json"


def panic_state_file() -> Path:
    return _RUNTIME / "panic_state.json"


def panic_incidents_dir() -> Path:
    return _RUNTIME / "panic_incidents"


def mode_state_file() -> Path:
    return _RUNTIME / "mode_state.json"


def alerts_jsonl_file() -> Path:
    return _RUNTIME / "alerts.jsonl"


def orphan_fills_jsonl_file() -> Path:
    return _RUNTIME / "orphan_fills.jsonl"


def exit_engine_state() -> Path:
    return _RUNTIME / f"exit_engine_state_{mode_suffix()}.json"


def active_trade() -> Path:
    return _MANUAL_RUNTIME / f"active_trade_{mode_suffix()}.json"


def trade_journal() -> Path:
    return _MANUAL_RUNTIME / f"trade_journal_{mode_suffix()}.jsonl"


def strategy_state() -> Path:
    return _BROKER_RUNTIME / f"strategy_state_{mode_suffix()}.json"


# Registered per-mode cache invalidators. Modules that hold singletons or
# in-memory caches keyed off the active mode register a callback here, and
# the mode-toggle handler flushes everything by calling reset_caches().
_invalidators: list[Callable[[], None]] = []


def register_invalidator(fn: Callable[[], None]) -> None:
    if fn not in _invalidators:
        _invalidators.append(fn)


def reset_caches() -> None:
    for fn in list(_invalidators):
        try:
            fn()
        except Exception:
            pass
