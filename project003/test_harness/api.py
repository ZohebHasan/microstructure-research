"""Test-harness HTTP layer (APIRouter).

Owns every /api/test_harness/* endpoint plus the background-thread
state machinery for scenario runs. Mounted into the FastAPI app from
`app.py`. Lives next to the test-harness logic (runner, scenarios)
instead of in the monolithic app.py so it can be maintained alongside
the rest of the harness.

Every endpoint is gated behind `MH_TEST_HARNESS=1` in env. With that
flag unset, the routes still respond but refuse to do anything.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
from pathlib import Path

from fastapi import APIRouter

router = APIRouter(prefix="/api/test_harness", tags=["test_harness"])
log = logging.getLogger(__name__)


# ── Scenario-run state (single-flight: only one scenario at a time) ──
_harness_state: dict = {
    "status": "idle", "scenario": None, "result": None,
    "started_at": None, "finished_at": None,
}
_harness_lock = threading.Lock()


def _harness_run_in_thread(name: str) -> None:
    from project003.test_harness import run_scenario, run_all_scenarios
    try:
        result = run_all_scenarios() if name == "all" else run_scenario(name)
    except Exception as e:
        traceback.print_exc()
        result = {"status": "error", "message": str(e)}
    with _harness_lock:
        _harness_state["status"] = "done"
        _harness_state["result"] = result
        _harness_state["finished_at"] = time.time()


def _harness_disabled() -> dict | None:
    """Return a disabled-error payload if MH_TEST_HARNESS!=1, else None."""
    if os.getenv("MH_TEST_HARNESS") != "1":
        return {"status": "error",
                "message": "harness disabled (MH_TEST_HARNESS not set)"}
    return None


# ── Scenario runner ─────────────────────────────────────────────────

@router.post("/run")
async def run(payload: dict = None):
    """Run a single scenario by name (or "all"). Returns immediately;
    scenario runs in a background thread so it can call back into this
    same server without deadlocking the event loop. Poll /status."""
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    name = str(payload.get("scenario", "")).strip()
    if not name:
        return {"status": "error", "message": "payload.scenario required"}
    with _harness_lock:
        if _harness_state.get("status") == "running":
            return {"status": "error",
                    "message": f"already running: {_harness_state['scenario']}"}
        _harness_state["status"] = "running"
        _harness_state["scenario"] = name
        _harness_state["result"] = None
        _harness_state["started_at"] = time.time()
        _harness_state["finished_at"] = None
    threading.Thread(
        target=_harness_run_in_thread, args=(name,),
        daemon=True, name=f"harness-{name}",
    ).start()
    return {"status": "started", "scenario": name}


@router.get("/status")
async def status():
    """Poll for current harness run state."""
    with _harness_lock:
        return dict(_harness_state)


@router.get("/log")
async def get_log(limit: int = 200):
    """Tail of `runtime/test_harness.jsonl`."""
    try:
        p = Path("project003/runtime/test_harness.jsonl")
        if not p.exists():
            return {"events": [], "count": 0}
        with p.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            read = min(size, 64 * 1024)
            fh.seek(size - read)
            data = fh.read().decode("utf-8", errors="replace")
        lines = [ln for ln in data.splitlines() if ln.strip()][-int(limit):]
        events = []
        for ln in lines:
            try:
                events.append(json.loads(ln))
            except Exception:
                pass
        return {"events": events, "count": len(events)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/scenarios")
async def list_scenarios():
    """List available scenarios."""
    try:
        from project003.test_harness import SCENARIOS
        return {
            "scenarios": [
                {"name": s.name, "description": s.description,
                 "step_count": len(s.steps)}
                for s in SCENARIOS
            ],
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ── Reconciliation snapshot ─────────────────────────────────────────

@router.get("/state")
async def state():
    """Reconciliation snapshot: IBKR positions + orders, local
    registry, scheduler state for both models, allocator claims.

    Always returns `ibkr_positions` as a list. If the IBKR query
    fails we add an explicit `_error` field so verify_state can
    distinguish "really empty" from "we don't know."
    """
    err = _harness_disabled()
    if err:
        return err
    out: dict = {}

    # Single BOUNDED IBKR round-trip for positions + open orders. The
    # 8s `_timeout` is the load-bearing fix: this reconciliation
    # endpoint must NEVER hang. A slow / wedged gateway used to stall it
    # 30-60s (the unbounded `get_all_broker_option_positions` + a second
    # `_ib_call`), which made the harness's `verify_state` HTTP call time
    # out and falsely score scenarios FAIL. Now a degraded gateway just
    # yields `*_error` markers fast, and verify_state treats that as
    # INCONCLUSIVE — never a false FAIL.
    def _ib_snapshot():
        from project003.broker.services import _get_ib_client
        from project003.broker.account import _contract_to_osi
        ib = _get_ib_client()
        positions = []
        for pos in ib.positions():
            c = pos.contract
            if c.secType != "OPT" or int(pos.position) == 0:
                continue
            positions.append({
                "osi_symbol": _contract_to_osi(c), "broker": "ibkr",
                "qty": int(pos.position),
                "avg_price": (float(pos.avgCost) / 100.0
                              if pos.avgCost else 0.0),
            })
        orders = []
        for t in ib.trades():
            st = t.orderStatus.status
            if t.contract.symbol != "TSLA":
                continue
            if st in ("Filled", "Cancelled", "ApiCancelled", "Inactive"):
                continue
            orders.append({
                "osi": getattr(t.contract, "localSymbol", "").replace(" ", ""),
                "side": t.order.action,
                "qty": t.order.totalQuantity,
                "lmt": getattr(t.order, "lmtPrice", None),
                "status": st,
                "filled": t.orderStatus.filled,
                "permId": getattr(t.order, "permId", None),
            })
        return {"positions": positions, "orders": orders}
    try:
        from project003.broker.services import _ib_call
        snap = _ib_call(_ib_snapshot, _timeout=8.0)
        out["ibkr_positions"] = snap["positions"]
        out["ibkr_open_orders"] = snap["orders"]
    except Exception as e:
        out["ibkr_positions"] = []
        out["ibkr_positions_error"] = str(e)
        out["ibkr_open_orders_error"] = str(e)
    try:
        from project003.positions import get_open_positions
        out["registry"] = get_open_positions() or []
    except Exception as e:
        out["registry_error"] = str(e)
    def _model_snapshot(sched) -> dict:
        # `state` (the StrategyModel state-machine value) and `test_mode`
        # let scenarios assert the new pipeline directly.
        st = getattr(sched, "_state", None)
        return {
            "position_active": bool(getattr(sched, "_position_active", False)),
            "state": st.value if st is not None else None,
            "active_osi": getattr(sched, "_active_osi", None),
            "active_trade_id": getattr(sched, "_active_trade_id", None),
            "contracts": int(getattr(sched, "_contracts", 0) or 0),
            "paper_mode": bool(getattr(sched, "_paper_mode", True)),
            "test_mode": bool(getattr(sched, "_test_mode", False)),
        }
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        out["m001"] = _model_snapshot(get_m1())
    except Exception as e:
        out["m001_error"] = str(e)
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        out["m002"] = _model_snapshot(get_m2())
    except Exception as e:
        out["m002_error"] = str(e)
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        out["allocator"] = {
            "paper_mode": a.paper_mode,
            "pool": a.pool(),
            "claims": [c.owner for c in a._claims.values()],
        }
    except Exception as e:
        out["allocator_error"] = str(e)
    return out


# ── Test hooks (only available with MH_TEST_HARNESS=1) ──────────────

@router.post("/inject_mid")
async def inject_mid(payload: dict = None):
    """Push synthetic option quote into market_stream so the cascade
    tracker reacts as if it received a real IBKR quote. Drives the
    cascade trigger scenarios (stop, target1, target2, trail).

    Body: {"osi_symbol": "TSLA...", "bid": X, "ask": Y}
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    osi = str(payload.get("osi_symbol", "")).strip()
    bid = float(payload.get("bid", 0) or 0)
    ask = float(payload.get("ask", 0) or 0)
    if not osi or bid <= 0 or ask <= 0:
        return {"status": "error",
                "message": "need osi_symbol + bid > 0 + ask > 0"}
    try:
        from project003.data import market_stream
        with market_stream._option_quotes_lock:
            market_stream._option_quotes[osi] = {"bid": bid, "ask": ask}
        market_stream._fire_option_callbacks(osi, bid, ask, time.time())
        return {"status": "ok", "osi_symbol": osi, "bid": bid, "ask": ask,
                "mid": (bid + ask) / 2.0}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


def _set_m001_force_exit_minute(mins: float) -> None:
    """model001 has TWO time-of-day force-close paths: the base EOD
    watchdog (`scheduler.force_exit_min`) AND the engine's exit tracker,
    which reads `FORCE_EXIT_MINUTE` as a module global in both
    exit_tracker.py and cascade_exit.py. Patch all three so a test can
    actually hold a model001 position outside its 13:00 ET window."""
    from project003.models.series_00.model001.scheduler import get_scheduler as _g1
    import project003.models.series_00.model001.exit_tracker as _et
    import project003.models.series_00.model001.cascade_exit as _ce
    _g1().force_exit_min = float(mins)
    _et.FORCE_EXIT_MINUTE = float(mins)
    _ce.FORCE_EXIT_MINUTE = float(mins)


@router.post("/eod_override")
async def eod_override(payload: dict = None):
    """Override the EOD / time-of-day force-close threshold so it fires
    now (minutes_from_open=0) or never (a large value) instead of at the
    normal close. For model001 this patches BOTH the base EOD watchdog
    AND the engine exit-tracker's `FORCE_EXIT_MINUTE`. {"reset": true}
    restores per-model defaults."""
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    try:
        from project003.models.series_00.model002.scheduler import (
            get_scheduler as _get_m2,
        )
        from project003.models.series_00.model001.constants import FORCE_EXIT_MIN
        from project003.models.series_00.model002.constants import (
            FORCE_EXIT_MIN_FROM_OPEN,
        )
        m2 = _get_m2()
        if bool(payload.get("reset", False)):
            _set_m001_force_exit_minute(float(FORCE_EXIT_MIN))
            m2.force_exit_min = float(FORCE_EXIT_MIN_FROM_OPEN)
            return {"status": "ok", "reset": True,
                    "m001_force_exit_min": FORCE_EXIT_MIN,
                    "m002_force_exit_min": m2.force_exit_min}
        mins = float(payload.get("minutes_from_open", 0))
        # Default: apply to both. `model` param ("model001"/"model002")
        # narrows it to one.
        model = payload.get("model")
        if model in (None, "model001"):
            _set_m001_force_exit_minute(mins)
        if model in (None, "model002"):
            m2.force_exit_min = mins
        return {"status": "ok", "force_exit_min": mins, "model": model or "both",
                "note": "watchdog ticks every 30s; expect EOD fire on next tick"}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/test_mode")
async def test_mode(payload: dict = None):
    """Toggle `test_mode` on both model schedulers. In test mode a model
    ignores its OWN strategy entry signals — only an operator
    `force_entry` opens a position — so scenario runs are deterministic.
    Body: {"enabled": true|false}."""
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    try:
        from project003.models.series_00.model001.scheduler import (
            get_scheduler as _get_m1,
        )
        from project003.models.series_00.model002.scheduler import (
            get_scheduler as _get_m2,
        )
        enabled = bool(payload.get("enabled", True))
        m1, m2 = _get_m1(), _get_m2()
        m1.test_mode = enabled
        m2.test_mode = enabled
        return {"status": "ok", "test_mode": enabled}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/config_knob")
async def config_knob(payload: dict = None):
    """Set a single attribute on `project003.config` at runtime.
    Test-only — gated by MH_TEST_HARNESS. Used by the cash-test rig
    to flip `OPTION_PICKER_MAX_PREMIUM_USD` without a redeploy.

    Body: {"key": "OPTION_PICKER_MAX_PREMIUM_USD", "value": 150.0}
    Pass `value: null` to clear the knob.
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    key = str(payload.get("key", "")).strip()
    if not key:
        return {"status": "error", "message": "missing 'key'"}
    # Whitelist — only knobs explicitly safe to flip at runtime.
    _ALLOWED = {"OPTION_PICKER_MAX_PREMIUM_USD"}
    if key not in _ALLOWED:
        return {"status": "error",
                "message": f"knob {key!r} not in test-rig whitelist "
                           f"{sorted(_ALLOWED)}"}
    try:
        import project003.config as _cfg
        setattr(_cfg, key, payload.get("value"))
        return {"status": "ok", "key": key,
                "value": getattr(_cfg, key)}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/set_scheduler_paper_mode")
async def set_scheduler_paper_mode(payload: dict = None):
    """Force a model's `paper_mode` instance attribute. Test-rig only.

    Body: {"model": "model001"|"model002"|"both", "paper_mode": bool}

    The normal mode swap (`/api/system/mode`) won't touch the schedulers
    if the system is already in the requested mode, leaving an
    inconsistent state when a prior `halt_all` force-flipped the
    schedulers. This endpoint is the surgical fix.
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    target = str(payload.get("model", "both"))
    want = bool(payload.get("paper_mode", False))
    out: dict = {}
    try:
        if target in ("model001", "both"):
            from project003.models.series_00.model001 import (
                get_scheduler as _get_m1,
            )
            _get_m1().paper_mode = want
            out["model001"] = want
        if target in ("model002", "both"):
            from project003.models.series_00.model002.scheduler import (
                get_scheduler as _get_m2,
            )
            _get_m2().paper_mode = want
            out["model002"] = want
        return {"status": "ok", "paper_mode": out}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/override_owner_policy")
async def override_owner_policy(payload: dict = None):
    """Temporarily re-register an allocator owner with new sizing.
    Test-rig only — gated by MH_TEST_HARNESS. Used to lift m001's
    default 30% want_pct so a single trade can deploy more of a small
    settled-cash pool.

    Body:
      owner:         "model001" | "model002"
      want_pct:      float in (0, 1]
      min_pct:       float in [0, 1] (default 0)
      contracts_cap: int (default 2000)
      min_contracts_floor: int (default 0)
      expected_daily_entries: int (default 1)
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    owner = str(payload.get("owner", "")).strip()
    if owner not in ("model001", "model002"):
        return {"status": "error",
                "message": f"unsupported owner: {owner!r}"}
    try:
        from project003.allocator import get_capital_allocator
        alloc = get_capital_allocator()
        want_pct = float(payload.get("want_pct", 0.30))
        min_pct = float(payload.get("min_pct", 0.0))
        contracts_cap = int(payload.get("contracts_cap", 2000))
        alloc.register_owner(
            owner,
            want_pct=want_pct, min_pct=min_pct,
            contracts_cap=contracts_cap,
            min_contracts_floor=int(payload.get("min_contracts_floor", 0)),
            expected_daily_entries=int(payload.get("expected_daily_entries", 1)),
            force=True,
        )
        # Also poke the scheduler's instance attrs. `base.submit_entry`
        # calls `self._sizing_overrides()` and passes those values as
        # OVERRIDES to `allocator.submit_entry`, which means the
        # scheduler's `want_pct` / `contracts_cap` win over the
        # registered policy. Without this, our policy change has no
        # observable effect.
        if owner == "model001":
            from project003.models.series_00.model001 import (
                get_scheduler as _get_m1,
            )
            sched = _get_m1()
        else:
            from project003.models.series_00.model002.scheduler import (
                get_scheduler as _get_m2,
            )
            sched = _get_m2()
        sched.want_pct = want_pct
        sched.min_pct = min_pct
        sched.contracts_cap = contracts_cap
        with alloc._lock:
            p = alloc._owners.get(owner)
            snap = {
                "owner": owner,
                "policy_want_pct": p.want_pct,
                "policy_min_pct": p.min_pct,
                "policy_contracts_cap": p.contracts_cap,
                "scheduler_want_pct": sched.want_pct,
                "scheduler_contracts_cap": sched.contracts_cap,
            }
        return {"status": "ok", "policy": snap}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/inject_model_signal")
async def inject_model_signal(payload: dict = None):
    """Cash-test rig: make m001 fire an entry signal AS IF its scoring
    logic emitted one. Bypasses the entry-window check, routes through
    the model's normal `submit_entry(operator=False)` pipeline so the
    option picker + cascade arm exactly as a real auto-signal would.

    Body:
      model:     "model001"  (default; only m001 supported today)
      direction: "long" | "short"  (default "long")
      live:      bool (default false) — required in cash mode
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    model = str(payload.get("model", "model001")).lower()
    direction = str(payload.get("direction", "long")).lower()
    allow_live = bool(payload.get("live", False))
    if direction not in ("long", "short"):
        return {"status": "error",
                "message": f"bad direction: {direction!r}"}
    try:
        if model == "model001":
            from project003.models.series_00.model001.scheduler import (
                get_scheduler as _get_m1,
            )
            return _get_m1().inject_test_signal(
                direction, allow_live=allow_live,
            )
        return {"status": "error",
                "message": f"unsupported model: {model!r} (m001 only)"}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/force_disconnect_ibkr")
async def force_disconnect_ibkr(payload: dict = None):
    """Force-disconnect the IB client to simulate a gateway drop.
    Auto-reconnect should recover within seconds."""
    err = _harness_disabled()
    if err:
        return err
    try:
        from project003.broker.services import _ib_call
        def _kill():
            from project003.broker.services import _get_ib_client
            ib = _get_ib_client()
            ib.disconnect()
            return True
        _ib_call(_kill, _timeout=5.0)
        return {"status": "ok",
                "note": "IB client disconnected — recovery via auto-reconnect"}
    except Exception as e:
        return {"status": "ok", "note": f"disconnect raised (likely benign): {e}"}


# ── Recovery actions: sell an orphan, full state reset ──────────────

@router.post("/sell_orphan")
async def sell_orphan(payload: dict = None):
    """Last-resort sell for an unowned IBKR option position. Routes
    through the SAME production exit path (`_ibkr_place_and_negotiate`).
    Bypasses the registry ownership check because by definition an
    orphan has no registered owner.

    Body: {"osi_symbol": "TSLA...", "confirm": true}
    """
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    osi = str(payload.get("osi_symbol") or "").strip()
    if not osi or not bool(payload.get("confirm", False)):
        return {"status": "error",
                "message": "need osi_symbol + confirm=true"}
    try:
        from project003.broker.services import _ib_call
        def _inner():
            from ib_insync import Option
            from project003.broker.services import (
                _get_ib_client, _ibkr_place_and_negotiate,
            )
            ib = _get_ib_client()
            target = None
            for p in ib.positions():
                if p.contract.symbol != "TSLA" or p.position == 0:
                    continue
                ls = (getattr(p.contract, "localSymbol", "") or "").replace(" ", "")
                if ls == osi:
                    target = p
                    break
            if target is None:
                return {"found": False}
            opt = Option(
                "TSLA",
                target.contract.lastTradeDateOrContractMonth,
                float(target.contract.strike), target.contract.right,
                "SMART", currency="USD",
            )
            c = ib.qualifyContracts(opt)[0]
            t = ib.reqMktData(c, "", False, False)
            ib.sleep(1.5)
            bid = float(t.bid) if t.bid and t.bid > 0 else 0.01
            ask = float(t.ask) if t.ask and t.ask > 0 else 0.10
            ib.cancelMktData(c)
            res = _ibkr_place_and_negotiate(
                osi, int(target.position), "SELL",
                ask, bid, True, None, "critical",
            )
            return {"found": True, "result": {
                "success": getattr(res, "success", False),
                "filled_qty": getattr(res, "filled_qty", 0),
                "filled_price": getattr(res, "filled_price", 0.0),
                "phase": getattr(res, "phase", ""),
                "latency_ms": getattr(res, "latency_ms", 0),
                "error": getattr(res, "error", None),
            }, "snap_bid": bid, "snap_ask": ask}
        out = _ib_call(_inner, _timeout=120.0)
        return {"status": "ok", **out}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/reset")
async def reset(payload: dict = None):
    """Force-reconcile state after a stuck scenario.

    Steps:
      1. reqGlobalCancel — every in-flight order dies
      2. Best-effort SELL of any TSLA option still on the IBKR book
      3. record_close for registry rows whose IBKR position is gone
         (refuses to clear rows IBKR still holds — that would create
         an inverse orphan)
      4. Reset both schedulers' internal state under their locks
      5. Abandon allocator claims for model001 + model002

    REFUSES unless `{"confirm": true}` is in the payload."""
    err = _harness_disabled()
    if err:
        return err
    payload = payload or {}
    if not bool(payload.get("confirm", False)):
        return {"status": "error",
                "message": "destructive — pass {\"confirm\": true}"}
    out: dict = {"steps": []}

    # 1. reqGlobalCancel
    try:
        from project003.broker.services import _ib_call
        def _gc():
            from project003.broker.services import _get_ib_client
            _get_ib_client().reqGlobalCancel()
        _ib_call(_gc)
        out["steps"].append({"step": "global_cancel", "status": "ok"})
    except Exception as e:
        out["steps"].append({"step": "global_cancel", "status": "error",
                             "error": str(e)})

    # 2. Force-sell anything still on the IBKR book
    try:
        from project003.broker.services import _ib_call
        def _flush():
            from ib_insync import Option, LimitOrder, MarketOrder
            from project003.broker.services import _get_ib_client, _place_option_order
            ib = _get_ib_client()
            ib.reqGlobalCancel()
            for _ in range(20):
                ib.sleep(0.5)
                still_pending = any(
                    t.orderStatus.status == "PendingCancel"
                    and t.contract.symbol == "TSLA"
                    for t in ib.trades()
                )
                if not still_pending:
                    break
            closed = []
            for pos in ib.positions():
                if pos.contract.symbol != "TSLA" or pos.position == 0:
                    continue
                opt = Option(
                    "TSLA",
                    pos.contract.lastTradeDateOrContractMonth,
                    float(pos.contract.strike), pos.contract.right,
                    "SMART", currency="USD",
                )
                c = ib.qualifyContracts(opt)[0]
                t = ib.reqMktData(c, "", False, False)
                ib.sleep(1.5)
                snap_bid = float(t.bid) if t.bid and t.bid > 0 else 0.0
                snap_ask = float(t.ask) if t.ask and t.ask > 0 else 0.0
                ib.cancelMktData(c)
                sell_lim = max(0.01, round(snap_bid, 2)) if snap_bid >= 0.01 else 0.01
                from project003.broker.option_orders import (
                    sell_to_close_limit, sell_to_close_market,
                )
                lim1 = sell_to_close_limit(int(pos.position), sell_lim)
                tr_lim = _place_option_order(ib, c, lim1)
                for _ in range(60):
                    ib.sleep(0.5)
                    if tr_lim.orderStatus.status in ("Filled", "Cancelled", "Inactive"):
                        break
                if tr_lim.orderStatus.filled and tr_lim.orderStatus.filled > 0:
                    closed.append({
                        "osi": getattr(opt, "localSymbol", ""),
                        "via": f"LMT@{sell_lim}",
                        "filled": tr_lim.orderStatus.filled,
                        "avg": tr_lim.orderStatus.avgFillPrice,
                        "bid": snap_bid, "ask": snap_ask,
                    })
                    continue
                try:
                    ib.cancelOrder(lim1)
                    ib.sleep(0.5)
                except Exception:
                    pass
                mk = sell_to_close_market(int(pos.position))
                tr2 = _place_option_order(ib, c, mk)
                for _ in range(60):
                    ib.sleep(0.5)
                    if tr2.orderStatus.status in ("Filled", "Cancelled", "Inactive"):
                        break
                if tr2.orderStatus.filled and tr2.orderStatus.filled > 0:
                    closed.append({
                        "osi": getattr(opt, "localSymbol", ""),
                        "via": "MKT",
                        "filled": tr2.orderStatus.filled,
                        "avg": tr2.orderStatus.avgFillPrice,
                        "bid": snap_bid, "ask": snap_ask,
                    })
                    continue
                try:
                    ib.cancelOrder(mk)
                    ib.sleep(0.5)
                except Exception:
                    pass
                lim2 = sell_to_close_limit(int(pos.position), 0.01, tif="GTC")
                _place_option_order(ib, c, lim2)
                closed.append({
                    "osi": getattr(opt, "localSymbol", ""),
                    "via": "LMT@0.01_GTC_left_on_book",
                    "filled": 0, "avg": 0.0,
                    "bid": snap_bid, "ask": snap_ask,
                    "note": f"LMT@{sell_lim} + MKT both failed; "
                            f"$0.01 GTC left on book.",
                })
            return closed
        flushed = _ib_call(_flush, _timeout=120.0)
        out["steps"].append({"step": "broker_flush", "status": "ok",
                             "closed": flushed})
    except Exception as e:
        out["steps"].append({"step": "broker_flush", "status": "error",
                             "error": str(e)})

    # 3. Clear registry — but only for rows IBKR no longer holds.
    try:
        from project003.positions import get_open_positions, record_close
        from project003.broker.services import get_all_broker_option_positions
        ibkr_now = get_all_broker_option_positions() or []
        ibkr_qty_by_osi = {
            p["osi_symbol"]: int(p.get("qty") or 0) for p in ibkr_now
        }
        cleared, retained = [], []
        for p in (get_open_positions() or []):
            broker = p["broker"]
            osi = p["osi_symbol"]
            ibkr_q = ibkr_qty_by_osi.get(osi, 0)
            if broker == "paper":
                record_close(broker=broker, osi_symbol=osi,
                             exit_price=float(p.get("avg_price") or 0.0))
                cleared.append({"osi": osi, "broker": broker})
                continue
            if ibkr_q != 0:
                retained.append({"osi": osi, "ibkr_qty": ibkr_q,
                                 "reason": "ibkr_still_holds_position"})
                continue
            record_close(broker=broker, osi_symbol=osi,
                         exit_price=float(p.get("avg_price") or 0.0))
            cleared.append({"osi": osi, "broker": broker})
        out["steps"].append({
            "step": "registry_clear",
            "status": "ok" if not retained else "partial",
            "cleared": cleared, "retained": retained,
        })
    except Exception as e:
        out["steps"].append({"step": "registry_clear", "status": "error",
                             "error": str(e)})

    # 4. Reset both schedulers
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        m2 = get_m2()
        with m2._lock:
            m2._position_active = False
            m2._active_trade_id = None
            m2._active_osi = None
            m2._active_direction = "long"
            m2._contracts = 0
            m2._entry_premium = 0.0
            m2._entry_epoch = 0.0
            m2._cascade = None
            m2._recorder = None
            m2._failed_exit_count = 0
            m2._stuck_exit_reason = ""
        out["steps"].append({"step": "m002_reset", "status": "ok"})
    except Exception as e:
        out["steps"].append({"step": "m002_reset", "status": "error",
                             "error": str(e)})

    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        m1 = get_m1()
        m1._position_active = False
        m1._active_trade_id = None
        m1._active_osi = None
        m1._contracts = 0
        m1._entry_price = 0.0
        out["steps"].append({"step": "m001_reset", "status": "ok"})
    except Exception as e:
        out["steps"].append({"step": "m001_reset", "status": "error",
                             "error": str(e)})

    # 5. Abandon allocator claims
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        for owner in ("model001", "model002"):
            try:
                a.abandon_claim(owner)
            except Exception:
                pass
        out["steps"].append({"step": "allocator_claims", "status": "ok"})
    except Exception as e:
        out["steps"].append({"step": "allocator_claims", "status": "error",
                             "error": str(e)})

    return out
