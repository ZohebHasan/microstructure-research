"""Public order API: entry, exit, disaster stop, cancel.

This is the layer the allocator + manual desk call into. Everything
below is private:
  - `pricing.py` does the math
  - `negotiation.py` runs the IBKR ladder
  - `account.py`, `contracts.py` query IBKR state

What lives here:
  - `execute_entry` / `execute_exit` — the marshalled public entry
    points. Pre-flight checks (read-only mode, ownership, broker-flat
    safety), audit-trail bookkeeping (`order_verifier`), then route to
    `_ibkr_place_and_negotiate` (or `_ibkr_place_market` for the
    market style).
  - `_register_entry_fills` / `_register_exit_fills` — write
    successful fills to the position registry. Entry path is the
    orphan-risk hotspot: a confirmed broker fill that fails to record
    is the worst-case failure mode the system has, so the registry
    write is the LAST step and any failure raises an alert + appends to
    `orphan_fills.jsonl`.
  - `place_disaster_stop` / `cancel_order` — adjacent helpers used by
    `BrokerStopManager` and operator-triggered cancels.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

from project003.broker.account import get_option_position
from project003.broker.contracts import _make_option_contract
from project003.broker.ib_call import _ib_call
from project003.broker.ib_client import _get_ib_client
from project003.broker.negotiation import (
    FillResult,
    _ibkr_place_and_negotiate,
    _ibkr_place_market,
)
from project003.broker.order_invariant import _place_option_order
from project003.broker.pricing import (
    _compute_entry_try_price,
    _exit_urgency,
    _get_fair_value_limit,
)

log = logging.getLogger("project003.services")


def execute_entry(
    osi_symbol: str,
    contracts: int = 0,
    bid: float = 0.0,
    ask: float = 0.0,
    *,
    owner: str,
    trade_id: str,
) -> list[FillResult]:
    """Marshalled to the ib-worker thread — ib_insync's placeOrder must
    run on the loop that owns the IB connection or it raises 'event
    loop already running' / 'no current event loop'.

    `owner` and `trade_id` are required: every position created here is
    written to the position registry so reconcilers / orphan-discovery
    know who owns it.
    """
    if contracts <= 0:
        return []

    # F-GTW-009: refuse early when the gateway is in read-only mode.
    try:
        from project003.data.l2_stream import get_l2_stream
        if bool(getattr(get_l2_stream(), "_read_only_mode", False)):
            log.error("execute_entry refused: IBKR gateway is read-only")
            return [FillResult(
                broker="ibkr", success=False, error="gateway_read_only",
            )]
    except Exception:
        log.exception("read_only_mode pre-flight check failed")

    # Order Verifier: record intent BEFORE the broker call so any
    # failure (timeout, reject, hung PendingSubmit) is observed
    # independently of the caller's success-claim.
    audit_id = None
    try:
        from project003.order_verifier import record_intent
        audit_id = record_intent(
            owner=owner, intent="ENTRY", side="BUY",
            osi_symbol=osi_symbol, qty=contracts,
            limit_price=ask, trade_id=trade_id,
        )
    except Exception:
        log.exception("order_verifier record_intent failed (non-fatal)")

    def _inner():
        try_price = _compute_entry_try_price(bid, ask)
        return [_ibkr_place_and_negotiate(
            osi_symbol=osi_symbol, qty=contracts,
            action="BUY",
            try_price=try_price, aggressive_price=ask,
            audit_id=audit_id,
        )]

    try:
        results = _ib_call(_inner)
    except Exception as e:
        log.error("execute_entry failed for %s: %s", osi_symbol, e)
        if audit_id is not None:
            try:
                from project003.order_verifier import record_terminal
                record_terminal(audit_id, "REJECTED", error=f"_ib_call: {e}")
            except Exception:
                pass
        return [FillResult(broker="ibkr", success=False, error=str(e))]

    if audit_id is not None:
        try:
            from project003.order_verifier import record_terminal
            successful = [f for f in results if getattr(f, "success", False)]
            total_filled = sum(int(getattr(f, "filled_qty", 0) or 0)
                               for f in successful)
            avg_px = None
            if total_filled > 0:
                avg_px = sum(
                    int(getattr(f, "filled_qty", 0) or 0)
                    * float(getattr(f, "filled_price", 0) or 0)
                    for f in successful
                ) / total_filled
            if total_filled == 0:
                err = "; ".join(getattr(f, "error", "") or "no_fill"
                                for f in results)
                record_terminal(audit_id, "REJECTED", error=err[:200])
            elif total_filled < contracts:
                record_terminal(audit_id, "PARTIAL_FILLED",
                                filled_qty=total_filled,
                                avg_fill_price=avg_px)
            else:
                record_terminal(audit_id, "FILLED",
                                filled_qty=total_filled,
                                avg_fill_price=avg_px)
        except Exception:
            log.exception("order_verifier record_terminal failed (non-fatal)")

    _register_entry_fills(results, owner=owner,
                          trade_id=trade_id, osi=osi_symbol)
    return results


def execute_entry_parallel(
    osi_symbol: str,
    contracts: int = 0,
    bid: float = 0.0,
    ask: float = 0.0,
    on_fill: Optional[Callable[[FillResult], None]] = None,
    on_step: Optional[Callable[[dict], None]] = None,
    *,
    owner: str,
    trade_id: str,
) -> list[FillResult]:
    """Parallel entry firing.

    `owner` / `trade_id` are required so every successful fill is
    written to the position registry, tagged with the originating
    subsystem.
    """
    if contracts <= 0:
        return []

    def _inner():
        try_price = _compute_entry_try_price(bid, ask)
        return _ibkr_place_and_negotiate(
            osi_symbol, contracts, "BUY",
            try_price, ask, False, on_step,
        )

    try:
        fill = _ib_call(_inner)
    except Exception as e:
        log.error("execute_entry_parallel failed for %s: %s", osi_symbol, e)
        fill = FillResult(broker="ibkr", success=False, error=str(e))

    _register_entry_fills([fill], owner=owner,
                          trade_id=trade_id, osi=osi_symbol)

    if on_fill:
        try:
            on_fill(fill)
        except Exception:
            log.exception("Entry fill callback failed for %s", fill.broker)
    return [fill]


def _register_entry_fills(
    fills: list[FillResult], *, owner: str, trade_id: str, osi: str,
) -> None:
    """Write successful entry fills to the position registry.

    INVARIANT: every successful broker fill MUST land in the registry.
    Prior to 2026-05-13 this function swallowed registry failures with
    `log.exception` and returned silently — that's how today's model002
    orphan went invisible for 22 minutes (the broker had it, the
    registry didn't, and `success=True` was returned to the caller).
    See F-DB-003 / F-GTW-003 / F-OBS-002.

    On failure we now:
      1. Fire a CRIT alert via `reliability.alert` (push channel).
      2. Append the raw fill payload to `runtime/orphan_fills.jsonl`
         so operators have a recovery trail.
      3. Raise the exception. Caller is responsible for treating the
         entry as failed — but the broker fill happened, so the
         orphan-scan + divergence detector are the second line of
         defense.
    """
    try:
        from project003.positions import record_open
    except Exception:
        log.exception("position registry import failed")
        _alert_orphan_fills(fills, owner=owner, trade_id=trade_id,
                            osi=osi, reason="registry_import_failed")
        raise
    # F46: a broker fill landed — bump the last-fill timestamp so
    # get_settled_cash forces a fresh IBKR snapshot before the next
    # position-size gate runs.
    if any(getattr(f, "success", False) and getattr(f, "filled_qty", 0) > 0
           for f in fills):
        try:
            from project003.broker import services as _svc
            _svc.mark_fill_observed()
        except Exception:
            pass
    for f in fills:
        if not f or not getattr(f, "success", False):
            continue
        qty = int(getattr(f, "filled_qty", 0) or 0)
        price = float(getattr(f, "filled_price", 0.0) or 0.0)
        if qty <= 0 or price <= 0:
            continue
        try:
            record_open(
                owner=owner, trade_id=trade_id,
                broker=getattr(f, "broker", "ibkr"),
                osi_symbol=osi, qty=qty, avg_price=price,
            )
        except Exception as exc:
            log.exception("registry record_open failed for %s", osi)
            _alert_orphan_fills(
                [f], owner=owner, trade_id=trade_id, osi=osi,
                reason=f"record_open_raised:{type(exc).__name__}",
            )
            raise


def _alert_orphan_fills(
    fills: list, *, owner: str, trade_id: str, osi: str, reason: str,
) -> None:
    """CRIT alert + append to `orphan_fills.jsonl` for any fill that we
    know landed at the broker but did NOT make it into the registry."""
    try:
        from project003 import reliability as _rel
        _rel.alert(
            "CRIT", "registry_write_failed",
            "broker fill confirmed but registry write failed — orphan risk",
            owner=owner, trade_id=trade_id, osi_symbol=osi,
            reason=reason, fill_count=len(fills),
        )
    except Exception:
        log.exception("CRIT alert for orphan fill itself failed")
    try:
        import json
        from pathlib import Path
        from datetime import datetime, timezone
        orphan_path = Path("project003/runtime/orphan_fills.jsonl")
        orphan_path.parent.mkdir(parents=True, exist_ok=True)
        with orphan_path.open("a") as fp:
            for f in fills:
                fp.write(json.dumps({
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "owner": owner, "trade_id": trade_id,
                    "osi_symbol": osi,
                    "broker": getattr(f, "broker", "ibkr"),
                    "filled_qty": int(getattr(f, "filled_qty", 0) or 0),
                    "filled_price": float(getattr(f, "filled_price", 0.0) or 0.0),
                    "order_id": getattr(f, "order_id", None),
                    "reason": reason,
                }) + "\n")
    except Exception:
        log.exception("appending orphan fill to jsonl failed")


def make_accounting_step_recorder(trade_id: str, department: str = "manual"):
    from project003.broker.accounting import TradeRecorder
    recorder = TradeRecorder(department, trade_id, "", "")

    def on_step(step_data: dict):
        recorder.record_negotiation_step(step_data)

    return on_step, recorder


def execute_exit(
    osi_symbol: str,
    contracts: int = 0,
    bid: float = 0.0,
    ask: float = 0.0,
    exit_pct: float = 100.0,
    execution_style: str = "limit",
    exit_reason: str = "",
    on_step: Optional[Callable[[dict], None]] = None,
    *,
    owner: str,
) -> list[FillResult]:
    """Marshalled to the ib-worker thread.

    `owner` is required. The broker layer refuses to fire a SELL on a
    position the caller doesn't own per the position registry — that's
    the invariant that prevents the manual side from closing the
    algo's trade out from under it (or vice versa).
    """
    # F-GTW-009: read-only gateway pre-flight (same logic as execute_entry).
    try:
        from project003.data.l2_stream import get_l2_stream
        if bool(getattr(get_l2_stream(), "_read_only_mode", False)):
            log.error("execute_exit refused: IBKR gateway is read-only "
                      "(owner=%s osi=%s)", owner, osi_symbol)
            return [FillResult(
                broker="ibkr", success=False, error="gateway_read_only",
            )]
    except Exception:
        log.exception("read_only_mode pre-flight check failed")

    # F-BRK-001 (2026-05-15 cash-test): cancel any working SELL on this
    # OSI before placing a new one. The retry path was stacking exits
    # — IBKR's cash-account risk engine saw N pending sells on a long-1
    # position and rejected the later ones as naked-short attempts
    # (Error 201 "Available Funds insufficient"). After cancelling we
    # give IBKR a beat to process before submitting the fresh sell.
    try:
        from project003.broker.ib_client import _get_ib_client

        def _cancel_working_sells():
            ib = _get_ib_client()
            cancelled = 0
            for t in list(ib.openTrades()):
                tc = t.contract
                local = (getattr(tc, "localSymbol", "") or "").replace(" ", "")
                if local != osi_symbol:
                    continue
                if t.order.action != "SELL":
                    continue
                if t.orderStatus.status in (
                    "Filled", "Cancelled", "ApiCancelled", "Inactive",
                ):
                    continue
                try:
                    ib.cancelOrder(t.order)
                    cancelled += 1
                except Exception:
                    pass
            if cancelled:
                ib.sleep(0.3)  # let IBKR digest before next placement
            return cancelled

        # C8 invariant: every _ib_call inside execute_exit uses
        # _force=True so a panicked SELL is never blocked by the
        # circuit breaker — same as the main place call below.
        _ib_call(_cancel_working_sells, _timeout=4.0, _force=True)
    except Exception:
        log.exception("pre-exit cancel-working-sells failed (non-fatal)")

    mid = round((bid + ask) / 2, 2)
    style = str(execution_style or "limit").lower()
    urgency = _exit_urgency(exit_reason)

    audit_id = None
    try:
        from project003.order_verifier import record_intent
        audit_id = record_intent(
            owner=owner, intent="EXIT", side="SELL",
            osi_symbol=osi_symbol, qty=contracts,
            limit_price=bid, trade_id=exit_reason,
        )
    except Exception:
        log.exception("order_verifier record_intent (exit) failed (non-fatal)")

    # Ownership check.
    try:
        from project003.positions import get_owner_of, validate_owner
        validate_owner(owner)
        registered = get_owner_of("ibkr", osi_symbol)
        if registered is not None and registered != owner:
            log.error(
                "OWNERSHIP MISMATCH: %s tried to SELL %s but registry "
                "says owner=%s. Refusing exit.",
                owner, osi_symbol, registered,
            )
            if audit_id is not None:
                try:
                    from project003.order_verifier import record_terminal
                    record_terminal(audit_id, "REJECTED",
                                    error=f"ownership_mismatch:{registered}")
                except Exception:
                    pass
            return [FillResult(
                broker="ibkr", success=False,
                error=f"ownership_mismatch:{registered}",
            )]
    except ValueError:
        if audit_id is not None:
            try:
                from project003.order_verifier import record_terminal
                record_terminal(audit_id, "REJECTED",
                                error=f"unknown_owner:{owner}")
            except Exception:
                pass
        raise
    except Exception:
        log.exception("registry ownership check failed for %s", osi_symbol)

    # Long-only safety net: account is BUY-to-open + SELL-to-close only.
    # Naked short is not permitted — IBKR rejects with Error 201 ("no
    # trading permissions for this options strategy") if we issue a
    # SELL on a contract the broker holds 0 of, because IBKR interprets
    # it as opening a short. This guards the system from issuing any
    # such order even when local state has gone stale (e.g. a prior
    # failed exit left the registry showing qty=N while IBKR has 0).
    try:
        broker_pos = get_option_position(osi_symbol)
        broker_qty = int(broker_pos.get("qty", 0) or 0)
        if broker_qty <= 0:
            log.error(
                "BROKER FLAT: %s tried to SELL %s but IBKR holds qty=%d. "
                "Refusing exit (would be classified as naked short by IBKR).",
                owner, osi_symbol, broker_qty,
            )
            try:
                from project003.positions import record_close
                record_close(broker="ibkr", osi_symbol=osi_symbol,
                             exit_price=0.0)
            except Exception:
                log.exception("registry reconcile after BROKER FLAT failed")
            return [FillResult(
                broker="ibkr", success=False,
                error="broker_flat_no_long_to_close",
            )]
    except Exception:
        log.exception("broker-position safety check failed for %s", osi_symbol)

    if urgency == "critical":
        try_price = bid
        log.info("CRITICAL EXIT (adverse momentum): straight to bid $%.2f (%s)",
                 bid, exit_reason)
    elif style != "market":
        fv = _get_fair_value_limit(osi_symbol)
        if fv and fv > 0:
            try_price = round(min(fv, mid), 2)
            log.info("Exit FV-guided: FV=$%.2f mid=$%.2f bid=$%.2f → start=$%.2f (%s, %s)",
                     fv, mid, bid, try_price, exit_reason, urgency)
        else:
            try_price = mid
            log.info("Exit no FV available: start at mid=$%.2f (%s)",
                     mid, exit_reason)
    else:
        try_price = mid

    qty = int(contracts * (exit_pct / 100.0))
    if qty <= 0:
        return []

    def _inner():
        if style == "market":
            return _ibkr_place_market(
                osi_symbol, qty, "SELL", bid, on_step=on_step,
                audit_id=audit_id,
            )
        return _ibkr_place_and_negotiate(
            osi_symbol, qty, "SELL",
            try_price, bid, True, on_step, urgency,
            audit_id=audit_id,
        )

    try:
        # Inner exit chase can run 30s (limit-reprice loop) + 5s
        # (market-fallback wait) = ~35s worst case before returning a
        # fill. Outer gate has to be larger or we kill the fallback.
        # C8 fix: SELL-to-close MUST bypass the circuit breaker.
        # The breaker can open during the exact gateway hiccup that
        # caused the prior failures — but we must NEVER block a panic
        # exit. Closing a position is always safer than holding it; the
        # breaker is there to protect entries from cascading bad reads.
        results = [_ib_call(_inner, _timeout=60.0, _force=True)]
    except Exception as e:
        log.error("execute_exit failed for %s: %s", osi_symbol, e)
        if audit_id is not None:
            try:
                from project003.order_verifier import record_terminal
                record_terminal(audit_id, "REJECTED", error=f"_ib_call: {e}")
            except Exception:
                pass
        return [FillResult(broker="ibkr", success=False, error=str(e))]

    if audit_id is not None:
        try:
            from project003.order_verifier import record_terminal
            successful = [f for f in results if getattr(f, "success", False)]
            total_filled = sum(int(getattr(f, "filled_qty", 0) or 0)
                               for f in successful)
            avg_px = (sum(int(getattr(f, "filled_qty", 0) or 0)
                          * float(getattr(f, "filled_price", 0) or 0)
                          for f in successful) / total_filled) \
                      if total_filled else None
            if total_filled == 0:
                err = "; ".join(getattr(f, "error", "") or "no_fill"
                                for f in results)
                record_terminal(audit_id, "REJECTED", error=err[:200])
            elif total_filled < contracts:
                record_terminal(audit_id, "PARTIAL_FILLED",
                                filled_qty=total_filled,
                                avg_fill_price=avg_px)
            else:
                record_terminal(audit_id, "FILLED",
                                filled_qty=total_filled,
                                avg_fill_price=avg_px)
        except Exception:
            log.exception("order_verifier record_terminal (exit) failed")

    _register_exit_fills(results, osi=osi_symbol, owner=owner,
                          trade_id=exit_reason)
    return results


def _register_exit_fills(fills: list[FillResult], *, osi: str,
                          owner: str = "?",
                          trade_id: str = "?") -> None:
    """Write successful exit fills to the registry (decrement / close).

    H11 fix (2026-05-13 audit): mirror the entry-side handling. If the
    broker confirmed the exit fill but the registry write fails, the
    registry shows a phantom open row while IBKR has the position
    closed. The orphan-scanner could then trigger automatic-close
    against nothing, or the allocator's claim accounting would diverge
    from broker reality.

    On failure: write to `orphan_fills.jsonl` and CRIT-alert the
    operator. The fill IS real — operator must reconcile the registry
    manually.
    """
    try:
        from project003.positions import record_partial_close
    except Exception:
        log.exception("position registry import failed")
        return
    failures: list = []
    for f in fills:
        if not f or not getattr(f, "success", False):
            continue
        qty = int(getattr(f, "filled_qty", 0) or 0)
        price = float(getattr(f, "filled_price", 0.0) or 0.0)
        if qty <= 0:
            continue
        try:
            record_partial_close(
                broker=getattr(f, "broker", "ibkr"),
                osi_symbol=osi, qty_closed=qty, exit_price=price,
            )
        except Exception:
            log.exception("registry record_partial_close failed for %s", osi)
            failures.append(f)
    if failures:
        _alert_orphan_fills(
            failures, owner=owner, trade_id=trade_id, osi=osi,
            reason="exit_registry_write_failed",
        )


def place_disaster_stop(
    *,
    osi_symbol: str,
    qty: int,
    stop_price: float,
    client_order_id: Optional[str] = None,
):
    """Place a broker-native IBKR StopOrder (SELL, openClose='C') at
    the given stop price. Returns the ib_insync Trade object so the
    caller can subscribe to fill events.

    Used by BrokerStopManager. Caller is responsible for tracking the
    Trade and cancelling on exit.

    Marshalled to the ib-worker thread.
    """
    if qty <= 0 or stop_price <= 0:
        raise ValueError("qty and stop_price must be positive")

    def _inner():
        ib = _get_ib_client()
        contract = _make_option_contract(osi_symbol)
        if not (hasattr(contract, "conId") and contract.conId > 0):
            qualified = ib.qualifyContracts(contract)
            if qualified:
                contract = qualified[0]

        from project003.broker.option_orders import sell_to_close_stop
        order = sell_to_close_stop(qty, stop_price)
        trade = _place_option_order(ib, contract, order)
        return trade

    return _ib_call(_inner)


def cancel_order(order_id: str) -> bool:
    """Marshalled to the ib-worker thread."""
    if not order_id:
        return False

    def _inner():
        ib = _get_ib_client()
        for trade in ib.openTrades():
            if str(trade.order.orderId) == order_id:
                ib.cancelOrder(trade.order)
                return True
        return False

    try:
        return _ib_call(_inner)
    except Exception as e:
        log.error("Failed to cancel order %s: %s", order_id, e)
        return False
