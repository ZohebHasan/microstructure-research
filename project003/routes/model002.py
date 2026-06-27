"""Model002 routes — all /api/model002/* endpoints in one place.

Includes:
  - GET  /status                 scheduler snapshot for UI
  - POST /paper-mode             toggle paper vs live (re-inits allocator)
  - POST /enabled                kill switch for the model
  - POST /force-entry            operator-invoked entry (gated; verification caps)
  - POST /force-exit             async exit job (limit-chase + MKT fallback)
  - GET  /force-exit/status      poll for above

The exit drives the same pipeline a cascade exit uses
(`cascade.force_close` → `sched.submit_exit` → allocator → OMS →
broker). It can run 5-60s worst case (limit-chase + market-fallback),
so the POST returns immediately with a `job_id` to poll.
"""
from __future__ import annotations

import datetime
import math
import os
import threading
import time
import traceback
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from project003.services.formatters import pretty_option_name
from project003.services.mode_state import save_mode_state

router = APIRouter(prefix="/api/model002", tags=["model002"])

ET = ZoneInfo("America/New_York")


# Single-flight async job state. Only one force-exit in flight at a
# time — re-entering during a live exit would race the broker.
_exit_state: dict = {
    "status": "idle", "job_id": None, "result": None,
    "started_at": None, "finished_at": None,
}
_exit_lock = threading.Lock()


def _run_force_exit(job_id: str) -> None:
    """Synchronous worker that drives the exit through the same
    cascade.force_close → sched.submit_exit pipeline production uses.
    Records the final result in `_exit_state` for the status poll."""
    result: dict
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        sched = get_m2()
        with sched._lock:
            if not sched._position_active:
                result = {"status": "error",
                          "message": "no active m002 position"}
                return
            cascade = sched._cascade
            osi = sched._active_osi
            entry_premium = float(sched._entry_premium)
        if cascade is None:
            result = {"status": "error", "message": "no cascade tracker"}
            return
        cas_result = cascade.force_close("operator_force_exit",
                                         option_mid=entry_premium)
        if cas_result is None:
            result = {"status": "error", "message": "cascade refused to close"}
            return
        from project003.data import market_stream
        with market_stream._option_quotes_lock:
            q = market_stream._option_quotes.get(osi, {}) or {}
        bid = float(q.get("bid", 0) or 0)
        ask = float(q.get("ask", 0) or 0)
        sched.submit_exit(cas_result, bid, ask)
        result = {
            "status": "ok",
            "osi_symbol": osi,
            "bid": bid, "ask": ask,
            "cascade_result": cas_result,
        }
    except Exception as e:
        traceback.print_exc()
        result = {"status": "error", "message": str(e)}
    finally:
        with _exit_lock:
            _exit_state["status"] = "done"
            _exit_state["result"] = result
            _exit_state["finished_at"] = time.time()


@router.post("/force-exit")
async def force_exit(payload: dict = None):
    """Operator-invoked force-exit for the active m002 position.

    Returns immediately with a `job_id` (status="accepted"). The
    exit runs in a worker thread and may take 5-60s depending on
    liquidity. Poll `/api/model002/force-exit/status` for completion.

    Body:
      synchronous: bool (default false) — if true, blocks until done.
        Reserved for legacy callers; not recommended."""
    payload = payload or {}
    with _exit_lock:
        if _exit_state.get("status") == "running":
            return {"status": "error",
                    "message": f"exit already in flight: {_exit_state.get('job_id')}"}
        job_id = f"m2exit_{int(time.time() * 1000)}"
        _exit_state["status"] = "running"
        _exit_state["job_id"] = job_id
        _exit_state["result"] = None
        _exit_state["started_at"] = time.time()
        _exit_state["finished_at"] = None
    if bool(payload.get("synchronous", False)):
        _run_force_exit(job_id)
        with _exit_lock:
            return {"status": "ok", "job_id": job_id, **dict(_exit_state)}
    threading.Thread(target=_run_force_exit, args=(job_id,),
                     daemon=True, name=f"m002-exit-{job_id}").start()
    return {"status": "accepted", "job_id": job_id,
            "note": "poll /api/model002/force-exit/status for completion"}


@router.get("/force-exit/status")
async def force_exit_status():
    """Poll the most recent m002 force-exit job."""
    with _exit_lock:
        return dict(_exit_state)


@router.get("/shadow/summary")
async def shadow_summary():
    """m002 shadow-tracker summary — paper trades every m002 signal
    using real bid/ask, NO capital constraint. Built to measure true
    OOS WR/PnL over 30+ days without the T+1 settled-cash throttle."""
    from project003.services.m002_shadow import get_summary
    return get_summary()


@router.get("/shadow/trades")
async def shadow_trades(limit: int = 50):
    """Recent shadow trades, most recent first."""
    from project003.services.m002_shadow import get_recent_trades
    return {"trades": get_recent_trades(limit=limit)}


# ─────────────────────────────────────────────────────────────────
# Endpoints moved from app.py: status, paper-mode, enabled, force-entry
# ─────────────────────────────────────────────────────────────────

@router.get("/status")
async def model002_status():
    """Snapshot of the model002 scheduler — drives the /model002 page."""
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        from project003.broker.trade_logger import get_trade_log_db
        sched = get_m2()
        db = get_trade_log_db()

        today_iso = datetime.datetime.now(ET).strftime("%Y-%m-%d")
        try:
            summary = db.get_model_summary("model002", date_iso=today_iso)
        except Exception:
            summary = {}
        try:
            recent = db.get_trades("model002", limit=10, status="closed")
        except Exception:
            recent = []

        import math

        def _sanitize(obj):
            if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
                return 0
            if isinstance(obj, dict):
                return {k: _sanitize(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_sanitize(v) for v in obj]
            return obj

        # Live mid for the active position (if any) so the page can show
        # mark-to-market P&L without polling another endpoint.
        position = None
        if sched._position_active and sched._active_osi:
            current_mid = 0.0
            try:
                from project003.data import market_stream
                with market_stream._option_quotes_lock:
                    oq = market_stream._option_quotes.get(sched._active_osi, {})
                current_mid = (oq.get("bid", 0) + oq.get("ask", 0)) / 2.0
            except Exception:
                pass
            entry_p = sched._entry_premium or 0
            pnl_pct = ((current_mid - entry_p) / entry_p * 100) if entry_p > 0 else 0
            pnl_dollar = (current_mid - entry_p) * sched._contracts * 100 if entry_p > 0 else 0
            elapsed = (time.time() - sched._entry_epoch) if sched._entry_epoch else 0
            cascade_state = "idle"
            target1_armed = False
            peak_pct = 0.0
            if sched._cascade is not None:
                target1_armed = sched._cascade._target1_armed
                peak_pct = sched._cascade._peak_opt_pct
                cascade_state = "trail_armed" if target1_armed else "pre_target1"
            position = {
                "symbol": sched._active_osi,
                "option_pretty": pretty_option_name(sched._active_osi),
                "direction": sched._active_direction,
                "contracts": sched._contracts,
                "entry_price": entry_p,
                "current_mid": round(current_mid, 4),
                "pnl": round(pnl_dollar, 2),
                "pnl_pct": round(pnl_pct, 2),
                "peak_pct": round(peak_pct, 2),
                "cascade_state": cascade_state,
                "target1_armed": target1_armed,
                "elapsed_seconds": round(elapsed, 0),
            }

        # Scale-reminder: once bankroll crosses the strike-distribution
        # threshold, surface a UI banner suggesting the operator look at
        # spreading orders across 2-3 strikes instead of single-strike ATM.
        # Operator action only — logic is not auto-enabled.
        from project003.models.series_00.model002.constants import (
            STRIKE_DISTRIBUTION_REMINDER_USD,
        )
        try:
            from project003.allocator import get_capital_allocator
            pool = float(get_capital_allocator().pool())
        except Exception:
            pool = 0.0
        strike_distribution_reminder = pool >= STRIKE_DISTRIBUTION_REMINDER_USD

        return _sanitize({
            **sched.status_dict(),
            "position": position,
            "summary": summary,
            "recent_trades": recent,
            "strike_distribution_reminder": strike_distribution_reminder,
            "strike_distribution_threshold_usd": float(STRIKE_DISTRIBUTION_REMINDER_USD),
        })
    except Exception as e:
        traceback.print_exc()
        return {"error": str(e)}


@router.post("/paper-mode")
async def model002_set_paper_mode(payload: dict):
    """Toggle model002 paper-mode flag. payload = {'paper_mode': bool}.

    paper_mode=True  → internal simulation only (no IBKR call)
    paper_mode=False → real broker orders against the live cash account

    Also re-initializes the CapitalAllocator into the right mode.
    Today's incident: m002 scheduler said "LIVE" while the allocator
    was still in paper mode from boot → the trade looked real to the
    operator and the audit log, but the allocator faked the fill with
    no actual broker call → state mismatch led to the orphan-creator
    path. Toggling must sync both sides atomically.

    REFUSES the toggle if a position is active in either model — the
    transition is unsafe mid-trade. Operator should close first."""
    from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
    from project003.models.series_00.model001 import get_scheduler as get_m1
    from project003.allocator import get_capital_allocator
    sched = get_m2()
    want = bool(payload.get("paper_mode", True))
    # Refuse mid-trade
    try:
        if getattr(get_m1(), "_position_active", False):
            return {"status": "error",
                    "message": "m001 has an active position — close first"}
    except Exception:
        pass
    if getattr(sched, "_position_active", False):
        return {"status": "error",
                "message": "m002 has an active position — close first"}
    sched.paper_mode = want
    # Re-init allocator so its paper_mode follows. "Live wins" — same
    # rule as boot (see _apply_mode_state).
    try:
        alloc = get_capital_allocator()
        # Live wins: if either model wants live, allocator goes live.
        m1_paper = bool(getattr(get_m1(), "_paper_mode", True))
        alloc_paper = want and m1_paper
        alloc.initialize(paper_mode=alloc_paper)
        print(f"[ALLOCATOR] re-initialized paper_mode={alloc_paper} "
              f"via m002 paper-mode toggle")
    except Exception:
        traceback.print_exc()
    print(f"[MODEL002] paper_mode set to {want} via API")
    save_mode_state()
    return {"paper_mode": sched.paper_mode,
            "allocator_paper_mode": get_capital_allocator().paper_mode}


@router.post("/enabled")
async def model002_set_enabled(payload: dict):
    """Master kill-switch for model002. payload = {'enabled': bool}.

    enabled=False stops scoring AND blocks new entries. Existing
    positions continue to be managed by the cascade tracker until close,
    so a kill mid-trade doesn't strand the trade — same pattern model001
    uses for its halt button. F-API-007: persists to mode_state.json
    (under key `m002_enabled`) so restarts honour the operator's choice."""
    from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
    sched = get_m2()
    want = bool(payload.get("enabled", True))
    sched.enabled = want
    print(f"[MODEL002] enabled set to {want} via API")
    save_mode_state()
    return {"enabled": sched.enabled}


@router.post("/force-entry")
async def model002_force_entry(payload: dict = None):
    """Operator-invoked force-entry on model 002.

    Same shape as m001's force-entry: bypasses the score threshold and
    fires a trade through the SAME `submit_entry` pipeline production
    score-driven entries take. Used for end-to-end verification.

    Body:
      direction:   "long" | "short"     (default "long")
      live:        bool                 (default false; live=true is
                                          the only gate against accidental
                                          real-money entry — set carefully)
      osi_symbol:  str (optional)       — pin entry to a specific contract
      bid:         float (optional)     — required if osi_symbol set
      ask:         float (optional)     — required if osi_symbol set

    When osi_symbol/bid/ask are supplied, the option picker is bypassed.
    The rest of the pipeline (allocator → OMS → broker → registry →
    cascade) runs identically.
    """
    try:
        import os as _os
        import time as _time
        payload = payload or {}
        direction = str(payload.get("direction", "long")).lower()
        allow_live = bool(payload.get("live", False))
        override_osi = payload.get("osi_symbol")
        override_bid = payload.get("bid")
        override_ask = payload.get("ask")
        contracts_override = payload.get("contracts")
        if contracts_override is not None:
            try:
                contracts_override = int(contracts_override)
                if contracts_override <= 0:
                    raise ValueError
            except Exception:
                return {"status": "error",
                        "message": "bad contracts (must be positive int)"}
        # Harness bypass: only honored when the operator-controlled env
        # var MH_TEST_HARNESS=1 is set AND the payload explicitly says
        # `harness=true`. Both gates required so accidental traffic
        # cannot bypass the halt.
        harness_flag = bool(payload.get("harness", False))
        bypass_halt = (
            harness_flag and _os.getenv("MH_TEST_HARNESS") == "1"
        )
        if direction not in ("long", "short"):
            return {"status": "error", "message": f"bad direction: {direction!r}"}
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        sched = get_m2()
        if not sched._enabled:
            return {"status": "error", "message": "model002 is disabled"}
        if not sched._session_started:
            return {"status": "error", "message": "model002 session not started"}
        # `force_entry` runs the SAME `submit_entry` pipeline as a
        # score-driven entry (allocator → OMS → broker → cascade arm)
        # and does its own paper/live + already-active guards.
        return sched.force_entry(
            direction, allow_live=allow_live, bypass_halt=bypass_halt,
            override_osi=override_osi, override_bid=override_bid,
            override_ask=override_ask,
            contracts_override=contracts_override,
        )
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}
