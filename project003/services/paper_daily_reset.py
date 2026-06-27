"""Paper-mode daily state reset.

Each trading day in paper mode, wipe all carry-over state so the day's
test run starts with a clean slate and the allocator's session budget
naturally caps at `config.SHARED_PAPER_CAPITAL` ($3000):

  - accounting_paper.db    → trades + trade_events tables
  - trade_log_paper.db     → model_trades, model_ticks, model_signals,
                             model_fills, model_datasets, capital_injections
  - oms_paper.db           → orders
  - order_audit_paper.db   → order_audit
  - positions registry     → positions table (lives inside accounting_paper.db)
  - exit_engine_state_paper.json, active_trade_paper.json,
    trade_journal_paper.jsonl, strategy_state_paper.json

The IBKR paper account's real cash balance is NOT touched — that stays
whatever the broker reports. The cap is purely a self-imposed ceiling
in `allocator/coordinator.py`.

Refuses to wipe if the system isn't flat (any open position, allocator
claim, or working order). In that case, emits a WARN alert and defers
to the next trigger.

Idempotent across calls within an ET date — once per day. State of the
last completed reset lives in `runtime/paper_last_reset.json` so a
mid-day process restart can tell whether today's wipe already ran.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import threading
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

_lock = threading.Lock()
_LAST_RESET_FILE = "paper_last_reset.json"
# In-memory cache to fast-path the per-tick call. The on-disk file is
# authoritative across restarts; this avoids a JSON read every tick.
_last_reset_cached: Optional[_dt.date] = None


def _runtime_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "runtime"


def _last_reset_path() -> Path:
    return _runtime_dir() / _LAST_RESET_FILE


def _read_last_reset_date() -> Optional[_dt.date]:
    try:
        p = _last_reset_path()
        if not p.exists():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        return _dt.date.fromisoformat(str(data.get("date", "")))
    except Exception:
        return None


def _write_last_reset_date(d: _dt.date) -> None:
    try:
        _runtime_dir().mkdir(parents=True, exist_ok=True)
        _last_reset_path().write_text(
            json.dumps({"date": d.isoformat()}), encoding="utf-8",
        )
    except Exception:
        log.exception("paper_daily_reset: could not stamp last_reset_date")


def _system_is_flat() -> tuple[bool, str]:
    """Returns (is_flat, reason_if_not).

    Flat means: no open rows in the position registry, no live
    allocator claims, and no working orders in OMS.
    """
    try:
        from project003.positions import get_open_positions
        opens = get_open_positions() or []
        if opens:
            return False, f"{len(opens)} open position(s) in registry"
    except Exception as e:
        return False, f"position-registry query failed: {e}"
    try:
        from project003.allocator import get_capital_allocator
        alloc = get_capital_allocator()
        if alloc._claims:
            return False, f"allocator has {len(alloc._claims)} active claim(s)"
    except Exception as e:
        return False, f"allocator query failed: {e}"
    try:
        from project003.oms.manager import get_oms
        active = get_oms().get_active_orders()
        if active:
            return False, f"OMS has {len(active)} active order(s)"
    except Exception as e:
        return False, f"OMS query failed: {e}"
    return True, ""


_JSON_STATE_ACCESSORS = (
    "exit_engine_state",
    "active_trade",
    "trade_journal",
    "strategy_state",
)


def _wipe_paper_state() -> None:
    """Truncate paper-mode DB tables + unlink paper JSON state files.

    Caller holds `_lock`, has confirmed paper mode + flatness.
    """
    from project003.broker.accounting import get_db as _get_accounting
    from project003.broker.trade_logger import get_trade_log_db
    from project003.oms.manager import get_oms
    from project003.order_verifier.verifier import get_verifier
    from project003.positions import registry as _pos_registry
    from project003 import state_paths

    _get_accounting().reset_state()
    log.info("paper reset: accounting tables wiped")
    get_trade_log_db().reset_state()
    log.info("paper reset: trade-log tables wiped")
    get_oms().reset_state()
    log.info("paper reset: oms tables wiped")
    get_verifier().reset_state()
    log.info("paper reset: order-audit table wiped")
    _pos_registry.reset_state()
    log.info("paper reset: position registry wiped")

    for accessor_name in _JSON_STATE_ACCESSORS:
        accessor = getattr(state_paths, accessor_name, None)
        if accessor is None:
            continue
        try:
            p = accessor()
            if p.exists():
                p.unlink()
                log.info("paper reset: removed %s", p.name)
        except Exception:
            log.exception(
                "paper reset: could not unlink %s", accessor_name
            )


def maybe_reset(today: Optional[_dt.date] = None) -> dict:
    """Run the daily wipe if (a) paper mode, (b) new ET date,
    (c) system flat. Returns a small status dict.

    Idempotent across calls within the same ET date. Safe to call from
    app startup, allocator session start, or any other chokepoint.
    """
    from project003 import config as _cfg
    if getattr(_cfg, "IBKR_LIVE", False):
        return {"status": "skipped", "reason": "live_mode"}

    today = today or _dt.datetime.now(ET).date()
    # Fast-path: in-memory cache spares the JSON read on every tick.
    global _last_reset_cached
    if _last_reset_cached == today:
        return {"status": "skipped", "reason": "already_reset_today",
                "last_reset": today.isoformat()}
    with _lock:
        last = _read_last_reset_date()
        if last == today:
            _last_reset_cached = today
            return {"status": "skipped", "reason": "already_reset_today",
                    "last_reset": last.isoformat()}

        is_flat, why = _system_is_flat()
        if not is_flat:
            log.warning("paper daily reset deferred: %s", why)
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "WARN", "paper_daily_reset_deferred",
                    f"paper daily reset deferred — system not flat: {why}",
                )
            except Exception:
                pass
            return {"status": "deferred", "reason": "not_flat",
                    "detail": why}

        try:
            _wipe_paper_state()
        except Exception as e:
            log.exception("paper daily reset failed")
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", "paper_daily_reset_failed",
                    f"paper daily reset raised: {e}",
                )
            except Exception:
                pass
            return {"status": "failed", "reason": str(e)}

        _write_last_reset_date(today)
        _last_reset_cached = today
        log.info("paper daily reset: complete for %s", today.isoformat())
        try:
            from project003 import reliability as _rel
            _rel.alert(
                "INFO", "paper_daily_reset",
                f"paper daily reset complete — state wiped for "
                f"{today.isoformat()}",
            )
        except Exception:
            pass
        return {"status": "completed", "date": today.isoformat()}
