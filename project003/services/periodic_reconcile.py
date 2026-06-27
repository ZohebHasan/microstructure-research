"""Periodic reconciliation worker.

Every 30 seconds, compares:
  - IBKR's real position list  (broker truth)
  - Our position registry      (what we think we own)
  - Scheduler internal state   (m001 + m002 active flags)
  - Allocator claims           (capital held against open positions)

If ANY of them disagree for more than `DRIFT_TOLERANCE_S`, fire a CRIT
alert. The pattern caught today's orphan WAS the same kind of drift —
we just didn't have a single watcher comparing all five views.

This is a passive watcher: it does NOT mutate state. It only surfaces
divergence so an operator (or future auto-recovery code) can act.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

# How often the loop wakes up.
# F50 fix (2026-05-14 audit): dropped from 30s to 10s. The old
# `tolerance_ticks = max(1, int(12 // 30))` math evaluated to 1, then
# the alert fired at `ticks == tolerance_ticks + 1 == 2` → 60s, not
# the documented 12s. At a 10s tick the grace is one tick and the
# alert fires at the 2nd consecutive divergent tick = ~20s, much
# closer to intent.
TICK_INTERVAL_S = 10.0
# How long a divergence must persist before we alert. Some intra-tick
# windows ARE expected (between buy fill and registry write, etc.).
DRIFT_TOLERANCE_S = 12.0

_stop = threading.Event()
_thread: threading.Thread | None = None
_state: dict = {
    "last_tick_epoch": 0.0,
    "last_clean_epoch": 0.0,
    "last_divergence": None,  # dict if currently divergent, None if clean
    "consecutive_divergent_ticks": 0,
}
_state_lock = threading.Lock()


def _check_once() -> dict:
    """Single pass: snapshot all sources + return divergence record
    (or {"ok": True} if clean). Never raises — exceptions bubble up
    as "query_failed" entries the operator can see."""
    try:
        from project003.broker.services import get_all_broker_option_positions
        from project003.positions import get_open_positions
        from project003.allocator import get_capital_allocator
        from project003.models.series_00.model001 import get_scheduler as get_m1
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m2
    except Exception as e:
        return {"ok": False, "reason": "imports_failed", "detail": str(e)}

    try:
        ibkr_positions = get_all_broker_option_positions() or []
    except Exception as e:
        return {"ok": False, "reason": "ibkr_query_failed", "detail": str(e)}
    ibkr_qty_by_osi: dict[str, int] = {}
    for p in ibkr_positions:
        if (p.get("qty") or 0) != 0:
            ibkr_qty_by_osi[p["osi_symbol"]] = int(p["qty"])

    try:
        registry = get_open_positions() or []
    except Exception as e:
        return {"ok": False, "reason": "registry_query_failed", "detail": str(e)}
    registry_qty_by_osi: dict[str, int] = {}
    for r in registry:
        if r.get("broker") != "ibkr":
            continue
        registry_qty_by_osi[r["osi_symbol"]] = int(r.get("qty") or 0)

    try:
        m1 = get_m1()
        m1_active = bool(getattr(m1, "_position_active", False))
        m1_osi = getattr(m1, "_active_osi", None)
        m1_contracts = int(getattr(m1, "_contracts", 0) or 0)
    except Exception as e:
        return {"ok": False, "reason": "m001_query_failed", "detail": str(e)}

    try:
        m2 = get_m2()
        m2_active = bool(getattr(m2, "_position_active", False))
        m2_osi = getattr(m2, "_active_osi", None)
        m2_contracts = int(getattr(m2, "_contracts", 0) or 0)
    except Exception as e:
        return {"ok": False, "reason": "m002_query_failed", "detail": str(e)}

    try:
        alloc = get_capital_allocator()
        claim_owners = set(alloc._claims.keys())
    except Exception as e:
        return {"ok": False, "reason": "allocator_query_failed", "detail": str(e)}

    # ── Divergence checks ──
    divergences: list[dict] = []

    # 1. IBKR vs registry: every osi qty must match
    all_osis = set(ibkr_qty_by_osi) | set(registry_qty_by_osi)
    for osi in all_osis:
        i = ibkr_qty_by_osi.get(osi, 0)
        r = registry_qty_by_osi.get(osi, 0)
        if i != r:
            divergences.append({
                "kind": "ibkr_vs_registry",
                "osi": osi, "ibkr_qty": i, "registry_qty": r,
            })

    # 2. Scheduler active flag vs IBKR
    if m1_active and m1_osi and ibkr_qty_by_osi.get(m1_osi, 0) == 0:
        divergences.append({
            "kind": "m001_active_but_ibkr_flat",
            "osi": m1_osi, "scheduler_contracts": m1_contracts,
        })
    if m2_active and m2_osi and ibkr_qty_by_osi.get(m2_osi, 0) == 0:
        divergences.append({
            "kind": "m002_active_but_ibkr_flat",
            "osi": m2_osi, "scheduler_contracts": m2_contracts,
        })

    # 3. Allocator claim without scheduler active
    if "model001" in claim_owners and not m1_active:
        divergences.append({"kind": "m001_claim_but_inactive"})
    if "model002" in claim_owners and not m2_active:
        divergences.append({"kind": "m002_claim_but_inactive"})

    if not divergences:
        return {"ok": True}
    return {
        "ok": False, "reason": "divergence",
        "divergences": divergences,
        "snapshot": {
            "ibkr_qty_by_osi": ibkr_qty_by_osi,
            "registry_qty_by_osi": registry_qty_by_osi,
            "m001": {"active": m1_active, "osi": m1_osi, "contracts": m1_contracts},
            "m002": {"active": m2_active, "osi": m2_osi, "contracts": m2_contracts},
            "claim_owners": sorted(claim_owners),
        },
    }


def _loop() -> None:
    """Watcher thread body. Tick every TICK_INTERVAL_S, alert after
    DRIFT_TOLERANCE_S of persistent divergence."""
    while not _stop.wait(TICK_INTERVAL_S):
        try:
            now = time.time()
            result = _check_once()
            with _state_lock:
                _state["last_tick_epoch"] = now
            if result.get("ok"):
                with _state_lock:
                    was_divergent = _state["consecutive_divergent_ticks"] > 0
                    _state["last_clean_epoch"] = now
                    _state["last_divergence"] = None
                    _state["consecutive_divergent_ticks"] = 0
                # Emit a `reconverged` INFO so the issues page can clear
                # the divergence banner. (This is the sole alert source
                # for divergence now — the per-fill DivergenceMonitor
                # was retired 2026-05-15 to consolidate alert paths.)
                if was_divergent:
                    try:
                        from project003 import reliability as _rel
                        _rel.alert(
                            "INFO", "periodic_reconcile_divergence",
                            "reconverged — IBKR / registry / scheduler / "
                            "allocator views agree again",
                        )
                    except Exception:
                        log.exception("reconverged alert raised")
                    log.info("RECONCILE reconverged after divergence")
                continue
            # Divergent. Track for tolerance window.
            with _state_lock:
                _state["last_divergence"] = result
                _state["consecutive_divergent_ticks"] += 1
                ticks = _state["consecutive_divergent_ticks"]
            # F50: tolerance math now correct. At a 10s tick with a 12s
            # tolerance, ceil(12/10)=2 tolerance ticks; alert fires on
            # the tick AFTER tolerance is exceeded.
            import math as _math
            tolerance_ticks = max(1, _math.ceil(DRIFT_TOLERANCE_S / TICK_INTERVAL_S))
            if ticks == tolerance_ticks + 1 or (ticks > 1 and ticks % 30 == 0):
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", "periodic_reconcile_divergence",
                        f"state divergence persisted for "
                        f"{ticks * TICK_INTERVAL_S:.0f}s. Details: "
                        f"{result.get('divergences')}",
                        divergences=result.get("divergences"),
                        snapshot=result.get("snapshot"),
                    )
                except Exception:
                    log.exception("alert raised")
                log.error("RECONCILE DIVERGENCE persisted %.0fs: %s",
                          ticks * TICK_INTERVAL_S, result.get("divergences"))
        except Exception:
            log.exception("reconcile tick raised; continuing")


def start() -> None:
    """Start the watcher thread if not already running."""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True,
                               name="periodic-reconcile")
    _thread.start()
    log.info("periodic_reconcile watcher started (tick=%ss tolerance=%ss)",
             TICK_INTERVAL_S, DRIFT_TOLERANCE_S)


def stop() -> None:
    """Stop the watcher (for tests / shutdown)."""
    _stop.set()


def snapshot() -> dict:
    """Read-only watcher state for /api/reliability/reconcile endpoint."""
    with _state_lock:
        return dict(_state)
