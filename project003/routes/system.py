"""System routes — high-level system control + status.

Owns:
  - GET  /api/system/status            UI top-bar health
  - GET  /api/system/snapshot          full multi-subsystem snapshot
  - POST /api/system/halt_all          flip kill switch ON
  - GET  /api/system/panic              current panic state (orphan auto-trip)
  - POST /api/system/panic/clear        operator-ack panic release
  - POST /api/system/close_all         force-close all positions
  - GET  /api/system/mode              current live/paper + swap state
  - POST /api/system/mode              kick paper↔live swap
  - POST /api/system/reconnect_gateway force-bounce IBKR gateway

Handlers import directly from `services/halt.py`, `services/mode_swap.py`,
`services/mode_state.py`, `services/issues.py` — no lazy `_app_attr`
indirection.
"""
from __future__ import annotations

import datetime
import os
import subprocess
import threading
import time
import traceback
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from project003.services.snapshots import _algo_effective_bp
from project003.services.halt import persist_halt_state
from project003.services.issues import (
    compute_active_issues,
    get_competing_session_for_status,
    get_prev_close_source,
)
from project003.services.mode_state import save_mode_state
from project003.services.mode_swap import (
    _swap_lock,
    _swap_state,
    is_mode_swap_in_progress,
    run_swap_script,
    start_mode_swap,
)

router = APIRouter(prefix="/api/system", tags=["system"])

ET = ZoneInfo("America/New_York")


@router.get("/status")
async def system_status():
    """Aggregate system health for the status page."""
    import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    import os, subprocess

    from project003.data import market_stream
    from project003.data.l2_stream import get_l2_stream

    now_et = _dt.datetime.now(_ZI("America/New_York"))
    now_ts = time.time()

    # Process / runtime
    try:
        proc_start = os.stat(f"/proc/{os.getpid()}").st_ctime
        uptime_s = now_ts - proc_start
    except Exception:
        uptime_s = 0

    # Market stream state
    raw = market_stream.get_state()
    l2_health = market_stream.get_l2_health()

    # IBKR gateway
    ibkr = get_l2_stream()
    ibkr_connected = bool(getattr(ibkr, "_connected", False))
    ibkr_read_only = bool(getattr(ibkr, "_read_only_mode", False))

    # TCP ping to the IBKR Gateway port that matches the current mode —
    # 4001 for live (cash), 4002 for paper. Hardcoded 4002 silently broke
    # the header "ms · ONLINE" pill in cash mode: the probe always failed,
    # the UI rendered "OFFLINE" even while the actual IBKR socket was up
    # on 4001 and trading was healthy.
    import socket as _socket
    from project003.data.l2_stream import IB_PORT_LIVE as _PL, IB_PORT_PAPER as _PP
    import project003.config as _cfg_ping
    _probe_port = _PL if bool(getattr(_cfg_ping, "IBKR_LIVE", False)) else _PP
    ping_ms = None
    try:
        _t = time.time()
        _s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        _s.settimeout(1.0)
        _s.connect(("127.0.0.1", _probe_port))
        _s.close()
        ping_ms = round((time.time() - _t) * 1000, 2)
    except Exception:
        ping_ms = None

    # Model001 state
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        m1 = get_m1()
        m1_engine = market_stream.get_model001_engine()
        try:
            from project003.allocator import get_capital_allocator
            _pool = round(float(get_capital_allocator().pool()), 2)
        except Exception:
            _pool = 0.0
        m1_state = {
            "session_started": bool(m1._session_started),
            "paper_mode": bool(m1._paper_mode),
            "entry_fired": bool(m1._entry_fired),
            "position_active": bool(m1._position_active),
            "active_osi": m1._active_osi,
            "paper_bp": _pool,
            "effective_bp": _algo_effective_bp(),
            "models_loaded": bool(m1_engine.models_loaded) if m1_engine else False,
            "ensemble": m1_engine.ensemble_state if m1_engine else {},
        }
    except Exception:
        m1_state = {"error": "unavailable"}

    # Option quote count (how many have live bid/ask)
    try:
        with market_stream._option_quotes_lock:
            total_opts = len(market_stream._option_quotes)
            live_opts = sum(
                1 for q in market_stream._option_quotes.values()
                if q.get("bid", 0) > 0 and q.get("ask", 0) > 0
            )
    except Exception:
        total_opts = 0
        live_opts = 0

    # Time to 9:30 / next entry window open
    minutes_to_open = None
    in_entry_window = False
    try:
        h, m = now_et.hour, now_et.minute
        mins_since_open = (h - 9) * 60 + (m - 30)
        # entry window 9:45 - 10:04
        in_entry_window = 15 <= mins_since_open < 34
        if mins_since_open < 0:
            minutes_to_open = -mins_since_open
        elif mins_since_open < 15:
            minutes_to_open = 15 - mins_since_open  # minutes until entry window opens
        else:
            minutes_to_open = None
    except Exception:
        pass

    return {
        # Runtime
        "time_et": now_et.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "weekday": now_et.strftime("%A"),
        "server_uptime_s": round(uptime_s, 0),
        "pid": os.getpid(),

        # IBKR
        "ibkr_connected": ibkr_connected,
        "ibkr_ping_ms": ping_ms,
        "ibkr_read_only": ibkr_read_only,
        # Competing-session signal — non-null when another IBKR client
        # (TWS desktop, IBKR Mobile, another API consumer) recently
        # logged in and either kicked our gateway off or forced read-only.
        "competing_session": get_competing_session_for_status(),

        # Data feeds
        "stock_stream_status": raw.get("stock_stream_status"),
        "option_stream_status": raw.get("option_stream_status"),
        "stream_status": raw.get("stream_status"),
        "last_tick_time": raw.get("last_tick"),
        "l2_updates_total": l2_health.get("l2_updates_total"),
        "l2_last_update_ago_s": l2_health.get("l2_last_update_ago_s"),
        "l2_healthy": l2_health.get("l2_healthy"),

        # Prices
        "tsla_mid": raw.get("tsla_mid"),
        "tsla_bid": raw.get("tsla_bid"),
        "tsla_ask": raw.get("tsla_ask"),
        "prev_close": raw.get("prev_close"),
        "prev_close_source": get_prev_close_source(),
        "gap_pct": raw.get("gap_pct"),

        # Option chain
        "expiration": raw.get("expiration"),
        "options_subscribed": total_opts,
        "options_live_quotes": live_opts,

        # Session / entry window
        "in_entry_window": in_entry_window,
        "minutes_to_entry_window": minutes_to_open,

        # Model001
        "model001": m1_state,
    }


@router.get("/snapshot")
async def system_full_snapshot():
    """Comprehensive system state for the /system page. One endpoint,
    one round trip. All fields are best-effort — exceptions are
    swallowed per subsystem so a degraded IBKR doesn't blank out the
    OMS panel or vice versa."""
    import os, time as _time, datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    _ET = _ZI("America/New_York")
    now = _dt.datetime.now(_ET)
    out: dict = {
        "timestamp_iso": now.isoformat(timespec="seconds"),
        "time_et": now.strftime("%H:%M:%S"),
        "date_et": now.date().isoformat(),
    }

    # Process metrics
    try:
        import resource
        ru = resource.getrusage(resource.RUSAGE_SELF)
        out["process"] = {
            "pid": os.getpid(),
            "cpu_user_s": round(ru.ru_utime, 2),
            "cpu_sys_s": round(ru.ru_stime, 2),
            "max_rss_kb": ru.ru_maxrss,
        }
    except Exception:
        out["process"] = {"error": "unavailable"}

    # System status (existing /api/system/status payload)
    try:
        out["streams"] = await system_status()  # type: ignore
    except Exception as e:
        out["streams"] = {"error": str(e)}

    # Mode
    try:
        # NB: actual endpoint handler is `get_system_mode`; previously
        # this called undefined `system_mode()` (F-STC-006).
        out["mode"] = await get_system_mode()  # type: ignore
    except Exception as e:
        out["mode"] = {"error": str(e)}

    # Allocator
    try:
        from project003.allocator import get_capital_allocator
        out["allocator"] = get_capital_allocator().status()
    except Exception as e:
        out["allocator"] = {"error": str(e)}

    # OMS — counts by state
    try:
        from project003.oms import get_oms
        oms = get_oms()
        active = oms.get_active_orders()
        from collections import Counter
        active_by_state = Counter(o.state.value for o in active)
        active_by_owner = Counter(o.owner for o in active)
        out["oms"] = {
            "active_total": len(active),
            "by_state": dict(active_by_state),
            "by_owner": dict(active_by_owner),
            "active_orders": [
                {
                    "order_id": o.order_id[:14],
                    "owner": o.owner,
                    "intent": o.intent.value,
                    "state": o.state.value,
                    "osi": o.osi_symbol,
                    "qty": o.qty,
                    "filled_qty": o.filled_qty,
                    "limit_price": o.limit_price,
                    "trade_id": o.trade_id,
                } for o in active[:20]
            ],
        }
    except Exception as e:
        out["oms"] = {"error": str(e)}

    # Models
    try:
        from project003.routes.model001 import model001_status as _m001_status
        m1 = await _m001_status()
        out["model001"] = {
            "position_active": m1.get("position_active") or m1.get("in_trade"),
            "entry_fired": m1.get("entry_fired"),
            "active_osi": m1.get("active_osi") or m1.get("osi"),
            "paper_mode": m1.get("paper_mode"),
            "session_started": m1.get("session_started"),
        }
    except Exception as e:
        out["model001"] = {"error": str(e)}

    try:
        from project003.routes.model002 import model002_status as _m002_status
        m2 = await _m002_status()
        out["model002"] = {
            "position_active": m2.get("position_active"),
            "enabled": m2.get("enabled"),
            "active_osi": m2.get("active_osi"),
            "paper_mode": m2.get("paper_mode"),
            "session_started": m2.get("session_started"),
        }
    except Exception as e:
        out["model002"] = {"error": str(e)}

    # Issues — routes/misc.py owns the endpoint now; call the helper
    # directly so we don't depend on the HTTP layer for this snapshot.
    try:
        out["issues"] = {"issues": compute_active_issues()}
    except Exception as e:
        out["issues"] = {"error": str(e)}

    # Positions registry
    try:
        from project003.positions import get_open_positions
        opens = get_open_positions() or []
        out["positions"] = {
            "open_count": len(opens),
            "by_owner": {
                o: len([p for p in opens if (p.get("owner") or "") == o])
                for o in set((p.get("owner") or "") for p in opens)
            },
        }
    except Exception as e:
        out["positions"] = {"error": str(e)}

    return out


@router.post("/halt_all")
async def system_halt_all():
    """Halt every model + every entry path immediately.

    Flips TRADING_HALTED=True (persisted to halt_state.json) and
    forces both schedulers into paper mode. Existing positions continue
    to be managed by their cascade trackers until close — this only
    blocks NEW entries. Use /api/system/close_all to flatten everything.
    """
    actions: list[str] = []
    # 1. Persistent halt flag (both models check this).
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        _m1cfg.TRADING_HALTED = True
        persist_halt_state(True)
        actions.append("TRADING_HALTED=True (persisted)")
    except Exception as e:
        actions.append(f"halt-flag failed: {e!r}")
    # 2. Force model001 into paper mode (defense in depth).
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        get_m1().paper_mode = True
        save_mode_state()
        actions.append("model001.paper_mode=True (persisted)")
    except Exception as e:
        actions.append(f"m001 paper-flip failed: {e!r}")
    # 3. Force model002 into paper mode + disabled.
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        m2 = get_m2()
        m2.paper_mode = True
        m2.enabled = False
        actions.append("model002.paper_mode=True, enabled=False (in-process)")
    except Exception as e:
        actions.append(f"m002 toggles failed: {e!r}")
    # 4. T1.5: cancel ALL working orders at IBKR. Without this, a halt
    # only blocks NEW entries — orders already in PendingSubmit/Working
    # at the broker keep going to fill, defeating the panic-button
    # contract the operator expects. `reqGlobalCancel` is IBKR's
    # cancel-everything RPC; it applies across all open orders on this
    # clientId. Failures are non-fatal (the alert below still fires)
    # but logged so an operator can manually cancel via TWS if needed.
    try:
        from project003.broker.services import _get_ib_client, _ib_call
        def _cancel_all():
            ib = _get_ib_client()
            if ib is None:
                return False
            ib.client.reqGlobalCancel()
            return True
        cancelled = _ib_call(_cancel_all, _timeout=8.0, _force=True)
        if cancelled:
            actions.append("reqGlobalCancel issued to IBKR")
        else:
            actions.append("reqGlobalCancel: no IB client; skipped")
    except Exception as e:
        actions.append(f"reqGlobalCancel failed: {e!r}")
    # 5. CRIT alert so the issues feed shows the halt.
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "CRIT", "system_halt_all",
            "Operator triggered system-wide halt via /api/system/halt_all",
            actions=actions,
        )
    except Exception:
        pass
    return {"status": "ok", "halted": True, "actions": actions}


@router.get("/panic")
async def system_panic_state():
    """Current panic state. `null` means no panic engaged. When engaged,
    returns the full panic record including incident log path so the
    sysadmin can pull the per-engagement JSON for review."""
    from project003.services.panic import get_panic_state
    return {"panic": get_panic_state()}


@router.post("/panic/clear")
async def system_panic_clear(request: Request):
    """Operator-acknowledged clear of the panic flag. Required body:
    `{"operator": "<name>", "note": "<what was fixed>"}`. DOES NOT clear
    TRADING_HALTED — operator must separately call /api/system/resume
    to re-enable trading. Two affirmations on purpose: panic implies a
    real fault that needs human review before trading resumes."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    operator = (payload or {}).get("operator", "").strip()
    note = (payload or {}).get("note", "").strip()
    if not operator:
        raise HTTPException(
            status_code=400,
            detail='operator required: {"operator": "<name>", "note": "..."}',
        )
    if not note:
        raise HTTPException(
            status_code=400,
            detail='note required (what was fixed?): '
                   '{"operator": "<name>", "note": "..."}',
        )
    from project003.services.panic import clear_panic
    result = clear_panic(operator=operator, note=note)
    return result


@router.post("/resume")
async def system_resume():
    """Clear the kill switch — counterpart to /halt_all.

    Flips TRADING_HALTED=False (persists to halt_state.json) and
    re-enables m002. Does NOT touch paper_mode (that's a separate
    decision; operator should set mode explicitly via /api/system/mode).
    """
    actions: list[str] = []
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        _m1cfg.TRADING_HALTED = False
        persist_halt_state(False)
        actions.append("TRADING_HALTED=False (persisted)")
    except Exception as e:
        actions.append(f"halt-flag clear failed: {e!r}")
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
        get_m2().enabled = True
        actions.append("model002.enabled=True")
    except Exception as e:
        actions.append(f"m002 re-enable failed: {e!r}")
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "INFO", "system_resume",
            "Operator cleared the kill switch via /api/system/resume",
            actions=actions,
        )
    except Exception:
        pass
    return {"status": "ok", "halted": False, "actions": actions}


@router.post("/close_all")
async def system_close_all():
    """Best-effort close of every open IBKR option position via the
    broker's execute_exit path. Read-only diagnostic that surfaces what
    would be closed, then attempts each. Designed for incident response.

    Note: this is NOT a transaction. Each position's exit is independent;
    a partial outcome is logged. Caller should poll /api/positions/orphans
    afterward to confirm flat state.
    """
    results: list[dict] = []
    try:
        from project003.positions import get_open_positions
        from project003.broker.services import execute_exit, _ib_call, _get_ib_client
        from project003.broker.account import _contract_to_osi
        # T1.5: check for in-flight exits via OMS BEFORE submitting any
        # new SELLs. Without this guard, close_all would race the
        # scheduler's own exit machinery and submit a 2nd SELL on the
        # same contract — IBKR Err 202.
        try:
            from project003.oms import get_oms, OrderIntent, OrderState
            _active_exits_by_osi: set[str] = set()
            for o in get_oms().get_active_orders():
                if o.intent in (OrderIntent.EXIT, OrderIntent.PARTIAL_CUT) and \
                   o.state not in (OrderState.FILLED, OrderState.REJECTED,
                                    OrderState.CANCELED):
                    _active_exits_by_osi.add(o.osi_symbol)
        except Exception:
            _active_exits_by_osi = set()

        # F-API-006 (2026-05-15 cash-test incident): close_all used to
        # read only the registry. When the phantom-row closer had
        # incorrectly cleared a registry row for a real position
        # (the 2026-05-15 orphan), close_all reported "closed: 0" and
        # the orphan was invisible to operator recovery. We now query
        # IBKR truth and UNION it with the registry. Any IBKR position
        # not in the registry gets closed too — that's an orphan, by
        # definition the most urgent thing to close.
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
                    "owner": "unknown",
                })
            return out
        try:
            ibkr_truth = _ib_call(_ibkr_truth, _timeout=8.0) or []
        except Exception as e:
            ibkr_truth = []
            results.append({
                "_warning": "ibkr_truth_query_failed",
                "detail": str(e),
                "note": "registry-only close fallback (may miss orphans)",
            })
        registry_rows = get_open_positions() or []
        # Union: registry rows take precedence (richer metadata including
        # owner). IBKR-only rows are surfaced as orphans.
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
                    # Owner must be a registered owner per validate_owner;
                    # `manual` is the operator-class catch-all for
                    # IBKR-only orphans (no registry row to look up the
                    # real owner). The whole point of close_all is to
                    # forcibly flatten these — refusing on owner
                    # validation defeats the purpose.
                    "owner": "manual",
                    "qty": int(r.get("qty", 0)),
                    "source": "ibkr_orphan",
                }
        opens = list(by_osi.values())
        if not opens:
            return {"status": "ok", "closed": 0, "positions": []}
        for p in opens:
            osi = p.get("osi_symbol")
            owner = p.get("owner", "manual")
            source = p.get("source", "registry")
            # T1.5: take abs(qty) — registry stores positive qty for our
            # long-only book, but defend against any signed-qty edge.
            # Skipping qty<=0 silently used to mask a real position.
            qty_raw = int(p.get("qty", 0) or 0)
            qty = abs(qty_raw)
            if not osi or qty <= 0:
                continue
            if osi in _active_exits_by_osi:
                # Scheduler is already exiting this OSI. Don't submit a
                # second SELL — let the live exit finish.
                results.append({
                    "osi_symbol": osi, "owner": owner, "qty": qty,
                    "source": source, "success": False,
                    "skipped": "exit_already_in_flight_via_oms",
                })
                continue
            # Pull live quote to compute a marketable limit.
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
                    exit_reason="system_close_all", owner=owner,
                )
                # T1.5: success must mean FULL close, not "any fill".
                # A partial fill leaves residual exposure; report that
                # truthfully so the caller knows to act again.
                filled_qty = sum(
                    int(getattr(f, "filled_qty", 0) or 0)
                    for f in (fills or [])
                    if getattr(f, "success", False)
                )
                ok = filled_qty >= qty
                results.append({
                    "osi_symbol": osi, "owner": owner, "qty": qty,
                    "source": source, "success": ok,
                    "filled_qty": filled_qty,
                    "remaining_qty": max(0, qty - filled_qty),
                    "fills": [{"qty": getattr(f, "filled_qty", 0),
                               "price": getattr(f, "filled_price", 0)}
                              for f in (fills or [])],
                })
            except Exception as e:
                results.append({
                    "osi_symbol": osi, "owner": owner, "qty": qty,
                    "source": source, "success": False, "error": str(e),
                })
    except Exception as e:
        return {"status": "error", "error": str(e)}
    closed = sum(1 for r in results if r.get("success"))
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "CRIT", "system_close_all",
            f"Operator triggered close-all: {closed}/{len(results)} succeeded",
            results=results,
        )
    except Exception:
        pass
    return {"status": "ok", "closed": closed, "attempted": len(results),
            "positions": results}


@router.get("/mode")
async def get_system_mode():
    """Current mode + the live/last swap state. UI polls this during a
    swap to show progress. Shape:
      {"live": true|false, "swap": {"status": ..., "target_mode": ...,
       "started_at": ..., "completed_at": ..., "error": ...}}
    """
    import project003.config as cfg
    with _swap_lock:
        snap = dict(_swap_state)
    return {
        "live": bool(getattr(cfg, "IBKR_LIVE", False)),
        "swap": snap,
    }


@router.post("/mode")
async def set_system_mode(request: Request):
    """Kick off an async paper↔live swap. Returns 202 with the target mode
    while the swap runs in the background. UI must poll GET /api/system/mode
    until `swap.status` returns to "idle" (or "failed").
    """
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    data = await request.json()
    live = bool(data.get("live", False))
    accepted, err, target = start_mode_swap(live)
    if not accepted:
        # 409 Conflict — refused (already in target, open positions, in-flight).
        raise HTTPException(status_code=409, detail=err)
    return JSONResponse(
        status_code=202,
        content={"accepted": True, "target_mode": target},
    )


@router.post("/reconnect_gateway")
async def reconnect_gateway(request: Request):
    """Force-bounce the IBKR Gateway docker container in its current mode.
    Used by the reauth banner's "Reconnect" button to recover from:
      - competing-session kicks (TWS Desktop / IBKR Mobile / other API
        client took priority)
      - read-only mode lockouts
      - stale 2FA states where the auto-relogin loop got stuck

    Mechanically: stops and restarts the `ibgateway` Docker container in
    its current TRADING_MODE. IBC will fire a fresh 2FA push to the phone
    on next login attempt. ~30–60s round trip.

    NOT a mode swap — same mode in, same mode out. Refuses if there's an
    open position (won't bounce out from under live exposure) or a swap
    is already in flight.
    """
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    import project003.config as _cfg

    try:
        from project003.positions import registry as _reg
        opens = _reg.get_open_positions() or []
    except Exception:
        opens = []
    if opens:
        raise HTTPException(
            status_code=409,
            detail=f"refused: {len(opens)} open position(s) — close before reconnecting",
        )
    if is_mode_swap_in_progress():
        raise HTTPException(
            status_code=409, detail="mode swap already in progress",
        )

    current_mode = "live" if bool(getattr(_cfg, "IBKR_LIVE", False)) else "paper"

    # Run the swap script in a worker thread (it takes 30–60s, we don't
    # want to block the request). The script's short-circuit ("already
    # in target") would return success without bouncing — we want to
    # always bounce — so we tear down explicitly first via docker stop.
    def _worker():
        import subprocess
        try:
            subprocess.run(
                ["sudo", "docker", "stop", "ibgateway"],
                capture_output=True, timeout=30,
            )
            subprocess.run(
                ["sudo", "docker", "rm", "ibgateway"],
                capture_output=True, timeout=10,
            )
        except Exception:
            traceback.print_exc()
        # Now run the normal swap path which (re)starts the container
        # with the right env vars + waits for the port.
        ok, err = run_swap_script(current_mode)
        try:
            from project003 import reliability as _rel
            if ok:
                _rel.alert("INFO", "reconnect",
                           f"gateway reconnected (mode={current_mode})")
                # Bounce the in-process IB connections so they pick up the
                # freshly-restarted container. _perform_mode_toggle is a
                # no-op when the mode hasn't changed, so we do the teardown
                # bits directly: drop the trading client + bounce L2 stream.
                try:
                    from project003.broker.services import (
                        disconnect_ib_client, clear_competing_session_state,
                    )
                    disconnect_ib_client()
                    clear_competing_session_state()
                except Exception:
                    traceback.print_exc()
                try:
                    from project003.data.l2_stream import (
                        shutdown_l2_stream, bootstrap_l2_stream,
                    )
                    shutdown_l2_stream()
                    bootstrap_l2_stream()
                except Exception:
                    traceback.print_exc()
            else:
                _rel.alert("CRIT", "reconnect",
                           f"gateway reconnect FAILED ({current_mode}): {err}")
        except Exception:
            pass

    threading.Thread(target=_worker, name="gw-reconnect", daemon=True).start()
    return JSONResponse(
        status_code=202,
        content={"accepted": True, "mode": current_mode},
    )
