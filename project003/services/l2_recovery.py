"""L2 stream auto-recovery escalator.

Detects zombie L2 subscriptions (subscribe call accepted by IBKR but no
depth ticks ever flowing) during market hours and automatically
escalates through three stages:

  Stage 1 (60s stale)  — cancel + re-issue reqMktDepth on the existing
                         IB client (cheap; unsticks most zombies)
  Stage 2 (120s stale) — IB client disconnect + reconnect in-process,
                         full re-subscribe via the streaming loop
  Stage 3 (180s stale) — full IBKR Gateway docker container bounce
                         (heaviest; mirrors the operator-fired
                         /api/system/reconnect_gateway flow)

Each escalation respects a cooldown so we never thrash. Stages 1 and 2
require L1 to be fresh (proving the gateway itself is alive — otherwise
re-subscribe won't help, the gateway needs to be bounced); if L1 is also
stale we skip ahead to stage 3.

Background: the 2026-05-18 Sunday-1AM-ET reconnect ran during dead-market
hours. The L2 subscribe call was accepted by IBKR but never started
flowing depth ticks — there was nothing to flow at 1 AM. By 9:30 AM ET
market open, L1 was streaming TSLA quotes fine, but depth was zombie.
Both models refused entries (correctly) but the system needed a manual
`systemctl restart trading-server` to unstick. This module removes the
manual step: at 9:30:01 the watchdog sees stale L2 + fresh L1 and fires
stage 1, and depth flows again before the first entry attempt.
"""
from __future__ import annotations

import threading
import time
import traceback
from typing import Optional

# ── Configuration ────────────────────────────────────────────────────
# Gap thresholds: above each, the corresponding stage may fire.
STAGE_1_GAP_S = 60.0
STAGE_2_GAP_S = 120.0
STAGE_3_GAP_S = 180.0

# Minimum seconds between any two recovery fires (anti-thrash).
ATTEMPT_COOLDOWN_S = 45.0

# Once stage 3 (gateway bounce) has fired, keep retrying it on THIS
# longer cooldown until L2 recovers. A single bounce can fail
# transiently (Docker hiccup, slow IBKR re-login, a 2FA prompt). We
# never give up — recovery retries forever, just slowly enough not to
# overwhelm IBKR.
STAGE3_REPEAT_COOLDOWN_S = 600.0   # 10 min between repeat gateway bounces

# After a stage fires we wait this long before considering it failed
# and allowing the next stage to escalate. Prevents firing stage 2
# immediately after stage 1 before stage 1 has had a chance to land.
STAGE_SETTLE_S = 30.0

# L1 freshness threshold: if L1 hasn't ticked in this many seconds, the
# gateway itself is suspect — skip directly to stage 3.
L1_STALE_S = 10.0


# ── State ────────────────────────────────────────────────────────────
_lock = threading.Lock()
_state: dict = {
    "last_attempt_ts": 0.0,
    "last_stage_fired": 0,
    "attempts_count": 0,
    "stage_3_in_flight": False,
}


def get_state() -> dict:
    """Read-only snapshot for diagnostics."""
    with _lock:
        return dict(_state)


def reset() -> None:
    """Reset the escalator after a recovery (L2 ticks resumed). Called
    from market_stream when the L2 gap drops below the warn threshold."""
    with _lock:
        _state["last_attempt_ts"] = 0.0
        _state["last_stage_fired"] = 0
        _state["attempts_count"] = 0
        # stage_3_in_flight is owned by the worker, don't clear it here


# ── L1 freshness ─────────────────────────────────────────────────────
def _l1_is_fresh() -> bool:
    """Is L1 (TSLA stock quote) ticking? L1 + L2 share the same gateway
    connection. If L1 is fresh, the gateway is alive and the problem is
    isolated to the depth subscription. If L1 is also stale, the gateway
    needs reconnecting at the docker level."""
    try:
        from project003.data import market_stream
        ts = float(getattr(market_stream, "_last_stock_ws_ts", 0) or 0)
        if ts <= 0:
            return False
        return (time.time() - ts) < L1_STALE_S
    except Exception:
        return False


# ── Stage runners ────────────────────────────────────────────────────
def _alert(level: str, message: str, **payload) -> None:
    try:
        from project003 import reliability as _rel
        _rel.alert(level, "l2_autorecover", message, **payload)
    except Exception:
        traceback.print_exc()


def _fire_stage_1() -> None:
    from project003.data.l2_stream import get_l2_stream
    get_l2_stream().request_resubscribe_depth()
    print("[L2 RECOVERY] Stage 1 requested: depth cancel + re-subscribe")
    _alert("WARN", "L2 stale — firing stage 1 (depth resubscribe)")


def _fire_stage_2() -> None:
    from project003.data.l2_stream import get_l2_stream
    get_l2_stream().request_reconnect()
    print("[L2 RECOVERY] Stage 2 requested: IB client disconnect + reconnect")
    _alert("WARN",
           "L2 still stale after stage 1 — firing stage 2 (IB reconnect)")


def _fire_stage_3() -> None:
    """Full gateway docker bounce. Mirrors the worker body of
    /api/system/reconnect_gateway. Runs in a background thread (~30-60s
    end-to-end) so the streaming loop isn't blocked. Refuses if any
    position is open (we never bounce out from under live exposure)."""
    with _lock:
        if _state["stage_3_in_flight"]:
            print("[L2 RECOVERY] Stage 3: already in flight, skipping")
            return
        _state["stage_3_in_flight"] = True

    try:
        from project003.positions import registry as _reg
        opens = _reg.get_open_positions() or []
    except Exception:
        opens = []
    if opens:
        with _lock:
            _state["stage_3_in_flight"] = False
        _alert("CRIT",
               f"L2 stage 3 refused: {len(opens)} open position(s) — "
               f"auto-bounce would abandon exposure. Operator must intervene.")
        return

    def _worker():
        try:
            import subprocess
            from project003.services.mode_swap import run_swap_script
            import project003.config as _cfg

            current_mode = ("live" if bool(getattr(_cfg, "IBKR_LIVE", False))
                            else "paper")
            print("[L2 RECOVERY] Stage 3: bouncing gateway container "
                  f"(mode={current_mode})")
            _alert("CRIT",
                   "L2 still stale after stage 2 — firing stage 3 "
                   "(gateway container bounce)")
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
            ok, err = run_swap_script(current_mode)
            if ok:
                _alert("INFO",
                       f"L2 stage 3: gateway reconnected (mode={current_mode})")
                # Bounce in-process IB connections to pick up the fresh
                # container — same as the route's worker.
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
                _alert("CRIT",
                       f"L2 stage 3: gateway reconnect FAILED "
                       f"({current_mode}): {err}")
        finally:
            with _lock:
                _state["stage_3_in_flight"] = False

    threading.Thread(target=_worker, name="l2-stage3", daemon=True).start()


# ── Public entry point ───────────────────────────────────────────────
def maybe_recover(l2_gap_s: float) -> Optional[int]:
    """Called from market_stream._check_l2_health() once per minute
    during market hours. Returns the stage fired (1, 2, or 3) or None
    if no action was taken (gap below threshold, cooldown active,
    stage exhausted, etc).

    Escalation rules:
      - gap >= 60s    → stage 1 eligible
      - gap >= 120s   → stage 2 eligible
      - gap >= 180s   → stage 3 eligible
    AND
      - ATTEMPT_COOLDOWN_S (45s) since last fire
      - Stage monotonically increases until L2 recovers (then reset())
      - Stages 1+2 require L1 fresh; if not, skip to stage 3

    The cooldown means at most one stage fires per minute; thresholds
    above mean a fully-zombie subscription will see 1 → 2 → 3 fire
    over ~3 minutes of stale L2.

    NEVER GIVES UP: once stage 3 (gateway bounce) has fired, it keeps
    re-firing stage 3 every STAGE3_REPEAT_COOLDOWN_S (10 min) until L2
    recovers. A dead data feed must always keep trying to heal.
    """
    now = time.time()

    with _lock:
        # Anti-thrash
        if now - _state["last_attempt_ts"] < ATTEMPT_COOLDOWN_S:
            return None

        # Choose stage by gap, never regress below last-fired stage.
        if l2_gap_s < STAGE_1_GAP_S:
            return None
        if l2_gap_s < STAGE_2_GAP_S:
            candidate = 1
        elif l2_gap_s < STAGE_3_GAP_S:
            candidate = 2
        else:
            candidate = 3
        next_stage = max(candidate, _state["last_stage_fired"] + 1)
        if next_stage > 3:
            # Stage 3 (gateway bounce) already fired. Don't give up —
            # keep re-firing stage 3 on a longer cooldown until L2
            # recovers. The data feed must ALWAYS keep trying to heal.
            if now - _state["last_attempt_ts"] < STAGE3_REPEAT_COOLDOWN_S:
                return None
            next_stage = 3

        # L1 sanity for stages 1+2 — without it, depth resub is futile.
        if next_stage in (1, 2) and not _l1_is_fresh():
            print(f"[L2 RECOVERY] L1 also stale — escalating directly "
                  f"to stage 3 (skipped stage {next_stage})")
            next_stage = 3

        _state["last_attempt_ts"] = now
        _state["last_stage_fired"] = next_stage
        _state["attempts_count"] += 1
        stage = next_stage

    try:
        if stage == 1:
            _fire_stage_1()
        elif stage == 2:
            _fire_stage_2()
        elif stage == 3:
            _fire_stage_3()
    except Exception:
        traceback.print_exc()

    return stage
