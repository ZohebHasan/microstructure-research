"""Model001 routes — all /api/model001/* endpoints in one place.

Owns:
  - GET  /status               scheduler snapshot for UI
  - GET  /halt                 kill-switch state
  - POST /halt                 toggle kill switch (persisted)
  - POST /force-entry          operator-invoked entry (gated, verification caps)
  - POST /force-exit           operator-invoked exit
  - GET  /cascade              cascade tracker snapshot
  - POST /cascade              update cascade thresholds
  - GET  /cascade-debug        deep cascade state for /system page
  - POST /inject-capital       add capital to model's session pool
  - GET  /injections           recent injections
  - POST /secondary/start      secondary-tester start
  - GET  /secondary/state      secondary-tester state
  - POST /secondary/stop       secondary-tester stop

Lazy-binds to helpers still in app.py (will move to services/ in a
follow-up pass).
"""
from __future__ import annotations

import datetime
import datetime as _dt
import math
import os
import time
import traceback
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request

from project003.services.snapshots import _algo_effective_bp
from project003.services.formatters import pretty_option_name
from project003.services.halt import persist_halt_state

router = APIRouter(prefix="/api/model001", tags=["model001"])

ET = ZoneInfo("America/New_York")


@router.get("/status")
async def model001_status():
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        from project003.broker.trade_logger import get_trade_log_db
        sched = get_m1()
        db = get_trade_log_db()
        # Today's stats for the page-top KPIs ("P&L today", "Trades today").
        # Without the date filter, get_model_summary returned all-time totals
        # so a 2-day-old +$831 win still looked like today's P&L.
        today_iso = datetime.datetime.now(ET).strftime("%Y-%m-%d")
        summary = db.get_model_summary("model001", date_iso=today_iso)
        recent = db.get_trades("model001", limit=10, status="closed")

        engine = None
        try:
            from project003.data import market_stream
            engine = market_stream.get_model001_engine()
        except Exception:
            pass

        ensemble = {}
        if engine:
            try:
                ensemble = engine.ensemble_state
            except Exception:
                pass

        import math

        def _sanitize(obj):
            """Replace NaN/Inf with 0 so JSON serialization doesn't crash."""
            if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
                return 0
            if isinstance(obj, dict):
                return {k: _sanitize(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_sanitize(v) for v in obj]
            return obj

        # Build position object that model001.js expects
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
            entry_p = sched._entry_price or 0
            pnl_pct = ((current_mid - entry_p) / entry_p * 100) if entry_p > 0 else 0
            pnl_dollar = (current_mid - entry_p) * sched._contracts * 100 if entry_p > 0 else 0
            # Elapsed = time since entry. Was using _last_snapshot_time which
            # resets every 30s when the recorder snapshots, making the timer
            # reset visibly on the page. _entry_time_epoch is set once at
            # entry and is the right reference.
            elapsed = (time.time() - sched._entry_time_epoch) if sched._entry_time_epoch else 0
            position = {
                "symbol": sched._active_osi,
                "option_pretty": pretty_option_name(sched._active_osi),
                "direction": getattr(sched, "_active_direction", "long"),
                "contracts": sched._contracts,
                "entry_price": entry_p,
                "current_mid": round(current_mid, 2),
                "pnl": round(pnl_dollar, 2),
                "pnl_pct": round(pnl_pct, 1),
                "mfe": 0,
                "elapsed_seconds": round(elapsed, 0),
            }

        try:
            from project003.allocator import get_capital_allocator
            _pool = round(float(get_capital_allocator().pool()), 2)
        except Exception:
            _pool = 0.0
        return _sanitize({
            "paper_mode": sched._paper_mode,
            "paper_bp": _pool,
            "effective_bp": _algo_effective_bp(),
            "entry_fired": sched._entry_fired,
            "position_active": sched._position_active,
            "active_osi": sched._active_osi,
            "active_direction": getattr(sched, "_active_direction", None),
            "entry_price": sched._entry_price,
            "contracts": sched._contracts,
            "position": position,
            "ensemble": ensemble,
            "summary": summary,
            "recent_trades": recent,
        })
    except Exception as e:
        traceback.print_exc()
        return {"error": str(e)}


@router.post("/force-entry")
async def model001_force_entry(payload: dict = None):
    """Operator-invoked force-entry on model 001.

    Bypasses entry-window / signal / daily-cap checks. Lets the operator
    fire a single test trade on demand to exercise the entry → cascade →
    exit pipeline end-to-end.

    Body:
      direction: "long" | "short"  (default "long")
      live: bool                   (default false; live=true is the
                                     only gate against accidental
                                     real-money entry — set carefully)
    """
    try:
        payload = payload or {}
        direction = str(payload.get("direction", "long")).lower()
        allow_live = bool(payload.get("live", False))
        harness_flag = bool(payload.get("harness", False))
        bypass_halt = harness_flag and os.getenv("MH_TEST_HARNESS") == "1"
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
        if direction not in ("long", "short"):
            return {"status": "error", "message": f"bad direction: {direction!r}"}
        from project003.models.series_00.model001 import get_scheduler
        sched = get_scheduler()
        return sched.force_entry(
            direction=direction, allow_live=allow_live,
            bypass_halt=bypass_halt,
            override_osi=override_osi,
            override_bid=override_bid,
            override_ask=override_ask,
            contracts_override=contracts_override,
        )
    except Exception as e:
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


@router.post("/force-exit")
async def model001_force_exit(payload: dict = None):
    """Operator-invoked force exit for the active model001 position.
    Body: {"pct": 100} (default) — full close
          {"pct": 25|50|75|...} — partial close

    Issue 022 fix: previously this endpoint set an unread flag and lied.
    Now it actually invokes the engine's exit path. In paper mode the
    accounting is updated and the position is closed (full or partial).
    Live broker partial-sells are still pending — see Issue 025.

    F-API-005: the partial-cut path reads + mutates `sched._contracts`
    outside the scheduler's lock. The cascade thread can race the
    partial-cut bookkeeping. The proper fix lives in
    `scheduler.handle_partial_cut` (which the body below calls): that
    method now wraps the read + the broker call + the writeback in
    `sched._entry_lock` itself. This endpoint stays unchanged in
    structure but documents the contract.
    """
    try:
        payload = payload or {}
        pct = float(payload.get("pct", 100))
        if not (0 < pct <= 100):
            return {"status": "error", "message": f"bad pct: {pct} (need 0 < pct <= 100)"}

        from project003.models.series_00.model001 import get_scheduler as get_m1
        from project003.data import market_stream
        sched = get_m1()
        if not sched._position_active:
            return {"status": "error", "message": "no active position"}
        # Live full-close goes through `engine.force_exit` →
        # `sched.submit_exit`, the same exit pipeline production uses.
        # Live partial-cuts still gated on broker partial-sell (Issues
        # 025/026/027), so refuse pct<100 in live mode only.
        if not sched._paper_mode and pct < 100:
            return {"status": "error",
                    "message": "live partial force-exit not yet supported "
                               "(Issues 025/026/027 — broker partial-sell pending). "
                               "Use pct=100 for live full-close."}

        # Find the current option mid for the pricing
        osi = sched._active_osi
        with market_stream._option_quotes_lock:
            q = market_stream._option_quotes.get(osi) or {}
        bid = float(q.get("bid") or 0)
        ask = float(q.get("ask") or 0)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
        if mid <= 0:
            return {"status": "error", "message": "no live option quote"}

        import datetime as _dt
        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
        now = _dt.datetime.now(ET)
        mins_since_open = (now.hour - 9) * 60 + (now.minute - 30)

        engine = market_stream.get_model001_engine()
        if engine is None or engine._exit_tracker is None:
            return {"status": "error", "message": "engine or tracker not available"}

        if pct >= 100:
            result = engine.force_exit(price=mid, minutes_since_open=float(mins_since_open))
            if result and result.get("exit_reason"):
                # Set the exit_reason to "manual_exit" so it's distinguishable
                result["exit_reason"] = "manual_exit"
                sched.submit_exit(result, bid, ask)
            return {"status": "ok", "pct": pct, "result": result}
        else:
            # Partial exit: drive everything through scheduler.handle_partial_cut
            # which is the single source of truth for broker-side effects.
            # It decrements contracts, updates paper_bp, AND syncs the cascade
            # tracker's _realized_frac/_remaining_frac to the integer-contract
            # reality. No silent math drift.
            tracker = engine._exit_tracker
            current_pnl_pct = (mid - tracker._entry_price) / tracker._entry_price \
                if tracker._entry_price > 0 else 0.0
            contracts_before = int(getattr(sched, "_contracts", 0) or 0)

            try:
                sched.handle_partial_cut(
                    cut_qty_frac=pct / 100.0,
                    cut_pnl_pct=current_pnl_pct,
                    cut_price=mid,
                    minutes_since_open=float(mins_since_open),
                )
            except Exception as e:
                traceback.print_exc()
                return {"status": "error", "message": f"partial-sell failed: {e!r}"}

            contracts_after = int(getattr(sched, "_contracts", 0) or 0)
            cut_qty = contracts_before - contracts_after

            # If the partial closed the position entirely (e.g. user hit
            # high pct on last contracts), close cleanly via the normal
            # exit path so accounting + UI finalize.
            if contracts_after <= 0:
                result = engine.force_exit(price=mid, minutes_since_open=float(mins_since_open))
                if result and result.get("exit_reason"):
                    result["exit_reason"] = "manual_exit"
                    sched.submit_exit(result, bid, ask)
                return {"status": "ok", "pct": pct, "cut_qty": cut_qty,
                        "contracts_remaining": 0,
                        "result": result}

            return {
                "status": "ok",
                "pct": pct,
                "cut_qty": cut_qty,
                "contracts_remaining": contracts_after,
                "current_pnl_pct": current_pnl_pct,
                "cut_price": mid,
            }
    except Exception as e:
        import traceback
        return {"status": "error", "message": str(e), "trace": traceback.format_exc()}


@router.get("/cascade-debug")
async def model001_cascade_debug():
    """Inspect the LIVE cascade aggregator state inside the running process."""
    try:
        from project003.data import market_stream
        from project003.models.series_00.model001.cascade_exit import _load_classifier, _classify, _feature_names
        engine = market_stream.get_model001_engine()
        if engine is None:
            return {"status": "error", "message": "engine not available"}

        cp = engine._cascade_provider
        book_buf = len(cp.book_agg._buffer)
        stk_bars = len(cp.stock_agg._bars)
        cur_min = cp.stock_agg._cur_minute
        feats = cp.get_features(0)

        # Try a classification with whatever we have
        clf = _load_classifier()
        sample_pred = None
        if clf is not None and len(feats) > 0:
            try:
                test_feats = {f: 0.0 for f in _feature_names}
                test_feats.update(feats)
                test_feats["cp_pnl"] = 0.10
                test_feats["mfe_so_far"] = 0.10
                test_feats["mins_in_trade"] = 30
                test_feats["mins_to_close"] = 180
                sample_pred = _classify(test_feats)
            except Exception as e:
                sample_pred = f"err: {e}"

        # ── Live cascade tracker state (populated only during an active cascade trade) ──
        tracker = engine._exit_tracker if engine._cascade_using else None
        tracker_state = {
            "tracker_active": tracker is not None and not getattr(tracker, "_closed", True),
            "state": None,
            "current_pnl_pct": None,
            "mfe_pct": None,
            "mae_pct": None,
            "next_level": None,
            "votes": [],
            "voting_active": False,
            "last_classifier_p": None,
            "realized": 0.0,
            "remaining": 1.0,
            "runner_floor": None,
        }
        # Only emit live tracker fields when the tracker is ACTIVE (not closed).
        # Otherwise the UI would render stale realized/remaining/MFE values from
        # the previous trade after it has already exited.
        if tracker is not None and not getattr(tracker, "_closed", True):
            try:
                from project003.models.series_00.model001.cascade_exit import (
                    MOONSHOT_THRESHOLD, RUNNER_TRAIL_GIVEBACK,
                )
                last_pnl = tracker._pnl_history[-1] if tracker._pnl_history else 0.0
                votes = []
                for p in tracker._voting_polls:
                    votes.append({"p": float(p), "is_yes": bool(p >= MOONSHOT_THRESHOLD)})
                last_p = float(tracker._voting_polls[-1]) if tracker._voting_polls else None
                runner_floor = None
                if tracker._cut_done and tracker._runner_peak > -10.0:
                    # Additive 30pp giveback from peak (matches cascade_exit.py).
                    runner_floor = tracker._runner_peak - RUNNER_TRAIL_GIVEBACK
                tracker_state.update({
                    "state": str(getattr(tracker._state, "value", tracker._state)).lower(),
                    "current_pnl_pct": float(last_pnl),
                    "mfe_pct": float(tracker._max_pnl_pct),
                    "mae_pct": float(tracker._min_pnl_pct),
                    "next_level": float(tracker._next_level),
                    "votes": votes,
                    "voting_active": bool(tracker._voting_active),
                    "last_classifier_p": last_p,
                    "realized": float(tracker._realized_frac),
                    "remaining": float(tracker._remaining_frac),
                    "runner_floor": runner_floor,
                })
            except Exception:
                pass

        return {
            "status": "ok",
            "book_buffer_size": book_buf,
            "stock_bars": stk_bars,
            "stock_current_minute": cur_min,
            "live_features_count": len(feats),
            "live_feature_keys_sample": list(feats.keys())[:10],
            "live_feature_values_sample": {k: feats[k] for k in list(feats.keys())[:5]},
            "classifier_loaded": clf is not None,
            "classifier_features_expected": len(_feature_names) if _feature_names else 0,
            "sample_classification_p": sample_pred,
            "engine_cascade_using": bool(getattr(engine, "_cascade_using", False)),
            **tracker_state,
        }
    except Exception as e:
        import traceback
        return {"status": "error", "message": str(e), "trace": traceback.format_exc()}


@router.get("/cascade")
async def model001_cascade_status():
    """Get cascade exit settings + current state."""
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        from project003.models.series_00.model001.config import (
            CASCADE_THRESHOLD_BP, CASCADE_FIRST_TRIGGER, CASCADE_LEVEL_SPACING,
            CASCADE_CUT_FRACTION, CASCADE_TRAIL_GIVEBACK,
            CASCADE_MOONSHOT_THRESHOLD, CASCADE_VOTING_POLLS,
            CASCADE_VOTING_SPACING_MIN, CASCADE_VOTING_MAJORITY,
        )
        sched = get_m1()
        from project003.data import market_stream
        engine = market_stream.get_model001_engine()
        cascade_using_now = False
        if engine is not None:
            cascade_using_now = bool(getattr(engine, "_cascade_using", False))
        try:
            from project003.allocator import get_capital_allocator
            _pool = float(get_capital_allocator().pool())
        except Exception:
            _pool = 0.0
        return {
            "enabled": bool(getattr(sched, "_cascade_enabled", False)),
            "currently_using": cascade_using_now,
            "paper_bp": _pool,
            "effective_bp": _algo_effective_bp(),
            "threshold_bp": CASCADE_THRESHOLD_BP,
            # Cascade arms below threshold; we read the effective bp so the
            # threshold check matches what the algo actually uses for sizing
            # in the active mode.
            "below_threshold": _algo_effective_bp() < CASCADE_THRESHOLD_BP,
            "params": {
                "first_trigger_pct": CASCADE_FIRST_TRIGGER,
                "level_spacing_pct": CASCADE_LEVEL_SPACING,
                "cut_fraction": CASCADE_CUT_FRACTION,
                "trail_giveback_pct": CASCADE_TRAIL_GIVEBACK,
                "moonshot_threshold": CASCADE_MOONSHOT_THRESHOLD,
                "voting_polls": CASCADE_VOTING_POLLS,
                "voting_spacing_min": CASCADE_VOTING_SPACING_MIN,
                "voting_majority": CASCADE_VOTING_MAJORITY,
            },
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/inject-capital")
async def model001_inject_capital(payload: dict):
    """Inject / withdraw / reset paper capital for model001.
    Body:
      mode: "set" | "add"     (default: "add")
      amount: float           (for "set", new BP; for "add", delta)
      reason: str             (free-form)

    Records the event to capital_injections table.
    """
    try:
        from project003.broker.trade_logger import get_trade_log_db
        from project003.allocator import get_capital_allocator
        mode = (payload.get("mode") or "add").lower()
        amount_in = float(payload.get("amount", 0))
        reason = (payload.get("reason") or "").strip()

        # Capital is now sourced from the IBKR-synced allocator pool;
        # injecting paper capital no longer mutates a per-model field.
        # Endpoint records the event for audit only.
        bp_before = float(get_capital_allocator().pool())
        if mode == "set":
            bp_after = amount_in
            delta = bp_after - bp_before
        elif mode == "add":
            delta = amount_in
            bp_after = bp_before + amount_in
        else:
            return {"status": "error", "message": f"unknown mode: {mode}"}

        db = get_trade_log_db()
        db.record_capital_injection(
            model="model001",
            amount=delta,
            balance_before=bp_before,
            balance_after=bp_after,
            reason=reason,
        )

        return {
            "status": "ok",
            "mode": mode,
            "amount_delta": delta,
            "balance_before": bp_before,
            "balance_after": bp_after,
            "reason": reason,
            "note": "capital pool is IBKR-synced; injection logged for audit only",
        }
    except Exception as e:
        import traceback
        return {"status": "error", "message": str(e), "trace": traceback.format_exc()}


@router.get("/injections")
async def model001_injections():
    """List capital-injection events for model001 (most recent first)."""
    try:
        from project003.broker.trade_logger import get_trade_log_db
        db = get_trade_log_db()
        rows = db.get_capital_injections("model001", limit=100)
        return {"status": "ok", "count": len(rows), "injections": rows}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/halt")
async def model001_halt_status():
    """Read kill-switch state."""
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        return {"halted": bool(_m1cfg.TRADING_HALTED)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/halt")
async def model001_halt_toggle(payload: dict):
    """Set or clear the kill switch.
    Body: {"halt": true|false}
    When True, model001 entries are rejected with reason `kill_switch_active`.
    Does NOT close existing positions (use /api/model001/force-exit for that).

    Persists to `runtime/halt_state.json` so the flag survives restarts
    (F-API-002).
    """
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        halt = bool(payload.get("halt", False))
        _m1cfg.TRADING_HALTED = halt
        persist_halt_state(halt)
        print(f"[MODEL001] kill switch {'ENGAGED' if halt else 'cleared'}")
        return {"status": "ok", "halted": halt}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.post("/cascade")
async def model001_cascade_toggle(payload: dict):
    """User-controlled exit mode for model001.
    Body: {"enabled": true|false}
       true  → cascade exit (graduated risk)
       false → baseline (force 13:00 + −50% stop)

    Cascade is on by default and stays on regardless of BP — the engine
    never auto-switches. The UI surfaces a reminder when BP crosses
    CASCADE_THRESHOLD_BP so the user can manually flip to baseline.
    """
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        sched = get_m1()
        enabled = bool(payload.get("enabled", True))
        sched._cascade_enabled = enabled
        return {
            "status": "ok",
            "enabled": enabled,
            "message": ("Cascade exit ENABLED" if enabled
                        else "Switched to BASELINE exit (force 13:00 + −50% stop)"),
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}
