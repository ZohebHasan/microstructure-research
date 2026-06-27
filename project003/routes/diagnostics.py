"""Diagnostic endpoints — read-only deep introspection.

Used to verify broker latency + execution behavior + connection
health without firing a real trade. Each endpoint goes through the
same broker layer production uses, but does not place orders that
fill (uses far-from-market limit prices that auto-cancel).
"""
from __future__ import annotations

import traceback

from fastapi import APIRouter

router = APIRouter(tags=["diagnostics"])


@router.get("/api/speed-audit")
async def speed_audit():
    """Run speed audit on live IBKR feeds."""
    import threading, time, statistics
    result = {}

    def _run():
        try:
            from project003.data.l2_stream import get_l2_stream
            from project003.data import market_stream as ms
            l2 = get_l2_stream()
            if not l2._connected:
                result["error"] = "L2 not connected"
                return

            # L1: measure via market_stream state changes
            with ms._lock:
                snap_bid = ms.state.get("tsla_bid")
                snap_ask = ms.state.get("tsla_ask")
            count = 0
            start = time.perf_counter()
            while time.perf_counter() - start < 3.0:
                time.sleep(0.005)
                with ms._lock:
                    b = ms.state.get("tsla_bid")
                    a = ms.state.get("tsla_ask")
                if (b, a) != (snap_bid, snap_ask):
                    count += 1
                    snap_bid, snap_ask = b, a
            result["l1_ticks_3s"] = count
            result["l1_rate"] = round(count / 3.0, 1)
            result["tsla_bid"] = snap_bid
            result["tsla_ask"] = snap_ask

            # L2: measure via book snapshot changes
            snap = l2._book.last_update
            count = 0
            start = time.perf_counter()
            while time.perf_counter() - start < 3.0:
                time.sleep(0.005)
                if l2._book.last_update != snap:
                    count += 1
                    snap = l2._book.last_update
            result["l2_updates_3s"] = count
            result["l2_rate"] = round(count / 3.0, 1)
            book = l2._book.snapshot()
            result["l2_bid_levels"] = book.get("bid_levels", 0)
            result["l2_ask_levels"] = book.get("ask_levels", 0)

            # Tick-by-tick: measure via trade callback counter
            vol_before = l2._session_volume
            time.sleep(3)
            vol_after = l2._session_volume
            result["tbt_trades_3s"] = vol_after - vol_before
            result["tbt_rate"] = round((vol_after - vol_before) / 3.0, 1)

            # OPRA: measure option quote changes
            with ms._option_quotes_lock:
                snap = dict(ms._option_quotes)
            changes = 0
            start = time.perf_counter()
            while time.perf_counter() - start < 3.0:
                time.sleep(0.01)
                with ms._option_quotes_lock:
                    cur = dict(ms._option_quotes)
                for k in cur:
                    if cur[k] != snap.get(k):
                        changes += 1
                snap = cur
            result["opra_changes_3s"] = changes
            result["opra_rate"] = round(changes / 3.0, 1)
            result["opra_contracts"] = len(l2._option_contracts)
            with ms._option_quotes_lock:
                result["opra_live"] = sum(1 for v in ms._option_quotes.values() if v.get("bid", 0) > 0)

            # Network ping
            import subprocess
            ping = subprocess.run(["ping", "-c", "5", "-q", "ndc1.ibllc.com"],
                                  capture_output=True, text=True, timeout=10)
            for line in ping.stdout.split("\n"):
                if "avg" in line:
                    parts = line.split("=")[-1].split("/")
                    result["ping_min_ms"] = float(parts[0])
                    result["ping_avg_ms"] = float(parts[1])
                    result["ping_max_ms"] = float(parts[2])

            # Data mode
            with ms._lock:
                result["stock_stream"] = ms.state.get("stock_stream_status")
                result["option_stream"] = ms.state.get("option_stream_status")
                result["last_tick"] = ms.state.get("last_tick")

            result["method"] = "reqMktData+reqMktDepth+reqTickByTickData (direct TCP)"
        except Exception as e:
            import traceback
            result["error"] = str(e)
            traceback.print_exc()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=30)
    return result


@router.get("/api/execution-test")
async def execution_test():
    """Latency probe — fires a real 1-contract BUY then SELL on a TSLA option
    and measures the round-trip. Useful in paper to verify IBKR is live.

    REFUSED in live mode: the probe places orders directly via the IB client
    bypassing the registry, ownership, and long-only safety guards. Allowing
    it on a real account would create an untracked position the rest of the
    system can't reconcile against.
    """
    import project003.config as _cfg
    if getattr(_cfg, "IBKR_LIVE", False):
        return {
            "error": "refused",
            "reason": "execution-test is paper-only — bypasses position registry guards",
        }
    from project003.data.l2_stream import get_l2_stream
    return get_l2_stream().request_execution_test()


@router.get("/api/deep-check")
async def deep_check():
    """Full reliability + speed check — runs on IB thread.

    Off-loaded to a worker thread so the blocking queue.get() does not
    starve the FastAPI event loop while the IB thread runs the test
    (which may take 10–25 seconds).

    REFUSED in live mode for the same reason as /api/execution-test:
    fires real BUY/SELL/cancel sequences directly via the IB client,
    bypassing the position-registry guards. Paper-only.
    """
    import project003.config as _cfg
    if getattr(_cfg, "IBKR_LIVE", False):
        return {
            "error": "refused",
            "reason": "deep-check is paper-only — bypasses position registry guards",
        }
    import asyncio
    from project003.data.l2_stream import get_l2_stream
    return await asyncio.to_thread(get_l2_stream().request_deep_check)


@router.get("/api/diagnostics/modules")
async def modules_inventory():
    """Inventory of the modularization split — confirms each post-split
    module is import-resolvable and reports its file path.

    Added during the Phase 2–6 modularity pass so operators can verify
    a deploy actually picked up the new module layout. If any of the
    entries report `loaded=false`, the deploy didn't ship a file or an
    import is broken.
    """
    import importlib
    targets = [
        # Phase 2 — allocator
        "project003.allocator.types",
        "project003.allocator.sizing",
        "project003.allocator.owners",
        "project003.allocator.executor",
        "project003.allocator.coordinator",
        # Phase 3 — broker
        "project003.broker.circuit_breaker",
        "project003.broker.ib_client",
        "project003.broker.ib_call",
        "project003.broker.contracts",
        "project003.broker.account",
        "project003.broker.pricing",
        "project003.broker.negotiation",
        "project003.broker.orders",
        "project003.broker.option_orders",
        # Phase 4 — schedulers
        "project003.models.series_00.model001.constants",
        "project003.models.series_00.model002.constants",
        "project003.models.series_00.model002.xgb_scorer",
        "project003.models.series_00.model002.cascade_exit",
        # Phase 5 — data
        "project003.data.book",
        "project003.data.osi",
        # Phase 6 — manual
        "project003.lifecycle.helpers",
        # M9 fix (2026-05-13 audit): without these in the diagnostics
        # list, a deploy missing one of them would still report
        # "modules ok" — and only fail at first request.
        "project003.models.base",
        "project003.services.reconcile",
        "project003.services.sse_event",
        "project003.services.orphan_scanner",
        "project003.services.halt",
        "project003.services.mode_state",
        "project003.services.mode_swap",
        "project003.services.issues",
        "project003.services.formatters",
        "project003.services.periodic_reconcile",
        "project003.lifecycle.execution",
        "project003.lifecycle.jobs",
        "project003.lifecycle.reconcile",
        "project003.lifecycle.broker_stops",
        "project003.services.snapshots",
        "project003.lifecycle.position",
        "project003.lifecycle.state",
        "project003.lifecycle.pending_orders",
        "project003.lifecycle.trade_sessions",
        "project003.ws_producers",
    ]
    out = []
    for name in targets:
        try:
            mod = importlib.import_module(name)
            out.append({
                "name": name,
                "loaded": True,
                "file": getattr(mod, "__file__", None),
            })
        except Exception as e:
            out.append({
                "name": name,
                "loaded": False,
                "error": f"{type(e).__name__}: {e}",
            })
    return {
        "modules": out,
        "loaded_count": sum(1 for m in out if m["loaded"]),
        "expected_count": len(targets),
    }
