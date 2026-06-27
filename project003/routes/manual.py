"""Manual desk routes — all /api/manual/* endpoints.

  - GET  /api/manual/status                 manual scheduler snapshot
  - POST /api/manual/paper-mode             toggle paper vs cash (re-inits allocator)
  - POST /api/manual/enabled                kill switch
  - POST /api/manual/force-entry            operator-invoked entry (long/short)
  - POST /api/manual/force-exit             async exit job
  - GET  /api/manual/force-exit/status      poll for above

The exit drives the same pipeline used by model schedulers
(`base.submit_exit` → allocator → OMS → broker). It can run 5-60s worst
case (limit-chase + market fallback), so the POST returns immediately
with a `job_id` to poll.
"""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from typing import Optional

from fastapi import APIRouter

from project003.services.mode_state import save_mode_state

router = APIRouter(prefix="/api/manual", tags=["manual"])


# Single-flight async exit state. Only one exit in flight at a time —
# re-entering during a live exit would race the broker.
_exit_state: dict = {
    "status": "idle", "job_id": None, "result": None,
    "started_at": None, "finished_at": None,
}
_exit_lock = threading.Lock()


@router.get("/status")
def manual_status():
    """Scheduler snapshot for the UI."""
    from project003.models.manual import get_scheduler
    return get_scheduler().status_dict()


@router.post("/force-entry")
def force_entry(payload: dict):
    """Operator-invoked entry. Body: `{"direction": "long"|"short"}`."""
    direction = (payload.get("direction") or "long").lower()
    if direction not in ("long", "short"):
        return {"status": "error",
                "message": f"bad direction: {direction!r}"}

    from project003.models.manual import get_scheduler
    sched = get_scheduler()

    if sched.position_active:
        return {"status": "blocked", "reason": "position already active"}

    try:
        ok = sched.submit_entry(direction, operator=True)
        if not ok:
            return {"status": "blocked",
                    "reason": sched._last_entry_refusal or "entry_refused"}
        return {"status": "ok", "direction": direction}
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/force-exit")
def force_exit():
    """Operator-invoked exit. Async — returns job_id to poll."""
    from project003.models.manual import get_scheduler
    sched = get_scheduler()
    if not sched.position_active:
        return {"status": "blocked", "reason": "no active position"}

    job_id = str(uuid.uuid4())
    with _exit_lock:
        if _exit_state["status"] == "running":
            return {"status": "blocked",
                    "reason": "exit already in flight",
                    "job_id": _exit_state["job_id"]}
        _exit_state.update({
            "status": "running",
            "job_id": job_id,
            "result": None,
            "started_at": time.time(),
            "finished_at": None,
        })

    threading.Thread(target=_run_force_exit, args=(job_id,),
                     daemon=True).start()
    return {"status": "started", "job_id": job_id}


@router.get("/force-exit/status")
def force_exit_status():
    with _exit_lock:
        return dict(_exit_state)


def _run_force_exit(job_id: str) -> None:
    """Synchronous worker — drives the operator exit through
    `sched.submit_exit`, the same path the EOD watchdog uses."""
    try:
        from project003.models.manual import get_scheduler
        sched = get_scheduler()
        with sched._lock:
            if not sched._position_active:
                result = {"status": "error",
                          "message": "no active manual position"}
                osi = None
                entry_premium = 0.0
            else:
                osi = sched._active_osi
                entry_premium = float(sched._entry_price)
                result = None

        if result is None:
            from project003.data import market_stream
            try:
                with market_stream._option_quotes_lock:
                    q = market_stream._option_quotes.get(osi, {}) or {}
            except Exception:
                q = {}
            bid = float(q.get("bid", 0) or 0)
            ask = float(q.get("ask", 0) or 0)
            option_mid = ((bid + ask) / 2.0
                          if (bid > 0 and ask > 0) else entry_premium)
            exit_result = {
                "exit_reason": "operator_force_exit",
                "exit_price": option_mid,
            }
            ok = sched.submit_exit(exit_result, bid, ask)
            result = {
                "status": "ok" if ok else "error",
                "osi_symbol": osi,
                "bid": bid, "ask": ask,
                "exit_result": exit_result,
            }
    except Exception as e:
        traceback.print_exc()
        result = {"status": "error", "message": str(e)}

    with _exit_lock:
        if _exit_state.get("job_id") == job_id:
            _exit_state["status"] = "done"
            _exit_state["result"] = result
            _exit_state["finished_at"] = time.time()


@router.post("/paper-mode")
def paper_mode(payload: dict):
    """Toggle paper vs cash mode."""
    paper = bool(payload.get("paper", True))
    from project003.models.manual import get_scheduler
    sched = get_scheduler()
    sched.paper_mode = paper
    # Persist mode-state so a restart picks the right gateway port.
    save_mode_state(paper_mode=paper, manual_live=not paper)
    # Re-init the allocator so capital is fetched from the right account.
    try:
        from project003.allocator import get_capital_allocator
        get_capital_allocator().initialize(paper_mode=paper)
    except Exception:
        traceback.print_exc()
    return {"status": "ok", "paper_mode": paper}


@router.post("/enabled")
def set_enabled(payload: dict):
    """Kill switch for the manual desk."""
    enabled = bool(payload.get("enabled", True))
    from project003.models.manual import get_scheduler
    sched = get_scheduler()
    sched.enabled = enabled
    return {"status": "ok", "enabled": enabled}
