"""Broker-native stop-order lifecycle.

The IBKR-side StopOrder safety net for both the manual desk and the
algo models (model001 cascade). Extracted from `manual/execution.py`
(2026-05-14 modularity pass) — behaviour unchanged.

Covers: placement (`_create_manual_broker_stop` / `_create_algo_broker_stop`),
the reconcile-loop ratchet (`_sync_broker_stops`), pause/restore around
an in-flight exit (`pause_broker_stop_for_exit` / `restore_broker_stop`),
post-cut resize (`_resync_algo_broker_stop_after_cut`), cancellation
(`_cancel_broker_stop_for_trade`), and the fill callbacks that run on
the ib_insync worker thread (`_on_manual_broker_stop_fill` /
`_on_algo_broker_stop_fill`).

All managers are tracked in `manual.state.broker_stop_managers`.
"""
from __future__ import annotations

import traceback
from typing import Optional

from project003.lifecycle import state as _state
from project003.lifecycle.position import reset_local_position


def _cancel_broker_stop_for_trade(trade_id: Optional[str]) -> None:
    """Cancel + remove the broker stop manager for a trade. Idempotent."""
    if not trade_id:
        return
    mgr = _state.broker_stop_managers.pop(trade_id, None)
    if mgr is None:
        return
    try:
        mgr.cancel()
    except Exception:
        traceback.print_exc()


# Catastrophic-stop offset — broker-side StopOrder placed at this
# fraction below entry. Inlined from the (now removed) manual ExitEngine
# where it was the same constant.
INITIAL_STOP = 0.50


def _initial_broker_stop_price(entry_price: float) -> float:
    """Initial stop price = entry × (1 − INITIAL_STOP). Catastrophic
    floor; ratchets up via _sync_broker_stops() as the model-side
    trail floor rises (model001 cascade)."""
    return round(max(entry_price * (1.0 - float(INITIAL_STOP)), 0.05), 2)


def _broker_stops_enabled() -> bool:
    """Broker-native stop orders only work on live IBKR accounts. The paper
    account rejects StopOrder on long options (Error 202: "no trading
    permissions for this options strategy"). So we gate placement on the
    live/paper toggle, read dynamically — toggling /api/system/mode flips
    this between trades.
    """
    import project003.config as _cfg
    return bool(getattr(_cfg, "IBKR_LIVE", False))


def _create_manual_broker_stop(trade_id: str, osi_symbol: str, qty: int,
                                entry_price: float) -> None:
    """Place initial broker-native stop after a successful manual entry.
    The manager subscribes to fill events and tracks the trail floor on
    every reconcile tick. NO-OP in paper mode (paper account rejects).

    T1.5: same sentinel-reservation pattern as restore_broker_stop —
    reserve the slot under state_lock, build the manager outside the
    lock (network I/O), commit/release under lock. Prevents the
    create-vs-create and create-vs-resync races on the manager dict.
    """
    if not _broker_stops_enabled():
        return
    if qty <= 0 or entry_price <= 0 or not trade_id:
        return
    with _state.state_lock:
        if trade_id in _state.broker_stop_managers:
            return  # already placed — don't double-place
        _state.broker_stop_managers[trade_id] = "PLACING"
    try:
        from project003.positions.broker_stop_manager import BrokerStopManager
    except Exception:
        with _state.state_lock:
            if _state.broker_stop_managers.get(trade_id) == "PLACING":
                _state.broker_stop_managers.pop(trade_id, None)
        traceback.print_exc()
        return
    try:
        mgr = BrokerStopManager(
            owner="manual",
            trade_id=trade_id,
            osi=osi_symbol,
            qty=int(qty),
            on_fill=_on_manual_broker_stop_fill,
        )
        mgr.sync(target_stop_price=_initial_broker_stop_price(entry_price))
        with _state.state_lock:
            _state.broker_stop_managers[trade_id] = mgr
    except Exception:
        with _state.state_lock:
            if _state.broker_stop_managers.get(trade_id) == "PLACING":
                _state.broker_stop_managers.pop(trade_id, None)
        traceback.print_exc()


def pause_broker_stop_for_exit(trade_id: Optional[str]) -> Optional[dict]:
    """Synchronously cancel the broker stop so the caller can submit an
    alternate closing order without IBKR rejecting it for over-closing.

    2026-05-12 10:38 ET root-cause fix: when the model001 cascade exit fires,
    the broker-native StopOrder (openClose='C') is still working on IBKR's
    side. Submitting a second openClose='C' SELL against the same long
    triggers IBKR Error 202 with empty reason. The remedy is to cancel the
    stop FIRST and wait for IBKR to acknowledge, then place the cascade exit.

    Returns a dict with the state needed to restore the stop if the caller's
    exit attempt fails:
        {"osi": str, "qty": int, "trade_id": str, "stop_price": float|None}
    Returns None if there was no active stop to pause.

    The manager is REMOVED from `_state.broker_stop_managers` so concurrent
    `_sync_broker_stops()` ticks don't try to re-place it while the exit
    is in flight. Use `restore_broker_stop` to re-create on failure.
    """
    if not trade_id:
        return None
    mgr = _state.broker_stop_managers.pop(trade_id, None)
    if mgr is None:
        return None
    osi = getattr(mgr, "osi", "")
    qty = int(getattr(mgr, "qty", 0) or 0)
    last_stop = getattr(mgr, "_stop_price", None)
    confirmed = True
    try:
        confirmed = bool(mgr.cancel(wait=True, timeout_s=0.5))
    except Exception:
        traceback.print_exc()
        confirmed = False
    return {
        "osi": osi,
        "qty": qty,
        "trade_id": trade_id,
        "stop_price": float(last_stop) if last_stop else None,
        "confirmed": confirmed,
    }


def restore_broker_stop(snapshot: Optional[dict], entry_price: float) -> None:
    """Re-create the broker stop after a failed exit attempt so the safety
    net survives the retry. `snapshot` is the dict returned by
    `pause_broker_stop_for_exit`. `entry_price` is used to compute the
    initial floor if the snapshot didn't have a stop price.
    """
    if not snapshot or not _broker_stops_enabled():
        return
    trade_id = snapshot.get("trade_id") or ""
    osi = snapshot.get("osi") or ""
    qty = int(snapshot.get("qty") or 0)
    if not trade_id or not osi or qty <= 0:
        return
    # Race guard: reserve the slot under state_lock so a concurrent
    # caller can't also pass the existence check and double-place.
    # Sentinel is replaced with the real manager after the broker
    # round-trip; on failure the sentinel is popped.
    with _state.state_lock:
        if trade_id in _state.broker_stop_managers:
            return  # already restored — don't double-place
        _state.broker_stop_managers[trade_id] = "PLACING"
    try:
        from project003.positions.broker_stop_manager import BrokerStopManager
        from project003.models.series_00.model001.cascade_exit import HARD_STOP_PCT
        target = snapshot.get("stop_price")
        if not target or target <= 0:
            target = round(
                max(float(entry_price) * (1.0 - float(HARD_STOP_PCT)), 0.05),
                2,
            )
        mgr = BrokerStopManager(
            owner="model001",
            trade_id=trade_id,
            osi=osi,
            qty=qty,
            on_fill=_on_algo_broker_stop_fill,
        )
        mgr.sync(target_stop_price=float(target))
        with _state.state_lock:
            _state.broker_stop_managers[trade_id] = mgr
        print(
            f"[MODEL001] Broker stop RESTORED @ ${float(target):.2f} for "
            f"trade={trade_id[:8]} osi={osi} qty={qty} (exit failed; "
            f"safety net back online)"
        )
    except Exception:
        with _state.state_lock:
            if _state.broker_stop_managers.get(trade_id) == "PLACING":
                _state.broker_stop_managers.pop(trade_id, None)
        traceback.print_exc()


def _sync_broker_stops() -> None:
    """Called from the reconcile loop (every ~2s). For each active manager,
    read the corresponding subsystem's current trail floor and call sync().
    Manager ratchets up only — no-op if floor unchanged. Gated on live mode.

    Race-safety: each manager reference is captured atomically under
    `state_lock`, then `mgr.sync()` (which does broker I/O) runs OUTSIDE
    the lock so a concurrent pop can't KeyError us between check and
    use. A manager that's `"PLACING"` (sentinel from `restore_broker_stop`)
    is skipped — it's mid-creation and not yet syncable."""
    if not _broker_stops_enabled():
        return
    with _state.state_lock:
        if not _state.broker_stop_managers:
            return
    try:
        from project003.data import market_stream
    except Exception:
        return
    # ── Algo (model001) ──
    try:
        from project003.models.series_00.model001 import get_scheduler as _get_m1
        sched = _get_m1()
        if sched._position_active and sched._active_trade_id and float(sched._entry_price or 0.0) > 0:
            with _state.state_lock:
                mgr = _state.broker_stop_managers.get(sched._active_trade_id)
            if mgr is not None and mgr != "PLACING":
                engine = market_stream.get_model001_engine()
                tr = getattr(engine, "_exit_tracker", None) if engine else None
                if tr is not None and hasattr(tr, "effective_floor_pct"):
                    floor_pct = tr.effective_floor_pct()
                    if floor_pct is not None:
                        target = round(
                            max(sched._entry_price * (1.0 + float(floor_pct)), 0.05), 2
                        )
                        mgr.sync(target_stop_price=target)
    except Exception:
        traceback.print_exc()


def _on_manual_broker_stop_fill(payload: dict) -> None:
    """Called from ib_insync's IB-worker thread when a manual broker stop
    fills. Routes the fill through the same bookkeeping that
    services.execute_exit's success path runs:
      1. Decrement registry (close the row)
      2. Update strategy_state.daily_realized_pnl + losing_trades_today
      3. Write a model_trades close row (model="manual")
      4. Finalize the manual trade journal
      5. Reset the local _state.position dict
      6. Remove the manager from _state.broker_stop_managers
    """
    try:
        from project003.positions import record_partial_close
        from project003.broker.strategy import record_trade_result
        from project003.lifecycle.execution import _finalize_trade_with_risk
        from project003.broker.trade_logger import get_trade_log_db
        import project003.config as _cfg
        import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        tid = payload.get("trade_id")
        osi = payload.get("osi")
        qty = int(payload.get("qty") or 0)
        fill_price = float(payload.get("price") or 0.0)

        # 1. Registry — record the fill quantity closed.
        try:
            record_partial_close(
                broker="ibkr", osi_symbol=osi,
                qty_closed=qty, exit_price=fill_price,
            )
        except Exception:
            traceback.print_exc()

        # 2. Compute realized P&L & feed circuit breaker.
        with _state.state_lock:
            entry = float(_state.position.get("avg_price") or 0.0)
        if entry > 0:
            realized = (fill_price - entry) * qty * 100.0
            try:
                record_trade_result(realized)
            except Exception:
                traceback.print_exc()
        else:
            realized = 0.0

        # 3. trade_log.db: close the row.
        try:
            tlog = get_trade_log_db()
            now_iso = _dt.datetime.now(_ZI("America/New_York")).isoformat()
            tlog.record_trade_close(
                trade_id=tid,
                exit_time=now_iso,
                exit_price=fill_price,
                exit_reason="broker_stop_fired",
                exit_mid=fill_price,
                exit_bid=fill_price,
                exit_ask=fill_price,
                pnl_dollar=realized,
                pnl_pct=((fill_price - entry) / entry * 100.0) if entry > 0 else 0.0,
                paper_mode=0 if getattr(_cfg, "IBKR_LIVE", False) else 1,
            )
        except Exception:
            traceback.print_exc()

        # 4. Manual journal — finalize.
        try:
            with _state.state_lock:
                snap = dict(_state.position)
            snap.update(active=False, contracts_broker=0)
            _finalize_trade_with_risk(
                tid,
                close_type="broker_stop_fired",
                close_reason="disaster_stop_triggered",
                final_position=snap,
            )
        except Exception:
            traceback.print_exc()

        # 5. Reset local _state.position.
        reset_local_position()

        # 6. Manager itself: remove from dict (cancel is no-op since fill).
        # T1.5: lock for symmetry with other mutation sites.
        with _state.state_lock:
            _state.broker_stop_managers.pop(tid, None)

        print(
            f"[STOP-FILL] manual {tid[:8] if tid else ''} {osi} "
            f"qty={qty} @ ${fill_price:.2f} realized=${realized:+.2f}"
        )
    except Exception:
        traceback.print_exc()


def _create_algo_broker_stop(trade_id: str, osi_symbol: str, qty: int,
                              entry_price: float) -> None:
    """Place initial broker-native stop for a model001 entry. Tracks the
    cascade tracker's current effective floor (see effective_floor_pct).
    NO-OP in paper mode (paper account rejects StopOrder)."""
    if not _broker_stops_enabled():
        return
    if qty <= 0 or entry_price <= 0 or not trade_id:
        return
    # H10 fix (2026-05-13 audit): the reattach path
    # (_resync_algo_broker_stop_after_cut) used to call this with
    # `osi_symbol=""` when the prior manager had been removed by a
    # concurrent tick. BrokerStopManager(osi="") then placed a stop
    # against an empty contract, IBKR returned a confusing error, and
    # the runner was left with NO protection. Refuse here.
    if not osi_symbol:
        print(f"[_create_algo_broker_stop] REFUSED for trade={trade_id}: "
              f"empty OSI (likely concurrent manager removal — runner "
              f"would be left unprotected).")
        try:
            from project003 import reliability as _rel
            _rel.alert(
                "WARN", "broker_stop_empty_osi",
                f"Refused to create broker stop with empty OSI for "
                f"trade={trade_id} (likely a concurrent reattach race). "
                f"Runner has no stop protection until next tick.",
                trade_id=trade_id, qty=qty, entry_price=entry_price,
            )
        except Exception:
            pass
        return
    # T1.5: sentinel-reservation pattern (mirrors restore_broker_stop +
    # _create_manual_broker_stop). Reserve under state_lock, build mgr
    # outside lock (IBKR network call), commit/release under lock.
    with _state.state_lock:
        if trade_id in _state.broker_stop_managers:
            return  # already placed — don't double-place
        _state.broker_stop_managers[trade_id] = "PLACING"
    try:
        from project003.positions.broker_stop_manager import BrokerStopManager
        from project003.models.series_00.model001.cascade_exit import HARD_STOP_PCT
    except Exception:
        with _state.state_lock:
            if _state.broker_stop_managers.get(trade_id) == "PLACING":
                _state.broker_stop_managers.pop(trade_id, None)
        traceback.print_exc()
        return
    try:
        initial = round(max(entry_price * (1.0 - float(HARD_STOP_PCT)), 0.05), 2)
        mgr = BrokerStopManager(
            owner="model001",
            trade_id=trade_id,
            osi=osi_symbol,
            qty=int(qty),
            on_fill=_on_algo_broker_stop_fill,
        )
        mgr.sync(target_stop_price=initial)
        with _state.state_lock:
            _state.broker_stop_managers[trade_id] = mgr
    except Exception:
        with _state.state_lock:
            if _state.broker_stop_managers.get(trade_id) == "PLACING":
                _state.broker_stop_managers.pop(trade_id, None)
        traceback.print_exc()


def _resync_algo_broker_stop_after_cut(trade_id: str, new_qty: int,
                                        entry_price: float) -> None:
    """Called after the cascade's PROTECT-cut sells some contracts. The
    existing broker stop was sized for the original qty; we need a new one
    sized for the runner. Cancel + place fresh. NO-OP in paper mode.

    T1.5: pop happens under state_lock so a concurrent restore/create
    can't observe the in-between empty state and double-place.
    """
    if not _broker_stops_enabled():
        return
    if not trade_id or new_qty <= 0:
        return
    with _state.state_lock:
        old_mgr = _state.broker_stop_managers.pop(trade_id, None)
    if old_mgr is not None and old_mgr != "PLACING":
        try: old_mgr.cancel()
        except Exception: traceback.print_exc()
    # Floor will be set via _sync_broker_stops on the next reconcile tick;
    # initial placement uses the current cascade floor if accessible.
    old_osi = getattr(old_mgr, "osi", "") if (old_mgr and old_mgr != "PLACING") else ""
    _create_algo_broker_stop(
        trade_id=trade_id, osi_symbol=old_osi,
        qty=int(new_qty), entry_price=float(entry_price),
    )


def _on_algo_broker_stop_fill(payload: dict) -> None:
    """Called when a model001 broker-native stop fires. Mirrors the
    bookkeeping that scheduler._execute_exit's success path runs:
      1. Registry: record_partial_close (decrement)
      2. Algo paper_bp: += slice_pnl_dollar (compounding tracker)
      3. trade_log.db: record_trade_close (model="model001")
      4. Mark cascade tracker closed + clear cascade_active.json
      5. Reset scheduler _state.position state
      6. Remove manager
    """
    try:
        from project003.positions import record_partial_close
        from project003.broker.trade_logger import get_trade_log_db
        from project003.models.series_00.model001 import get_scheduler
        import project003.config as _cfg
        import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI

        tid = payload.get("trade_id")
        osi = payload.get("osi")
        qty = int(payload.get("qty") or 0)
        fill_price = float(payload.get("price") or 0.0)

        sched = get_scheduler()
        entry = float(getattr(sched, "_entry_price", 0.0) or 0.0)
        slice_pnl_dollar = (
            (fill_price - entry) * qty * 100.0 if entry > 0 else 0.0
        )

        # 1. Registry
        try:
            record_partial_close(
                broker="ibkr", osi_symbol=osi,
                qty_closed=qty, exit_price=fill_price,
            )
        except Exception:
            traceback.print_exc()

        # 2. trade_log close row
        try:
            tlog = get_trade_log_db()
            now_iso = _dt.datetime.now(_ZI("America/New_York")).isoformat()
            tlog.record_trade_close(
                trade_id=tid,
                exit_time=now_iso,
                exit_price=fill_price,
                exit_reason="broker_stop_fired",
                exit_mid=fill_price,
                exit_bid=fill_price,
                exit_ask=fill_price,
                pnl_dollar=slice_pnl_dollar,
                pnl_pct=((fill_price - entry) / entry * 100.0) if entry > 0 else 0.0,
                paper_mode=0 if getattr(_cfg, "IBKR_LIVE", False) else 1,
                paper_bp_after=None,
            )
        except Exception:
            traceback.print_exc()

        # 4. Cascade + 5. scheduler state reset
        try:
            engine = None
            try:
                from project003.data import market_stream
                engine = market_stream.get_model001_engine()
            except Exception:
                pass
            if engine is not None:
                tr = getattr(engine, "_exit_tracker", None)
                if tr is not None:
                    tr._closed = True
                try: engine._clear_cascade_state_file()
                except Exception: pass
                try: engine.on_exit_complete()
                except Exception: pass
            # T1.5: this callback runs on the ib_insync worker thread.
            # A concurrent submit_exit on the model thread may be mid-
            # flight (PENDING_SELL → CLOSED transition). Mutating
            # scheduler identity off-lock can clear state from under it
            # and cause the cascade to re-fire a no-op SELL. Wrap in the
            # scheduler's own lock so the transitions interleave safely.
            # _position_active uses the property setter which clears the
            # identity itself, so the explicit assignments below are
            # belt-and-suspenders; the lock makes them ordered.
            with sched._lock:
                sched._position_active = False
                sched._active_osi = None
                sched._active_trade_id = None
                sched._active_direction = None
                sched._entry_price = 0.0
                sched._contracts = 0
        except Exception:
            traceback.print_exc()

        # 6. Manager
        with _state.state_lock:
            _state.broker_stop_managers.pop(tid, None)

        print(
            f"[STOP-FILL] model001 {tid[:8] if tid else ''} {osi} "
            f"qty={qty} @ ${fill_price:.2f} pnl=${slice_pnl_dollar:+.2f}"
        )
    except Exception:
        traceback.print_exc()
