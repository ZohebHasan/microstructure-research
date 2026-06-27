"""Paper ↔ Live mode swap orchestrator.

The IBKR Gateway can only run in one mode at a time. Switching mode
requires:
  1. Stopping the docker IBC container
  2. Bringing up a new container with TRADING_MODE=<target> bound to
     the target port (4001 live / 4002 paper)
  3. Flipping `cfg.IBKR_LIVE` in-process
  4. Tearing down the current process's stream/IB connections
  5. Bootstrapping fresh streams + connections on the new port

That takes 30–60s. So the swap runs on a worker thread and the HTTP
handler returns 202 immediately. The UI polls `/api/system/mode` for
`swap.status` to track progress.

This module owns:
  - The swap state dict + lock (`get_swap_state()`)
  - `is_mode_swap_in_progress()` — public hook for callers that must
    refuse to act mid-swap (e.g. the scheduler tick loop)
  - `perform_mode_toggle()` — synchronous in-process flip (called by
    the worker after docker swap completes)
  - `start_mode_swap()` — kicks off the async swap
  - `run_swap_script()` — invokes scripts/swap_ibgateway.sh
"""
from __future__ import annotations

import threading
import time
import traceback
from pathlib import Path
from typing import Optional


# Swap state machine. status: idle | swapping | failed.
_swap_state: dict = {
    "status": "idle",
    "target_mode": None,
    "started_at": 0.0,
    "completed_at": 0.0,
    "error": None,
}
_swap_lock = threading.Lock()


def get_swap_state() -> dict:
    """Read-only snapshot."""
    with _swap_lock:
        return dict(_swap_state)


def is_mode_swap_in_progress() -> bool:
    """Public hook for callers that should refuse to act while a swap
    is running (e.g. scheduler tick loops checking before entering)."""
    with _swap_lock:
        return _swap_state["status"] == "swapping"


def perform_mode_toggle(live: bool) -> tuple[bool, Optional[str]]:
    """Synchronous in-process mode flip.

    Phase 1 (TEARDOWN): drop broker stop managers → stop L2 stream →
                        reset market_stream engines → disconnect IB
                        client → clear manual exit engine state →
                        invalidate state-path caches.
    Phase 2 (FLIP):    `cfg.IBKR_LIVE = target`.
    Phase 3 (BOOTSTRAP): start fresh L2 stream on new port.

    Refuses if open positions exist (mid-trade switch is unsafe).
    Returns (ok, err). Docker container swap is NOT performed here —
    that's the responsibility of `start_mode_swap`'s worker, which
    calls this after the new IBC container is up on the target port.
    """
    import project003.config as cfg
    target = bool(live)
    if bool(getattr(cfg, "IBKR_LIVE", False)) == target:
        return True, None

    try:
        from project003.positions import registry as _reg
        opens = _reg.get_open_positions() or []
    except Exception:
        opens = []
    if opens:
        return False, (
            f"Cannot switch modes: {len(opens)} open position(s). "
            "Close every trade first."
        )

    # ── Phase 1: TEARDOWN ──
    # 1a. Drop broker stop managers (each holds a stale IB client ref).
    try:
        from project003.lifecycle.state import broker_stop_managers as _broker_stop_managers
        for tid, mgr in list(_broker_stop_managers.items()):
            try:
                mgr.cancel()
            except Exception:
                traceback.print_exc()
        _broker_stop_managers.clear()
    except Exception:
        traceback.print_exc()

    # 1b. Stop L2 / market data stream (joins thread, disconnects IB,
    # drops cached option contracts + tickers).
    try:
        from project003.data.l2_stream import shutdown_l2_stream
        shutdown_l2_stream()
    except Exception:
        traceback.print_exc()

    # 1c. Reset market_stream engines (regime kept; model001_engine,
    # session BP, prev_close all reset).
    try:
        from project003.data.market_stream import reset_streaming_state
        reset_streaming_state()
    except Exception:
        traceback.print_exc()

    # 1d. Disconnect trading-side IB client (marshalled through the
    # worker thread that owns it).
    try:
        from project003.broker.services import disconnect_ib_client
        disconnect_ib_client()
    except Exception:
        traceback.print_exc()

    # 1f. Invalidate per-mode state-path caches.
    try:
        from project003 import state_paths as _state_paths
        _state_paths.reset_caches()
    except Exception:
        traceback.print_exc()

    # ── Phase 2: FLIP ──
    cfg.IBKR_LIVE = target

    # Paper vs live is a SYSTEM/gateway-level mode. The model schedulers
    # are mode-agnostic signal generators — they just emit entry orders
    # to the allocator — so they MUST follow whatever mode the gateway
    # is in. A gateway swap therefore syncs BOTH schedulers' paper_mode
    # flags to `target`; leaving a model on the old mode means it keeps
    # routing orders for the wrong gateway.
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m001
        get_m001().paper_mode = not target
    except Exception:
        traceback.print_exc()
    try:
        from project003.models.series_00.model002.scheduler import get_scheduler as get_m002
        get_m002().paper_mode = not target
    except Exception:
        traceback.print_exc()

    # Allocator must also follow the mode flip. Without this re-init,
    # `_paper_mode` stays at its previous value and the paper-mode cap
    # ($5000) leaks into live (or vice versa), giving the wrong
    # session budget and the wrong `pool` after the swap.
    # Tag: F-MS-001 (2026-05-15).
    try:
        from project003.allocator import get_capital_allocator
        get_capital_allocator().initialize(paper_mode=not target)
    except Exception:
        traceback.print_exc()

    # ── Phase 3: BOOTSTRAP ──
    # bootstrap_l2_stream() builds a BRAND-NEW L2Stream singleton with
    # empty callback lists. The market_stream IBKR data callbacks
    # (_ibkr_stock_cb -> state["tsla_mid"], etc.) live on the instance,
    # so they MUST be re-registered onto the fresh singleton — otherwise
    # the new gateway streams ticks that go nowhere and the whole UI
    # freezes on pre-swap values. Register BEFORE starting the thread.
    try:
        from project003.data.market_stream import register_l2_callbacks
        register_l2_callbacks()
    except Exception:
        traceback.print_exc()
    try:
        from project003.data.l2_stream import bootstrap_l2_stream
        bootstrap_l2_stream()
    except Exception:
        traceback.print_exc()
    # Trading-side IB client is left lazy — next ib_call brings up a
    # fresh connection on the new port + clientId.

    return True, None


def run_swap_script(mode: str, *, timeout_s: float = 180.0
                    ) -> tuple[bool, Optional[str]]:
    """Invoke scripts/swap_ibgateway.sh <mode>. Returns (ok, error_tail).
    Blocks until the script exits (~30–60s on success)."""
    import subprocess
    repo_root = Path(__file__).resolve().parent.parent.parent
    script = repo_root / "scripts" / "swap_ibgateway.sh"
    if not script.exists():
        return False, f"swap script not found: {script}"
    try:
        result = subprocess.run(
            ["bash", str(script), mode],
            capture_output=True, text=True, timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, f"swap_ibgateway.sh timed out after {timeout_s:.0f}s"
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "").strip().splitlines()[-6:]
        return False, "\n".join(tail) or f"exit code {result.returncode}"
    return True, None


def start_mode_swap(target_live: bool
                    ) -> tuple[bool, Optional[str], Optional[str]]:
    """Begin async paper↔live swap. Returns (accepted, error, target_label).
    Refuses if already in target, open positions exist, or swap is in
    flight. On success, kicks off the worker and returns immediately."""
    import project003.config as cfg
    target_mode = "live" if target_live else "paper"
    if bool(getattr(cfg, "IBKR_LIVE", False)) == bool(target_live):
        return False, "already in the requested mode", target_mode
    try:
        from project003.positions import registry as _reg
        opens = _reg.get_open_positions() or []
    except Exception:
        opens = []
    if opens:
        return False, (
            f"refused: {len(opens)} open position(s) — close them first"
        ), target_mode
    # F52 fix (2026-05-14 audit): also refuse if there's an order in
    # flight in the OMS or an active claim in the allocator. An entry
    # submitted-but-not-yet-filled has NO registry row yet — the
    # registry-only precheck would let the swap proceed, tear down the
    # IB client mid-fill, and orphan the position on the new gateway.
    try:
        from project003.oms import get_oms
        in_flight = get_oms().get_active_orders()
        if in_flight:
            return False, (
                f"refused: {len(in_flight)} order(s) in flight in the OMS "
                f"— wait for them to settle"
            ), target_mode
    except Exception:
        pass
    try:
        from project003.allocator import get_capital_allocator
        alloc = get_capital_allocator()
        with alloc._lock:
            claim_count = len(alloc._claims)
        if claim_count > 0:
            return False, (
                f"refused: allocator holds {claim_count} active "
                f"claim(s) — positions may be mid-fill"
            ), target_mode
    except Exception:
        pass
    with _swap_lock:
        if _swap_state["status"] == "swapping":
            cur = _swap_state.get("target_mode")
            return False, f"swap already in progress (target={cur})", target_mode
        _swap_state.update({
            "status": "swapping",
            "target_mode": target_mode,
            "started_at": time.time(),
            "completed_at": 0.0,
            "error": None,
        })

    def _worker():
        try:
            from project003 import reliability as _rel
        except Exception:
            _rel = None
        ok, err = run_swap_script(target_mode)
        if not ok:
            with _swap_lock:
                _swap_state.update({
                    "status": "failed",
                    "error": err,
                    "completed_at": time.time(),
                })
            if _rel is not None:
                try:
                    _rel.alert("CRIT", "mode_swap",
                               f"swap_ibgateway → {target_mode} failed: {err}")
                except Exception:
                    pass
            return
        # Docker is up on new port. Flip in-process + persist.
        flip_ok, flip_err = perform_mode_toggle(bool(target_live))
        with _swap_lock:
            if flip_ok:
                _swap_state.update({
                    "status": "idle",
                    "completed_at": time.time(),
                    "error": None,
                })
                try:
                    from project003.services.mode_state import save_mode_state
                    save_mode_state()
                except Exception:
                    pass
                if _rel is not None:
                    try:
                        _rel.alert("INFO", "mode_swap",
                                   f"swapped to {target_mode} mode")
                    except Exception:
                        pass
            else:
                _swap_state.update({
                    "status": "failed",
                    "error": flip_err or
                             "in-process flip failed after docker swap",
                    "completed_at": time.time(),
                })
                if _rel is not None:
                    try:
                        _rel.alert("CRIT", "mode_swap",
                                   f"docker swap to {target_mode} succeeded "
                                   f"but in-process flip failed: {flip_err}")
                    except Exception:
                        pass

    threading.Thread(target=_worker, name="mode-swap", daemon=True).start()
    return True, None, target_mode
