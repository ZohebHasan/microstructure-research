"""Live-trade reconciler (2-second loop).

The background defence layer: polls IBKR for the true option position,
repairs local `_state.position` drift, confirms or rejects unconfirmed
orders, ratchets the broker-side stops, times out abandoned in-flight
entries, and cleans up phantom registry rows that IBKR no longer shows.

Divergence DETECTION (alerts when IBKR / registry / scheduler /
allocator views disagree) is owned by `services/periodic_reconcile.py`
— that's the single canonical alert source for state divergence.

`_reconciliation_worker` is the loop `app.py` spawns.
"""
from __future__ import annotations

import time
import traceback
from typing import Optional

from project003.lifecycle import state as _state
from project003.lifecycle import pending_orders as _pending
from project003.lifecycle.position import set_local_position, reset_local_position
from project003.services.formatters import live_option_mid
from project003.services.orphan_scanner import (
    _orphan_scan_state,
    scan_for_orphans,
)
from project003.lifecycle.broker_stops import _sync_broker_stops

# Maximum wall-clock seconds an entry can sit in "inflight" before we
# treat it as abandoned. Lifted from app.py during the Phase 11
# untangle — this is the only call site.
_ENTRY_INFLIGHT_TIMEOUT = 120.0  # 2 minutes


def _reconcile_live_position():
    from project003.broker.services import get_option_position

    with _state.state_lock:
        local_trade_id = _state.position.get("trade_id")
        local_symbol = _state.position.get("option_symbol")
        local_direction = _state.position.get("direction")
        inflight = _state.entry_state["inflight"]
        local_active = _state.position["active"]

    # While an entry is in flight, the entry's on_fill callback is the
    # authoritative writer of `_state.position`. The reconciler used to race here:
    # it would query IBKR (which sees the fill within ~50ms), call
    # set_local_position with qty=N, then on_fill would call
    # _apply_incremental_entry_fill which ADDS qty=N → contracts_broker
    # ended up doubled (caller-visible: _state.position dict shows 2× the actual
    # broker qty for a few seconds until the next reconcile tick syncs it
    # back). Easiest fix: defer reconciliation while inflight is set. The
    # _run_entry_job clears the flag in its finally block, so we resume
    # within the same trade lifecycle.
    if inflight:
        return

    # Manual trade journal is dismantled; reconciler operates entirely
    # off `_state.position` (the source of truth post-dismantle).
    trade_id = local_trade_id
    option_symbol = local_symbol
    direction = local_direction
    if not trade_id or not option_symbol:
        if local_active:
            _maybe_recover_position_state(force=True)
            return
        # No active manual journal entry. Run a passive orphan scan against
        # the _state.position registry — anything IBKR holds that no owner has
        # claimed gets logged + surfaced via /api/positions/orphans for the
        # UI badge. No auto-claim: adoption is operator-driven.
        scan_for_orphans()
        return

    ibkr_pos = get_option_position(option_symbol)
    contracts_broker = int(ibkr_pos.get("qty", 0) or 0)
    total_contracts = contracts_broker

    signature = (trade_id, contracts_broker)
    if _state.reconcile_state["last_trade_id"] != trade_id:
        _state.reconcile_state["last_trade_id"] = trade_id
        _state.reconcile_state["last_signature"] = None
        _state.reconcile_state["flat_checks"] = 0

    if total_contracts <= 0:
        _state.reconcile_state["flat_checks"] += 1
        if _state.reconcile_state["flat_checks"] < 2:
            return
        reset_local_position()
        # Unlock re-entry: previous trade is confirmed flat on both brokers
        from project003.broker.strategy import reset_trade_lock
        reset_trade_lock()
        # Reset orphan scan throttle so next cycle picks up any remaining positions
        _orphan_scan_state["last_scan"] = 0.0
        return

    _state.reconcile_state["flat_checks"] = 0

    weighted_cost = float(ibkr_pos.get("avg_price", 0.0) or 0.0) * contracts_broker
    avg_price = round(weighted_cost / total_contracts, 4) if weighted_cost > 0 else 0.0
    current_price = (
        live_option_mid(option_symbol)
        or float(ibkr_pos.get("last_price", 0.0) or 0.0)
        or avg_price
    )
    set_local_position(
        trade_id=trade_id,
        direction=direction,
        option_symbol=option_symbol,
        avg_price=avg_price,
        contracts_broker=contracts_broker,
        current_price=current_price,
    )

    if _state.reconcile_state["last_signature"] != signature:
        _state.reconcile_state["last_signature"] = signature


def _maybe_recover_position_state(force: bool = False) -> bool:
    # Manual trade journal is dismantled — recovery used to rebuild
    # local _state.position from the active journal record. Without a
    # journal, the recover path has no source of truth to work from, so
    # it is a no-op. Operators recover positions via the orphan-scan UI
    # adoption flow instead.
    now = time.time()
    with _state.state_lock:
        if _state.position["active"] and not force:
            return False
        if _state.entry_state["inflight"]:
            return False
        if not force and (now - _state.recovery_state["last_attempt"] < 5.0):
            return False
        _state.recovery_state["last_attempt"] = now
    return False


def _mark_entry_inflight(direction: str, option_symbol: str, trade_id: str):
    with _state.state_lock:
        _state.entry_state.update(
            inflight=True,
            trade_id=trade_id,
            direction=direction,
            option_symbol=option_symbol,
            started_at=time.time(),
        )


def _clear_entry_inflight():
    with _state.state_lock:
        _state.entry_state.update(
            inflight=False,
            trade_id=None,
            direction=None,
            option_symbol=None,
            started_at=0.0,
        )


def _check_entry_inflight_timeout() -> bool:
    """If entry has been inflight for too long, force-clear it.

    Returns True if a stale inflight was cleared.
    """
    with _state.state_lock:
        if not _state.entry_state["inflight"]:
            return False
        started = _state.entry_state["started_at"]
        if started <= 0:
            return False
        elapsed = time.time() - started
        if elapsed < _ENTRY_INFLIGHT_TIMEOUT:
            return False
        stale_trade_id = _state.entry_state.get("trade_id")
        stale_symbol = _state.entry_state.get("option_symbol")
        stale_direction = _state.entry_state.get("direction") or "long"

    print(f"[INFLIGHT TIMEOUT] Entry inflight for {elapsed:.0f}s — force-clearing "
          f"(trade={stale_trade_id}, symbol={stale_symbol})")
    _clear_entry_inflight()

    # Check if broker actually has _state.position from this stale entry
    if stale_symbol:
        try:
            _verify_broker_fill_after_failure(
                stale_trade_id or "unknown",
                stale_direction,
                stale_symbol,
            )
        except Exception:
            traceback.print_exc()
    return True


def _reconciliation_worker():
    # T1.5: `_check_position_divergence` removed — it duplicated the
    # IBKR-vs-registry alert path that `services/periodic_reconcile.py`
    # already owns (and that one checks scheduler + allocator state too).
    # Operator now gets ONE alert source per divergence instead of two.
    from project003 import reliability
    while not _state.reconcile_stop_event.is_set():
        try:
            reliability.reconcile_watchdog.tick()
            _check_entry_inflight_timeout()
            _pending.timeout_stale()
            _resolve_unconfirmed_orders()
            _reconcile_live_position()
            _sync_broker_stops()
            # `_cleanup_phantom_registry_rows` was deleted 2026-05-15.
            # Its job — detect "registry row exists but IBKR is flat" —
            # was duplicated (and done more carefully) by
            # `services/periodic_reconcile.py`. The phantom cleanup's
            # aggressive auto-delete caused the 2026-05-15 cash-test
            # orphan: a transient IBKR query failure looked the same
            # as "broker is flat", so it deleted real registry rows
            # for live positions. Single source of divergence detection
            # now lives in periodic_reconcile, which alerts (CRIT)
            # rather than auto-mutating state.
        except Exception:
            traceback.print_exc()
        _state.reconcile_stop_event.wait(2.0)


# `_cleanup_phantom_registry_rows` was deleted 2026-05-15 after the
# cash-test incident. It tried to auto-fix the same condition that
# `services/periodic_reconcile.py` already detects, but more
# aggressively (auto-delete instead of alert) and with a query path
# that couldn't tell "IBKR confirms zero" from "IBKR didn't answer".
# Single source of divergence detection now lives in periodic_reconcile.


def _resolve_unconfirmed_orders():
    """Check broker positions to confirm or reject unconfirmed orders.

    Registry-aware: `get_option_position(symbol)` returns the TOTAL qty
    IBKR holds for this OSI, including any contracts owned by the algo
    models. We subtract their registered qty before booking the rest as
    ours, otherwise an unconfirmed manual order would steal contracts
    that belong to model001 / model002. Mirrors the same pattern as
    `services/reconcile.verify_exit_closed`.
    """
    with _state.state_lock:
        unconfirmed = [
            dict(v) for v in _state.pending_orders.values()
            if v["status"] == "unconfirmed"
        ]
    if not unconfirmed:
        return

    from project003.broker.services import get_option_position
    try:
        from project003.positions import get_open_positions
        registry_rows = get_open_positions() or []
    except Exception:
        traceback.print_exc()
        registry_rows = []

    for order in unconfirmed:
        broker = order["broker"]
        symbol = order["symbol"]
        trade_id = order["trade_id"]
        try:
            pos = get_option_position(symbol)
            ibkr_qty = int(pos.get("qty", 0) or 0)
            avg = float(pos.get("avg_price", 0) or 0)

            # Subtract qty owned by OTHER owners (algo models) for this OSI.
            other_owners_qty = sum(
                int(r.get("qty") or 0)
                for r in registry_rows
                if r.get("osi_symbol") == symbol
                and r.get("owner") != "manual"
            )
            our_qty = max(0, ibkr_qty - other_owners_qty)

            if our_qty > 0:
                # IBKR holds more than other owners account for — the
                # difference is ours, fill is real.
                print(f"[RECONCILE] Unconfirmed {broker} order CONFIRMED: "
                      f"{our_qty} @ {avg} (ibkr={ibkr_qty}, "
                      f"other_owners={other_owners_qty})")
                _pending.update(trade_id, broker, "filled", price=avg,
                                direction=order.get("direction"))
                _apply_incremental_entry_fill(
                    direction=order["direction"],
                    osi_symbol=symbol,
                    broker=broker,
                    qty=our_qty,
                    fill_price=avg,
                    trade_id=trade_id,
                )
            elif ibkr_qty > 0 and other_owners_qty >= ibkr_qty:
                # IBKR's whole holding is accounted for by other owners;
                # nothing of ours actually filled. Don't book — let the
                # stale-pending timeout path mark this failed.
                print(f"[RECONCILE] Unconfirmed {broker} order for {symbol} "
                      f"shows IBKR qty={ibkr_qty} fully owned by other "
                      f"owners (sum={other_owners_qty}); skipping booking.")
        except Exception:
            traceback.print_exc()


def _apply_incremental_entry_fill(direction: str, osi_symbol: str, broker: str, qty: int, fill_price: float, trade_id: str):
    if qty <= 0 or fill_price <= 0:
        return

    with _state.state_lock:
        prev_qty = int(_state.position["contracts_broker"])
        prev_total = prev_qty
        prev_avg = float(_state.position["avg_price"]) if prev_total > 0 else 0.0

        new_qty = prev_qty + qty
        new_total = new_qty
        if new_total <= 0:
            return

        new_avg = ((prev_avg * prev_total) + (fill_price * qty)) / new_total
        _state.position.update(
            active=True,
            trade_id=trade_id,
            direction=direction,
            option_symbol=osi_symbol,
            avg_price=round(new_avg, 4),
            contracts_broker=new_qty,
            breakeven=round(new_avg, 4),
            current_price=round(fill_price, 4),
            pnl_pct=0.0,
        )


def _verify_broker_fill_after_failure(
    trade_id: str,
    direction: str,
    osi_symbol: str,
    on_fill_cb=None,
) -> bool:
    """After entry negotiation reports no fill, check IBKR directly."""
    from project003.broker.services import get_option_position

    try:
        pos = get_option_position(osi_symbol)
        qty = int(pos.get("qty", 0) or 0)
        avg = float(pos.get("avg_price", 0) or 0)
        if qty <= 0:
            return False
        _apply_incremental_entry_fill(
            direction=direction,
            osi_symbol=osi_symbol,
            broker="ibkr",
            qty=qty,
            fill_price=avg,
            trade_id=trade_id,
        )
        print(f"[POST-ENTRY VERIFY] Found {qty} contracts on ibkr for {osi_symbol} @ {avg} that SDK missed")
        return True
    except Exception:
        traceback.print_exc()
        return False
