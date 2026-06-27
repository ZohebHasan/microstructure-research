"""System panic state — irrecoverable invariant violations.

A "panic" is what we engage when the system observes evidence of its own
malfunction. Right now the only trigger is an orphan position (a broker
position with no row in our registry) — see services/orphan_scanner.py.
That's a class of fault we cannot trade through: it means either the
registry-write path crashed mid-fill or the broker filled something we
don't think we ordered. Either way, real exposure the system doesn't
know about.

Contract:

  trigger_panic(trigger, payload)
      → flips TRADING_HALTED + persists halt_state.json
      → forces enabled=False on both schedulers
      → reqGlobalCancel + market-sells every TSLA option on IBKR
        (union of registry + broker truth)
      → writes a full incident JSON to runtime/panic_incidents/
      → raises a CRIT alert
      → persists panic_state.json (survives restart)
      → idempotent: subsequent triggers within the same panic record
        only append to the incident log

  is_panicked()
      Cheap in-memory check. submit_entry consults this — every entry
      path refuses with reason "panic_mode" while engaged. App boot
      also reads the persisted state and refuses to clear.

  clear_panic(operator, note)
      Operator-acknowledged release. Writes a clear-event row to the
      incident log, removes panic_state.json, flips the in-memory flag.
      DOES NOT clear TRADING_HALTED — operator must separately resume
      via /api/system/resume (two affirmations on purpose).

The halt flag and the panic flag are deliberately separate:
  - halt is an operator kill-switch that can be toggled at will.
  - panic is a one-way trip the SYSTEM engages on evidence of its own
    bug; operator must explicitly acknowledge before trading resumes.

Both have to be clear for entries to fire.
"""
from __future__ import annotations

import datetime
import json
import os
import threading
import time
import traceback
from datetime import timezone
from pathlib import Path
from typing import Any, Optional

from project003 import state_paths as _state_paths

_PANIC_STATE_PATH = _state_paths.panic_state_file()
_INCIDENTS_DIR = _state_paths.panic_incidents_dir()

_lock = threading.Lock()

# In-memory mirror of the persisted file. None = no panic engaged.
_panic_state: Optional[dict] = None


def is_panicked() -> bool:
    """Fast in-memory check. Called on every submit_entry."""
    return _panic_state is not None and bool(_panic_state.get("panicked", False))


def get_panic_state() -> Optional[dict]:
    """Read-only snapshot for /api/system/panic + diagnostics."""
    if _panic_state is None:
        return None
    return dict(_panic_state)


def load_persisted_panic_state() -> None:
    """Boot-time restore. Call once during app startup; no-op if file absent."""
    global _panic_state
    try:
        if not _PANIC_STATE_PATH.exists():
            return
        data = json.loads(_PANIC_STATE_PATH.read_text())
        if not bool(data.get("panicked", False)):
            return
        _panic_state = data
        print(
            f"[PANIC] state restored from {_PANIC_STATE_PATH}: ENGAGED "
            f"(trigger={data.get('trigger')}, "
            f"engaged_at={data.get('engaged_at')}). "
            f"All entries blocked until operator clears via "
            f"/api/system/panic/clear."
        )
    except Exception:
        traceback.print_exc()


def _persist_state() -> None:
    """Atomic JSON write. Caller holds _lock."""
    try:
        _PANIC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _panic_state is None:
            if _PANIC_STATE_PATH.exists():
                _PANIC_STATE_PATH.unlink()
            return
        tmp = _PANIC_STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_panic_state, indent=2, default=str))
        os.replace(str(tmp), str(_PANIC_STATE_PATH))
    except Exception:
        traceback.print_exc()


def _write_incident_record(record: dict) -> Path:
    """Append-only per-event JSON. One file per panic engagement;
    subsequent actions (additional triggers, clear events) re-write the
    same file with the updated action list.
    """
    _INCIDENTS_DIR.mkdir(parents=True, exist_ok=True)
    path = Path(record["incident_log"])
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, default=str))
    os.replace(str(tmp), str(path))
    return path


def _snapshot_state() -> dict:
    """Capture broker positions, registry positions, allocator claims,
    and pending OMS orders for the incident log."""
    snap: dict = {"captured_at": _now_iso()}
    try:
        from project003.broker.services import get_all_broker_option_positions
        snap["broker_positions"] = get_all_broker_option_positions() or []
    except Exception as e:
        snap["broker_positions_error"] = str(e)
    try:
        from project003.positions import get_open_positions
        snap["registry_positions"] = get_open_positions() or []
    except Exception as e:
        snap["registry_positions_error"] = str(e)
    try:
        from project003.allocator import get_capital_allocator
        snap["allocator_claims"] = {
            owner: {
                "dollars": c.dollars,
                "trade_id": c.trade_id,
                "osi_symbol": getattr(c, "osi_symbol", None),
            }
            for owner, c in get_capital_allocator()._claims.items()
        }
    except Exception as e:
        snap["allocator_claims_error"] = str(e)
    try:
        from project003.oms import get_oms, OrderState
        snap["active_orders"] = [
            {
                "intent": o.intent.name,
                "osi_symbol": o.osi_symbol,
                "state": o.state.name,
                "broker_order_id": getattr(o, "broker_order_id", None),
            }
            for o in get_oms().get_active_orders()
            if o.state not in (OrderState.FILLED, OrderState.REJECTED,
                               OrderState.CANCELED)
        ]
    except Exception as e:
        snap["active_orders_error"] = str(e)
    return snap


def _halt_models() -> list[dict]:
    """Flip TRADING_HALTED + schedulers' enabled=False. Returns per-step
    audit rows for the incident log."""
    steps: list[dict] = []
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        from project003.services.halt import persist_halt_state
        _m1cfg.TRADING_HALTED = True
        persist_halt_state(True)
        steps.append({"step": "set_trading_halted", "status": "ok"})
    except Exception as e:
        steps.append({"step": "set_trading_halted", "status": "error",
                      "error": str(e)})
    for name, importer in (
        ("model001", lambda: __import__(
            "project003.models.series_00.model001", fromlist=["get_scheduler"]
        ).get_scheduler()),
        ("model002", lambda: __import__(
            "project003.models.series_00.model002.scheduler", fromlist=["get_scheduler"]
        ).get_scheduler()),
    ):
        try:
            sched = importer()
            sched.enabled = False
            steps.append({"step": f"{name}.enabled=False", "status": "ok"})
        except Exception as e:
            steps.append({"step": f"{name}.enabled=False",
                          "status": "error", "error": str(e)})
    return steps


def _global_cancel() -> dict:
    """reqGlobalCancel — kill every in-flight broker order."""
    try:
        from project003.broker.services import _get_ib_client, _ib_call

        def _gc():
            ib = _get_ib_client()
            if ib is None:
                return False
            ib.client.reqGlobalCancel()
            return True

        ok = _ib_call(_gc, _timeout=8.0, _force=True)
        return {"step": "global_cancel",
                "status": "ok" if ok else "no_client"}
    except Exception as e:
        return {"step": "global_cancel", "status": "error", "error": str(e)}


def _flatten_all_positions() -> list[dict]:
    """Market-sell every TSLA option position on IBKR (union of
    registry and broker truth). Returns per-position result rows.

    Mirrors /api/system/close_all but invoked from the panic path —
    bypasses the active-exit-in-flight skip (since we just globally
    cancelled, nothing should be in-flight, and even if it were, we
    want it dead and replaced with a market order)."""
    rows: list[dict] = []
    try:
        from project003.broker.services import (
            _get_ib_client, _ib_call, execute_exit,
        )
        from project003.broker.account import _contract_to_osi
        from project003.positions import get_open_positions

        def _ibkr_truth():
            ib = _get_ib_client()
            out = []
            for pos in ib.positions():
                c = pos.contract
                if c.secType != "OPT":
                    continue
                qty = int(pos.position)
                if qty == 0:
                    continue
                out.append({
                    "osi_symbol": _contract_to_osi(c),
                    "qty": abs(qty),
                })
            return out

        try:
            ibkr_truth = _ib_call(_ibkr_truth, _timeout=8.0) or []
        except Exception as e:
            ibkr_truth = []
            rows.append({"_warning": "ibkr_truth_query_failed",
                         "error": str(e)})

        registry_rows = get_open_positions() or []
        by_osi: dict[str, dict] = {}
        for r in registry_rows:
            osi = r.get("osi_symbol")
            if osi:
                by_osi[osi] = {
                    "osi_symbol": osi,
                    "owner": r.get("owner") or "manual",
                    "qty": abs(int(r.get("qty", 0) or 0)),
                    "source": "registry",
                }
        for r in ibkr_truth:
            osi = r.get("osi_symbol")
            if osi and osi not in by_osi:
                by_osi[osi] = {
                    "osi_symbol": osi,
                    # Orphan: not in registry, so no real owner to look
                    # up. broker_stop is the registered identity for
                    # system-initiated emergency closes.
                    "owner": "broker_stop",
                    "qty": int(r.get("qty", 0)),
                    "source": "ibkr_orphan",
                }

        if not by_osi:
            rows.append({"_note": "no positions to flatten"})
            return rows

        for p in by_osi.values():
            osi = p["osi_symbol"]
            qty = abs(int(p["qty"]))
            owner = p["owner"]
            source = p["source"]
            if not osi or qty <= 0:
                continue
            try:
                from project003.data import market_stream
                with market_stream._option_quotes_lock:
                    q = market_stream._option_quotes.get(osi, {}) or {}
                bid = float(q.get("bid", 0) or 0)
                ask = float(q.get("ask", 0) or 0)
            except Exception:
                bid, ask = 0.0, 0.0
            try:
                fills = execute_exit(
                    osi_symbol=osi, contracts=qty, bid=bid, ask=ask,
                    exit_pct=100.0, execution_style="market",
                    exit_reason="panic_flatten", owner=owner,
                )
                filled = sum(
                    int(getattr(f, "filled_qty", 0) or 0)
                    for f in (fills or [])
                    if getattr(f, "success", False)
                )
                rows.append({
                    "osi_symbol": osi, "owner": owner, "source": source,
                    "qty_requested": qty, "filled_qty": filled,
                    "remaining_qty": max(0, qty - filled),
                    "success": filled >= qty,
                    "fills": [{"qty": getattr(f, "filled_qty", 0),
                               "price": getattr(f, "filled_price", 0),
                               "broker": getattr(f, "broker", "")}
                              for f in (fills or [])],
                })
            except Exception as e:
                rows.append({
                    "osi_symbol": osi, "owner": owner, "source": source,
                    "qty_requested": qty, "success": False,
                    "error": str(e),
                })
    except Exception as e:
        rows.append({"_fatal": "flatten_loop_raised", "error": str(e),
                     "traceback": traceback.format_exc()})
    return rows


def _now_iso() -> str:
    return datetime.datetime.now(timezone.utc).isoformat()


def trigger_panic(trigger: str, payload: Optional[dict] = None) -> dict:
    """Engage full panic mode. Idempotent — repeat calls only append.

    Sequence (in order, each step's outcome captured in the incident log):
      1. Snapshot state (broker, registry, allocator, OMS)
      2. Halt: TRADING_HALTED=True + both schedulers' enabled=False
      3. reqGlobalCancel
      4. Market-sell every TSLA option (registry ∪ broker truth)
      5. Snapshot state again (post-flatten)
      6. Persist panic_state.json + incident JSON
      7. CRIT alert

    Returns the action record (also written to incident log)."""
    global _panic_state
    with _lock:
        is_first_trigger = _panic_state is None
        if is_first_trigger:
            engaged_at = _now_iso()
            incident_id = engaged_at.replace(":", "-").replace(".", "-")
            incident_log = str(_INCIDENTS_DIR / f"panic_{incident_id}.json")
            _panic_state = {
                "panicked": True,
                "engaged_at": engaged_at,
                "trigger": trigger,
                "trigger_payload": payload or {},
                "incident_log": incident_log,
                "actions": [],
            }
        else:
            # Subsequent triggers append to the same record. The system
            # is already halted + flattened; just log the new evidence.
            _panic_state["actions"].append({
                "at": _now_iso(),
                "kind": "additional_trigger",
                "trigger": trigger,
                "payload": payload or {},
            })
            _persist_state()
            try:
                _write_incident_record(_panic_state)
            except Exception:
                traceback.print_exc()
            return dict(_panic_state)

        # First trigger: run the full sequence.
        action = {
            "at": _now_iso(),
            "kind": "engage",
            "trigger": trigger,
            "payload": payload or {},
        }
        try:
            action["snapshot_before"] = _snapshot_state()
        except Exception as e:
            action["snapshot_before_error"] = str(e)
        action["halt_steps"] = _halt_models()
        action["global_cancel"] = _global_cancel()
        action["flatten_results"] = _flatten_all_positions()
        try:
            action["snapshot_after"] = _snapshot_state()
        except Exception as e:
            action["snapshot_after_error"] = str(e)
        _panic_state["actions"].append(action)

        _persist_state()
        try:
            _write_incident_record(_panic_state)
        except Exception:
            traceback.print_exc()

        try:
            from project003 import reliability as _rel
            _rel.alert(
                "CRIT", "panic_mode",
                f"PANIC ENGAGED ({trigger}) — both models halted, "
                f"all positions flattened. Operator must review "
                f"{_panic_state['incident_log']} and call "
                f"POST /api/system/panic/clear before trading resumes.",
                trigger=trigger,
                incident_log=_panic_state["incident_log"],
            )
        except Exception:
            traceback.print_exc()

        print(
            f"[PANIC] ENGAGED — trigger={trigger}. "
            f"Halted, flattened, locked. "
            f"Incident log: {_panic_state['incident_log']}"
        )
        return dict(_panic_state)


def clear_panic(operator: str, note: str = "") -> dict:
    """Operator-acknowledged release. Wipes the panic flag + file but
    leaves TRADING_HALTED untouched (operator must separately call
    /api/system/resume to re-enable trading). Returns the final
    incident record before clearing."""
    global _panic_state
    with _lock:
        if _panic_state is None:
            return {"status": "no_panic_active"}
        final = dict(_panic_state)
        final["actions"].append({
            "at": _now_iso(),
            "kind": "clear",
            "operator": operator,
            "note": note,
        })
        # Update incident log with the clear event before wiping state.
        try:
            _write_incident_record(final)
        except Exception:
            traceback.print_exc()
        try:
            from project003 import reliability as _rel
            _rel.alert(
                "INFO", "panic_cleared",
                f"PANIC cleared by operator={operator!r}: {note!r}",
                incident_log=final.get("incident_log"),
            )
        except Exception:
            pass
        _panic_state = None
        _persist_state()
        print(f"[PANIC] cleared by operator={operator!r}")
        return {"status": "cleared", "final_state": final}
