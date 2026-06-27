import asyncio
import atexit
import fcntl
import json
import os
from pathlib import Path
import threading
import traceback

import uvicorn
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from zoneinfo import ZoneInfo

app = FastAPI(title="Mostafa Hasan")
# F6 fix (2026-05-14 audit): anchor static + template dirs to the
# package root so a cwd shift (systemd unit without WorkingDirectory=,
# cron, manual `cd /`) doesn't 404 every asset / fail every render.
_PKG_ROOT = Path(__file__).resolve().parent
app.mount("/static", StaticFiles(directory=str(_PKG_ROOT / "ui" / "static")),
          name="static")
templates = Jinja2Templates(directory=str(_PKG_ROOT / "ui" / "templates"))

from project003 import auth as _auth
app.add_middleware(_auth.AuthMiddleware)

# ── Modular router mounts ──
# As we carve app.py into focused route modules, mount them here. The
# AuthMiddleware (added above) wraps every route mounted on `app`,
# including these routers — so harness/admin endpoints stay behind the
# same session-cookie gate as the legacy routes.
from project003.test_harness.api import router as _test_harness_router
from project003.routes.health import router as _routes_health_router
from project003.routes.positions import router as _routes_positions_router
from project003.routes.admin import router as _routes_admin_router
from project003.routes.dataset import router as _routes_dataset_router
from project003.routes.debug import router as _routes_debug_router
from project003.routes.pnl import router as _routes_pnl_router
from project003.routes.accounting import router as _routes_accounting_router
from project003.routes.trades import router as _routes_trades_router
from project003.routes.model_generic import router as _routes_model_generic_router
from project003.routes.reliability import router as _routes_reliability_router
from project003.routes.pages import router as _routes_pages_router
from project003.routes.misc import router as _routes_misc_router
from project003.routes.diagnostics import router as _routes_diagnostics_router
from project003.routes.system import router as _routes_system_router
from project003.routes.auth_api import router as _routes_auth_router
from project003.routes.manual import router as _routes_manual_router
app.include_router(_test_harness_router)
app.include_router(_routes_health_router)
app.include_router(_routes_positions_router)
app.include_router(_routes_admin_router)
app.include_router(_routes_dataset_router)
app.include_router(_routes_debug_router)
app.include_router(_routes_pnl_router)
app.include_router(_routes_accounting_router)
app.include_router(_routes_trades_router)
app.include_router(_routes_model_generic_router)
app.include_router(_routes_reliability_router)
app.include_router(_routes_pages_router)
app.include_router(_routes_misc_router)
app.include_router(_routes_diagnostics_router)
app.include_router(_routes_system_router)
app.include_router(_routes_manual_router)

# Manual-only deployment (2026-05-31): m001 + m002 + m011 routers are
# NOT mounted. Their code stays in the tree so tests still pass, but the
# user-facing surface is the manual desk only. To re-enable any model,
# restore its `include_router` line above and uncomment its boot block
# below in @app.on_event("startup").
app.include_router(_routes_auth_router)


# F-UI-005: Content-Security-Policy. Limits where scripts/styles/connect
# can load from. Allows `'self'` + the lightweight-charts CDN (unpkg)
# pinned with SRI not enforced (the audit recommends vendoring; until
# then we at least scope to that origin). 'unsafe-inline' on style and
# script is regrettable but the codebase relies on a few inline blocks
# (Jinja-rendered <style> in templates) — tighter CSP needs a vendoring
# pass first.
@app.middleware("http")
async def _csp_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self' wss: ws:; "
        "frame-ancestors 'none';",
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response

_APP_LOCK_FD = None
_APP_LOCK_PATH = Path("project003/runtime/app.lock")
ET = ZoneInfo("America/New_York")

# ── Position state ─────────────────────────────────────────


# ── Broker-native stop managers (per active trade) ──────────────────────
# One manager instance per (active trade_id) — owner-tagged. Each manager
# holds its own IBKR StopOrder and ratchets it up to follow the Python-
# side trail floor. When the stop fires, the registered fill callback
# routes through bookkeeping (registry decrement, daily-P&L update,
# trade_log close row, journal finalize). On Python-side exit, mgr.cancel()
# is called so the broker doesn't fire after we've already closed.

# ── Pending orders tracking (visible to UI via SSE) ──────
# Key: local "{trade_id}_{broker}_{direction}" or broker-native order id.





























from project003.lifecycle.state import (
    reconcile_stop_event as _reconcile_stop_event,
)

# Precalculated exit splits — IBKR only.
# Built once at entry time, keyed by tranche name ("A","B","C","D") and
# by arbitrary contract counts for forced exits.
# Each value: {"ibkr": int}



# ── UI settings pushed from browser ────────────────────────












def _acquire_single_instance_lock():
    global _APP_LOCK_FD
    _APP_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = open(_APP_LOCK_PATH, "a+")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fd.seek(0)
        holder = fd.read().strip() or "unknown"
        fd.close()
        raise RuntimeError(f"Another project003 app instance is already running (pid {holder})")

    fd.seek(0)
    fd.truncate()
    fd.write(str(os.getpid()))
    fd.flush()
    _APP_LOCK_FD = fd
    atexit.register(_release_single_instance_lock)


def _release_single_instance_lock():
    global _APP_LOCK_FD
    if _APP_LOCK_FD is None:
        return
    try:
        _APP_LOCK_FD.seek(0)
        _APP_LOCK_FD.truncate()
        fcntl.flock(_APP_LOCK_FD.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        _APP_LOCK_FD.close()
    except Exception:
        pass
    _APP_LOCK_FD = None


# ── Startup: launch market stream ──────────────────────────
@app.on_event("startup")
def startup():
    from project003.data import market_stream
    from project003 import reliability
    from project003 import ws as _ws
    reliability.boot_banner()

    # Restore durable kill-switch state. The flag is in-process at runtime
    # but the JSON file is the source of truth across restarts. See
    # F-API-002. Runs BEFORE the model schedulers start so a halted system
    # boots halted.
    _load_persisted_halt_state()

    # Restore persistent panic state — once engaged (e.g. orphan
    # position), the system stays locked across restarts until operator
    # explicitly clears via POST /api/system/panic/clear. Boots BEFORE
    # schedulers so a panicked system never enters trading.
    try:
        from project003.services.panic import load_persisted_panic_state
        load_persisted_panic_state()
    except Exception:
        traceback.print_exc()

    # m002 shadow tracker — isolated paper-tracker that logs EVERY m002
    # signal (including ones the real allocator refuses for insufficient
    # settled cash) so we can measure true OOS WR/PnL over the next month.
    # Boot AFTER market_stream + state load so option_callback registration
    # has the cache ready.
    try:
        from project003.services.m002_shadow import start as start_shadow
        start_shadow()
    except Exception:
        traceback.print_exc()

    # Start the Order Verifier watchdog. Independent of every model —
    # it watches every order the system places and cancels hung
    # PendingSubmit orders. The drift reconciler was deleted
    # 2026-05-15; IBKR↔registry divergence is detected by
    # `services/periodic_reconcile.py` (single alert source).
    try:
        from project003.order_verifier import start_watchdog as _start_ov
        _start_ov()
        print("[STARTUP] Order Verifier watchdog started")
    except Exception:
        traceback.print_exc()

    # Bind the WS event bus to the running event loop. Sync IBKR callback
    # threads use call_soon_threadsafe(loop, ...) to hop here, so the loop
    # reference must be set before the first IBKR tick arrives.
    _ws.bus.bind_loop(asyncio.get_event_loop())
    asyncio.create_task(_ws.heartbeat_loop(5.0))
    # Producers must register AFTER market_stream.start() runs (below)
    # because they hook into market_stream's callback registries. Defer.
    # Run idempotent schema migrations BEFORE any DB writes.
    try:
        from project003.db_migrations import run_migrations
        from pathlib import Path
        runtime_dir = Path(__file__).parent / "runtime"
        run_migrations(runtime_dir)
    except Exception as e:
        print(f"[STARTUP] Schema migration failed: {e}")
    # Initialise the position registry (CREATE TABLE IF NOT EXISTS). Must run
    # before market_stream.start() because the registry is consulted by the
    # broker layer on every entry/exit fill.
    try:
        from project003.positions import init_db as _positions_init
        _positions_init()
        print("[STARTUP] Position registry initialised")
    except Exception as e:
        print(f"[STARTUP] Position registry init failed: {e}")
    # Verify model weight checksums against the stored manifest.
    try:
        from pathlib import Path as _P
        weights_dir = _P(__file__).parent / "models" / "model001" / "weights"
        weight_files = [
            weights_dir / "day_classifier.xgb",
            weights_dir / "book_direction.xgb",
        ]
        weight_files = [p for p in weight_files if p.exists()]
        if weight_files:
            summary = reliability.verify_weights(*weight_files)
            print(f"[STARTUP] weights: {summary}")
    except Exception as e:
        print(f"[STARTUP] weight verification failed: {e}")
    _load_pending_orders()
    _reconcile_stop_event.clear()

    # Set cfg.IBKR_LIVE from persisted mode BEFORE market_stream.start().
    # The L2 stream's port (4001 live / 4002 paper) is resolved from this flag,
    # so loading it after the stream starts causes the first connect attempt to
    # hit the wrong port — the stream then sits for ~30s with status=failed
    # before its reconnect loop picks the right port. During that gap, the
    # bootstrap worker times out waiting for live ticks and falls back to
    # Yahoo's prev_close (e.g. $411.79), causing options to be subscribed
    # around a stale strike range.
    try:
        if _MODE_STATE_FILE.exists():
            _mode_data = json.loads(_MODE_STATE_FILE.read_text())
            import project003.config as _cfg_early
            # F5 fix: default to PAPER-SAFE — matches the bash boot
            # script and the new config.py default.
            _cfg_early.IBKR_LIVE = bool(_mode_data.get("manual_live", False))
    except Exception:
        pass

    # Paper-mode daily reset. Runs BEFORE _load_persisted_modes()
    # because _load_persisted_modes triggers allocator.initialize(),
    # which reconstructs claims from the position registry — if yesterday's
    # stale rows are still there, the allocator would adopt them as
    # in-process claims. The reset is paper-mode-only (live mode is a
    # no-op), and it defers (WARN alert) if the system isn't flat.
    try:
        from project003.services import paper_daily_reset as _pdr
        result = _pdr.maybe_reset()
        if result.get("status") not in ("skipped",):
            print(f"[STARTUP] paper_daily_reset: {result}")
    except Exception as e:
        print(f"[STARTUP] paper_daily_reset failed: {e}")

    # F7 fix (2026-05-14 audit): load ALL persisted toggles (m001 + m002
    # paper_mode, m002 enabled) BEFORE market_stream.start(), since
    # start() spawns the m002 scheduler. Previously _load_persisted_modes
    # ran ~36 lines later, so m002 ticks could fire with default
    # paper_mode before the persisted value was applied.
    _load_persisted_modes()

    # T1.5 fix (2026-05-15): belt-and-suspenders allocator init.
    # _load_persisted_modes already calls allocator.initialize() — but
    # only if mode_state.json exists AND the entire try-block succeeds.
    # On a fresh install or any silent failure in there, the allocator
    # would stay at _pool=3000 default and `_reconstruct_claims_from_registry`
    # would never run, risking double-allocation after a restart with
    # an open registry row. initialize() is idempotent (clears claims
    # then re-reads from the registry), so a second call here is safe.
    try:
        from project003.allocator import get_capital_allocator as _get_alloc
        import project003.config as _cfg_alloc
        _alloc = _get_alloc()
        _paper = not bool(getattr(_cfg_alloc, "IBKR_LIVE", False))
        _alloc.initialize(paper_mode=_paper)
        print(f"[STARTUP] allocator initialized (paper={_paper}, "
              f"pool=${_alloc.pool():,.2f})")
    except Exception as e:
        print(f"[STARTUP] allocator init failed (non-fatal): {e}")

    market_stream.start()
    # Wire WS producers now that the market_stream callback registries
    # exist. Tick producers (quote, option_quote) register here; periodic
    # producers (account, regime, etc.) start their 4Hz loop on the main
    # event loop.
    try:
        from project003 import ws_producers as _ws_producers
        _ws_producers.start()
    except Exception as e:
        print(f"[STARTUP] ws_producers failed: {e}")
    print("[STARTUP] Attempting position recovery...")
    from project003.lifecycle.reconcile import _maybe_recover_position_state
    recovered = _maybe_recover_position_state(force=True)
    print(f"[STARTUP] _maybe_recover_position_state returned: {recovered}")
    if not recovered:
        # No active manual journal entry. Run a passive orphan scan: any IBKR
        # position not in the registry gets logged for operator review.
        # No auto-claim — that's how today's "manual hijacks the algo's trade"
        # bug happened.
        print("[STARTUP] Scanning for unowned broker positions...")
        _scan_for_orphans()
    with _state_lock:
        print(f"[STARTUP] Position state after recovery: active={position['active']}, "
              f"symbol={position.get('option_symbol')}, "
              f"contracts_a={position['contracts_broker']}")
    # _reconciliation_worker already imported at module scope.
    threading.Thread(target=_reconciliation_worker, daemon=True).start()

    # Watchdog: alarms if reconcile loop stalls. Reconcile worker calls
    # reliability.reconcile_watchdog.tick() each iteration.
    try:
        reliability.reconcile_watchdog.start()
    except Exception:
        pass

    # F7: _load_persisted_modes() already ran before market_stream.start()
    # above. Keep this hook only for re-invocation paths (mode swap,
    # operator-triggered reload) — idempotent.

    # Periodic reconciliation watcher — fires CRIT alerts on any
    # cross-state divergence ({IBKR, registry, schedulers, allocator}).
    # Cheap (one IBKR scan + memory reads per 30s); the alert it would
    # have raised today's orphan within ~45s.
    try:
        from project003.services.periodic_reconcile import start as _rec_start
        _rec_start()
        print("[STARTUP] periodic_reconcile watcher started")
    except Exception as e:
        print(f"[STARTUP] periodic_reconcile failed to start: {e}")

    # Start L2 stream (IBKR)
    try:
        from project003.data.l2_stream import get_l2_stream
        l2 = get_l2_stream()
        l2.start()
        print(f"[STARTUP] L2 stream started (status: {l2.status})")
    except Exception as e:
        print(f"[STARTUP] L2 stream failed to start: {e}")

    # Manual-only deployment (2026-05-31): m001 + m002 + m011 startup
    # blocks are disabled. The manual desk is the only operator surface.
    # To re-enable a model, restore its boot block here and its router
    # mount above. Code lives in project003/models/series_*/, untouched.

    # Start manual desk scheduler (operator-only — no auto-signals).
    try:
        from project003.models.manual import get_scheduler as get_manual_scheduler
        m_sched = get_manual_scheduler()
        m_sched.start()
        print(f"[STARTUP] manual scheduler started (paper={m_sched.paper_mode})")
    except Exception as e:
        print(f"[STARTUP] manual scheduler failed to start: {e}")


@app.on_event("shutdown")
def shutdown():
    from project003.data import market_stream
    _reconcile_stop_event.set()
    # F52 (M12) fix (2026-05-14 audit): stop the periodic_reconcile
    # watcher early so it isn't mid-IBKR-query while the IB client is
    # being torn down (which generates spurious ibkr_query_failed
    # alerts on the way out).
    try:
        from project003.services.periodic_reconcile import stop as _rec_stop
        _rec_stop()
    except Exception:
        pass
    # Manual-only deployment: only the manual scheduler needs stopping.
    try:
        from project003.models.manual import get_scheduler as get_manual_scheduler
        get_manual_scheduler().stop()
    except Exception:
        pass
    market_stream.stop()
    # F-DB-006: checkpoint every SQLite WAL into the main db before the
    # process dies. Without this, `-wal` files accumulate and a SIGKILL
    # leaves stale WAL pages for the next boot to replay. Each DB is
    # opened briefly outside the per-thread connection cache so this
    # works even if the threadlocal connections were never used.
    try:
        import sqlite3 as _sqlite3
        # F6 fix: anchor to project root, not cwd. A systemd unit
        # without WorkingDirectory= would otherwise glob nothing and
        # skip every WAL checkpoint silently.
        from project003 import state_paths as _sp
        runtime = _sp._RUNTIME
        for db in runtime.glob("*.db"):
            try:
                with _sqlite3.connect(str(db), timeout=2.0) as c:
                    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass
    except Exception:
        traceback.print_exc()


# MANUAL_HARD_CAP_FRACTION — defined and consumed in manual/execution.py.
# M12 fix (2026-05-13 audit): the dead duplicate that lived here was
# removed to prevent drift when an operator tunes the cap.








































































# _ENTRY_INFLIGHT_TIMEOUT — defined and consumed in manual/execution.py.
# M12 fix: removed the dead duplicate that lived here.






# Display formatters moved to services/formatters.py.
# Internal call sites in app.py still reference the underscored names,
# so re-export them here. Route modules should import from the new
# location directly.
# _live_option_quote, formatters → consumers import directly from
# project003.services.formatters (no app re-export needed since
# Phase 11 untangle).
















































# _scan_for_orphans moved to services/orphan_scanner.py. Other
# orphan-scanner internals (_orphan_scan_state, _orphan_first_seen,
# _ORPHAN_GRACE_S) are accessed directly by consumers in
# manual/execution.py — no need to re-export here.
from project003.services.orphan_scanner import scan_for_orphans as _scan_for_orphans







# ── Broker stop manager wiring ──────────────────────────────────────────

















# ── Algo broker stop wiring ────────────────────────────────────────────

















# ── Routes ─────────────────────────────────────────────────

# GET / → extracted


# GET /login → extracted


# POST /login → extracted


# GET /login/2fa → extracted


# POST /login/2fa → extracted


# POST /logout → extracted


def _client_ip(request: Request) -> str:
    """Trust X-Forwarded-For from nginx (single hop, set by our config)."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


_MOBILE_UA_RE = __import__("re").compile(
    r"iPhone|iPod|Android.*Mobile|BlackBerry|IEMobile|Opera Mini",
    __import__("re").IGNORECASE,
)


def _is_mobile(request: Request) -> bool:
    return bool(_MOBILE_UA_RE.search(request.headers.get("user-agent", "")))


# /dashboard and /m routes removed — manual desk dismantled.
# /model001 is the only page route now (plus /log, /status, /issues).


# /healthz + /readyz extracted to project003/routes/health.py


# GET /log → extracted


# GET /model001 → extracted


# GET /model002 → extracted


# GET /status → extracted


# GET /dashboard → extracted


# GET /accounting → extracted


# GET /attribution → extracted


# GET /system → extracted


# GET /risk → extracted


# /api/positions/* extracted to project003/routes/positions.py


# GET /api/system/status → extracted


# GET /api/model001/status → extracted


# GET /api/model002/status → extracted


# POST /api/model002/paper-mode → extracted


# POST /api/model002/enabled → extracted


# GET /api/system/snapshot → extracted


# GET /api/allocator/status → extracted


# POST /api/model001/force-entry → extracted


# ─────────────────────────────────────────────────────────────────
# Test-harness HTTP layer extracted to project003/test_harness/api.py.
# It owns: /api/test_harness/{run,status,log,scenarios,state,reset,
#         inject_mid,eod_override,force_disconnect_ibkr,sell_orphan}.
# Mounted via `app.include_router(...)` near the bottom of this file.
# ─────────────────────────────────────────────────────────────────



# GET /api/order_audit → extracted



# POST /api/model002/force-entry → extracted


# POST /api/model001/force-exit → extracted


# GET /api/model001/cascade-debug → extracted


# GET /api/model001/cascade → extracted


# POST /api/model001/inject-capital → extracted


# GET /api/model001/injections → extracted


# POST /api/model001/secondary/start → extracted


# GET /api/model001/secondary/state → extracted


# POST /api/model001/secondary/stop → extracted


# /api/dataset/{flush,status} extracted to project003/routes/dataset.py

# Halt-state persistence — services/halt.py is the canonical home.
# Only `_load_persisted_halt_state` is referenced from app.py (the
# startup hook on line ~245); the rest is imported directly where used.
from project003.services.halt import (
    load_persisted_halt_state as _load_persisted_halt_state,
)

# Manual-desk state lives in project003/lifecycle/state.py. app.py only
# needs `_state_lock` (startup recovery prints state under the lock)
# and `position` (the live dict the startup banner reports on).
# Everything else is imported directly where used.
from project003.lifecycle.state import (
    state_lock as _state_lock,
    position,
)
# Pending-orders state machine — consumers in manual/execution.py
# and routes/manual.py import directly. app.py only needs the load
# step at startup.
from project003.lifecycle.pending_orders import (
    load as _load_pending_orders,
)

# Manual-desk helpers — every consumer (manual/execution.py,
# routes/manual.py, services/sse_event.py) imports directly from
# project003.lifecycle.position now. No re-export needed here after the
# Phase 11 untangle.

# Trade session builders live in `manual/trade_sessions.py`; SSE event
# builder lives in `services/sse_event.py`. Every consumer (routes/
# trades, routes/misc, websocket producer) imports directly. No
# re-export needed.

# Manual desk execution — every consumer (routes/*, services/*) imports
# directly from `project003.lifecycle.execution`. app.py only needs the
# reconcile worker that gets passed to `threading.Thread(target=...)`
# in the startup hook below.
from project003.lifecycle.reconcile import _reconciliation_worker






# Issues + status helpers live in services/issues.py — every consumer
# (routes/misc, routes/system, ws_producers) imports directly.


# GET /api/model001/halt → extracted


# ── System-wide panic buttons (F-API-022) ─────────────────────────
# Operator-facing emergency endpoints. Designed for the case where
# something is wrong and you don't want to spelunk through 14 individual
# model toggles.

# POST /api/system/halt_all → extracted


# POST /api/system/close_all → extracted


# POST /api/model001/halt → extracted


# POST /api/model001/cascade → extracted


# GET /api/speed-audit → extracted


# GET /api/execution-test → extracted


# GET /api/deep-check → extracted


# POST /api/settings → extracted












# `_manual_disabled_reason()` removed — manual is fully dismantled, no
# callers remain.




# GET /api/stream → extracted


# GET /api/ws/stats → extracted


# WebSocket /ws moved to routes/websocket.py
from project003.routes.websocket import register as _register_ws_routes
_register_ws_routes(app)


# Manual desk dismantled — /api/entry is no longer a registered route.
# The implementation below is preserved as dead code for archive purposes;
# the @app.post decorator is intentionally absent so FastAPI doesn't
# register a path. To revive: re-add `@app.post("/api/entry")` here.


# Manual desk dismantled — /api/exit no longer registered. Model 001 has
# its own exit path under /api/model001/.




# Manual desk dismantled — /api/manual-override no longer registered.


# Pending-sell subsystem fully removed (2026-05-15): /api/pending-sell/execute,
# /api/tranche-sell, and /api/position are gone with routes/manual.py.


# ── Mode persistence + swap helpers ──
# Restored: these were accidentally extracted with the accounting/trade
# endpoint by an over-aggressive extraction pass. They support the
# /api/system/mode and /api/algo/paper-mode endpoints + boot-time mode
# restoration. Will move to services/mode_state.py in a follow-up pass.

# ─────────────────────────────────────────────────────────────────
# Mode persistence + paper↔live swap machinery moved to
# services/mode_state.py and services/mode_swap.py.
# Re-exports preserved here for internal app.py callers.
# ─────────────────────────────────────────────────────────────────
# Mode-state + mode-swap helpers — app.py only needs the two symbols
# referenced from the startup hook above. Every other consumer
# (routes/system, routes/model002, routes/algo) imports directly.
from project003.services.mode_state import (
    MODE_STATE_FILE as _MODE_STATE_FILE,
    load_persisted_modes as _load_persisted_modes,
)

# /api/manual/mode endpoints removed — the UI uses /api/system/mode for
# the paper ↔ cash toggle (system-wide, not manual-specific).




# GET /api/alerts → extracted


# ── Issues page ────────────────────────────────────────────────────────
# `_issue_first_seen` tracks when each issue id was first detected, so the
# /issues page can show "open for X minutes" rather than just "right now"
# on every poll. Entries get dropped the first time `compute_active_issues`
# fails to re-emit them — that's how an issue auto-resolves.




# GET /api/issues → extracted


# GET /issues → extracted


# ── Unified system mode (paper / cash) ──────────────────────────
# IBKR Gateway can only be in ONE mode at a time. Manual + every algo
# share this single flag. Setting it flips:
#   cfg.IBKR_LIVE                            (manual side)
#   model001 scheduler.paper_mode            (algo side)
# Plus invalidates the IB client so the next reconnect picks the right port.

# GET /api/system/mode → extracted


# POST /api/system/reconnect_gateway → extracted


# POST /api/system/mode → extracted





if __name__ == "__main__":
    _acquire_single_instance_lock()
    try:
        uvicorn.run("project003.app:app", host="0.0.0.0", port=8003, reload=False,
                    timeout_graceful_shutdown=5)
    finally:
        _release_single_instance_lock()
