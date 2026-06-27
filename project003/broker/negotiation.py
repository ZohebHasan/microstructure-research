"""IBKR order placement + repricing ladder.

Two entry points:
  - `_ibkr_place_and_negotiate` : limit order with FV-guided multi-step
    chase. In paper mode collapses to a single market order (paper IBKR's
    matching engine is deterministic, so the chase only produces stale
    Error 104/201 noise without improving fills).
  - `_ibkr_place_market` : market order. Used as the 30s exit-chase
    fallback and as the paper-mode entry/exit path.

The `FillResult` dataclass that callers receive lives here too — it's
exclusively produced by these two functions.

NOTE: these run *inside* the `_ib_call` worker thread. They take an `ib`
client from `_get_ib_client` directly; they do NOT marshal through
`_ib_call` themselves (that would deadlock — they're already on the
worker thread).
"""
from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass
from typing import Callable, Optional

from project003.broker.contracts import _make_option_contract
from project003.broker.ib_client import _get_ib_client
from project003.broker.order_invariant import _place_option_order
from project003.broker.pricing import (
    _build_negotiation_plan,
    _refresh_reference_prices,
    _resolve_step_price,
    _snap_nickel,
)

log = logging.getLogger("project003.services")


def _wait_for_terminal_after_cancel(ib, trade, timeout_s: float = 3.0
                                     ) -> str:
    """After `ib.cancelOrder()`, the cancel is asynchronous. The order
    can still FILL in the brief window before IBKR processes the
    cancel. The 2026-05-15 cash test produced an orphan via exactly
    this race: the chase loop declared timeout, sent cancelOrder, and
    returned `error=entry_timeout` 10ms later — but IBKR filled the
    order 200ms later. Our caller released the allocator claim, leaving
    a fill at IBKR with no registry row.

    Fix: after cancel, wait up to `timeout_s` for the trade to reach a
    terminal state (Filled / Cancelled / ApiCancelled / Inactive).
    Returns the final status string. The caller inspects this to decide
    "race-fill" (treat as success) vs "cancel confirmed" (zero_fill).
    """
    deadline = time.perf_counter() + timeout_s
    last_status = ""
    while time.perf_counter() < deadline:
        try:
            if trade.isDone():
                break
            last_status = str(getattr(trade.orderStatus, "status", "") or "")
            if last_status in ("Filled", "Cancelled", "ApiCancelled",
                                "Inactive"):
                break
        except Exception:
            pass
        ib.sleep(0.05)
    try:
        return str(getattr(trade.orderStatus, "status", last_status) or "")
    except Exception:
        return last_status


def _record_placed_safe(audit_id: Optional[int], trade) -> None:
    """Best-effort audit-row update with IBKR's order_id + perm_id.
    F-AUD-002 (2026-05-15): before this hook, `record_placed` was
    defined but never called — every audit row stayed with NULL
    `ibkr_perm_id`, so the verifier's drift check (which joins on
    perm_id) classified every IBKR open order as "outside audit"
    (HIGH alert). Now every successful placement updates the row so
    the verifier can match it back to its intent."""
    if audit_id is None or trade is None:
        return
    try:
        from project003.order_verifier import record_placed
        record_placed(
            audit_id,
            ibkr_order_id=int(getattr(trade.order, "orderId", 0) or 0)
                          or None,
            ibkr_perm_id=int(getattr(trade.order, "permId", 0) or 0)
                          or None,
        )
    except Exception:
        log.exception("record_placed failed (non-fatal)")


# ── Order results ──────────────────────────────────────────
@dataclass
class FillResult:
    broker: str
    success: bool
    order_id: Optional[str] = None
    filled_qty: int = 0
    filled_price: float = 0.0
    error: Optional[str] = None
    latency_ms: float = 0.0
    phase: str = ""
    unconfirmed: bool = False
    pending: bool = False


def _ibkr_place_and_negotiate(
    osi_symbol: str,
    qty: int,
    action: str,
    try_price: float,
    aggressive_price: float,
    is_exit: bool = False,
    on_step: Optional[Callable[[dict], None]] = None,
    urgency: str = "normal",
    audit_id: Optional[int] = None,
) -> FillResult:
    """Bounded multi-step limit order on IBKR from mid toward aggressive.

    Uses ib_insync's placeOrder + modifyOrder for repricing.
    Fill detection via ib_insync's order status events (synchronous).
    """
    t0 = time.perf_counter()
    ib = _get_ib_client()
    contract = _make_option_contract(osi_symbol)
    if not (hasattr(contract, 'conId') and contract.conId > 0):
        qualified = ib.qualifyContracts(contract)
        if qualified:
            contract = qualified[0]

    plan = _build_negotiation_plan(is_exit=is_exit, urgency=urgency)
    is_buy = action == "BUY"
    snapper = _snap_nickel
    current_try, current_aggressive = _refresh_reference_prices(
        osi_symbol, is_buy, try_price, aggressive_price, snapper
    )
    initial_price = _resolve_step_price(
        current_try, current_aggressive, plan[0][0], snapper,
    )
    last_submitted_price = initial_price
    last_phase = plan[0][2]
    _anchor_aggressive = current_aggressive

    # ── Paper mode (entries AND exits): no negotiation, take what we get ──
    # In live, the FV-guided ladder gets us better fills. In paper, IBKR's
    # matching engine is deterministic — the modifies just race fills and
    # produce Error 104/201 noise. Place ONE limit at the aggressive price
    # (ask for buys, bid for sells), wait, report whatever happens.
    import project003.config as _cfg
    is_paper = not getattr(_cfg, "IBKR_LIVE", False)
    if is_paper:
        from project003.broker.option_orders import (
            buy_to_open_market, sell_to_close_market,
        )
        order = (sell_to_close_market(qty) if is_exit
                 else buy_to_open_market(qty))
        leg = "EXIT" if is_exit else "ENTRY"
        ref = current_aggressive
        try:
            trade = _place_option_order(ib, contract, order)
            _record_placed_safe(audit_id, trade)
            log.info("IBKR PAPER %s %s %d × %s (MARKET)",
                     leg, action, qty, osi_symbol)
            # Wait for the order to be FULLY done (all qty filled) before
            # returning. Returning on first partial fill caused the
            # "ghost contract" bug: we'd clear the pending UI, IBKR kept
            # working on the rest in the background, and the 2nd fill
            # would silently land in the account ~seconds later — making
            # it look like a contract appeared from nowhere.
            PAPER_WAIT_S = 15.0
            deadline = time.perf_counter() + PAPER_WAIT_S
            t_loop_start = time.perf_counter()
            while time.perf_counter() < deadline:
                filled = int(trade.orderStatus.filled or 0)
                done = trade.isDone()
                if filled >= qty or done:
                    break
                ib.sleep(0.01 if (time.perf_counter() - t_loop_start) < 0.2 else 0.05)
            filled = int(trade.orderStatus.filled or 0)
            avg_price = float(trade.orderStatus.avgFillPrice or ref)
            latency = (time.perf_counter() - t0) * 1000
            if filled > 0:
                return FillResult(
                    broker="ibkr", success=True,
                    order_id=str(order.orderId),
                    filled_qty=filled, filled_price=avg_price,
                    latency_ms=round(latency, 1), phase="paper_market",
                )
            log.warning("IBKR PAPER %s TIMEOUT %ds (market order didn't fill)",
                        leg, int(PAPER_WAIT_S))
            try:
                ib.cancelOrder(order)
            except Exception:
                pass
            # F-NEG-001: wait for cancel terminal state — even paper
            # can race-fill in the cancel window.
            final_status = _wait_for_terminal_after_cancel(ib, trade,
                                                            timeout_s=3.0)
            filled = int(trade.orderStatus.filled or 0)
            if filled > 0:
                avg_price = float(trade.orderStatus.avgFillPrice or ref)
                latency = (time.perf_counter() - t0) * 1000
                log.warning("PAPER post-cancel RACE FILL — qty=%d "
                            "(final_status=%s)", filled, final_status)
                return FillResult(
                    broker="ibkr", success=True,
                    order_id=str(order.orderId),
                    filled_qty=filled, filled_price=avg_price,
                    latency_ms=round(latency, 1),
                    phase="paper_post_cancel_fill",
                )
            return FillResult(
                broker="ibkr", success=False,
                error="paper_timeout",
                latency_ms=round(latency, 1), phase="paper_timeout",
            )
        except Exception as e:
            log.exception("PAPER %s exception: %s", leg, e)
            latency = (time.perf_counter() - t0) * 1000
            return FillResult(
                broker="ibkr", success=False,
                error=f"paper_exception:{e}",
                latency_ms=round(latency, 1), phase="paper_error",
            )

    # ── Live mode: marketable limit at aggressive price ──
    # F-NEG-002 (2026-05-15): the multi-step FV-guided chase used to
    # live here. It was deleted after the cash-test orphan post-mortem
    # — every order-pipeline bug we hit (cancel-race orphan, Error 104
    # modify-spam, Error 201 retry-stacking) lived in or around that
    # ladder. The chase aimed to save ~half-spread (≈$2–5/contract);
    # the orphan cost ~$230. The math doesn't work.
    #
    # Replacement: ONE limit order at the aggressive price (ask for
    # buys, bid for sells). This is a "marketable limit" — fills
    # immediately against existing liquidity, price-capped (never
    # worse than the limit), no chase, no reprice, no cancel race.
    # For exits, if it doesn't fill within the wait window we fall
    # back to a market order (an unfilled exit is unacceptable; the
    # cascade-stop logic needs the close to actually happen).
    ENTRY_WAIT_S = 5.0   # if not filled by the aggressive limit in 5s,
                          # cancel + give up (signal is stale)
    EXIT_WAIT_S = 10.0   # tighter than the old 30s — if a marketable
                          # limit at the bid hasn't filled in 10s,
                          # liquidity is genuinely thin → market

    try:
        from project003.broker.option_orders import (
            buy_to_open_limit, sell_to_close_limit, sell_to_close_market,
        )
        # The builders bake openClose into the function name so a
        # caller can't construct an exit order with the wrong flag.
        order = (sell_to_close_limit(qty, current_aggressive) if is_exit
                 else buy_to_open_limit(qty, current_aggressive))
        trade = _place_option_order(ib, contract, order)
        _record_placed_safe(audit_id, trade)
        log.info("IBKR %s %d × %s @ %.2f (marketable %s)",
                 action, qty, osi_symbol, current_aggressive,
                 "bid" if is_exit else "ask")

        def _is_filled() -> bool:
            """True if the trade has any fill recorded. Looks at filled
            qty rather than just status because post-cancel modify
            attempts can flip status to Cancelled while the fill is
            still real."""
            try:
                if int(trade.orderStatus.filled or 0) >= qty:
                    return True
                if trade.orderStatus.status == "Filled":
                    return True
            except Exception:
                pass
            return False

        def _terminal_failure_reason() -> "str | None":
            """F47 (2026-05-14 audit): IBKR-side hard rejects (Error
            200 / 110 / 161 / 201 / 202, user-cancel) arrive via
            errorEvent + orderStatus rather than as Python exceptions.
            Returns a reason string when the trade is terminally
            failed AND NOT filled."""
            try:
                if _is_filled():
                    return None
                status = str(getattr(trade.orderStatus, "status", "") or "")
                if status in ("Cancelled", "ApiCancelled", "Inactive"):
                    for entry in reversed(list(getattr(trade, "log", []) or [])):
                        msg = str(getattr(entry, "message", "") or "")
                        code = getattr(entry, "errorCode", None)
                        if code or msg:
                            return f"ibkr_terminal:{status}:code={code}:{msg[:120]}"
                    return f"ibkr_terminal:{status}"
            except Exception:
                pass
            return None

        def _make_fill_result(phase):
            latency = (time.perf_counter() - t0) * 1000
            fp = trade.orderStatus.avgFillPrice or order.lmtPrice
            fq = int(trade.orderStatus.filled) or qty
            log.info("IBKR FILLED @ %.2f in %.0fms (%s)", fp, latency, phase)
            if on_step:
                try:
                    on_step({"broker": "ibkr", "status": "filled",
                             "phase": phase, "price": fp,
                             "step": 1, "total_steps": 1,
                             "bid": 0, "ask": 0})
                except Exception:
                    pass
            return FillResult(
                broker="ibkr", success=True,
                order_id=str(order.orderId),
                filled_qty=fq, filled_price=fp,
                latency_ms=round(latency, 1), phase=phase,
            )

        # ── Wait for the marketable limit to fill ──
        wait_s = EXIT_WAIT_S if is_exit else ENTRY_WAIT_S
        deadline = time.perf_counter() + wait_s
        while time.perf_counter() < deadline:
            ib.sleep(0.02)
            if _is_filled():
                return _make_fill_result("marketable_limit")
            term = _terminal_failure_reason()
            if term is not None:
                log.warning("IBKR %s terminal failure: %s", action, term)
                latency = (time.perf_counter() - t0) * 1000
                return FillResult(
                    broker="ibkr", success=False, error=term,
                    latency_ms=round(latency, 1),
                    phase="ibkr_terminal_failure",
                )
            if trade.isDone():
                break

        # ── Didn't fill within the wait window: cancel + verify ──
        log.warning("IBKR %s TIMEOUT %.0fms at $%.2f — cancelling",
                    action, (time.perf_counter() - t0) * 1000,
                    current_aggressive)
        try:
            ib.cancelOrder(order)
        except Exception:
            pass
        final_status = _wait_for_terminal_after_cancel(ib, trade,
                                                       timeout_s=3.0)
        if _is_filled():
            log.warning("%s post-cancel RACE FILL (final_status=%s)",
                        action, final_status)
            return _make_fill_result("post_cancel_fill")

        # Entry: give up. Exit: fall back to market (closing the
        # position takes priority over price).
        if not is_exit:
            latency = (time.perf_counter() - t0) * 1000
            return FillResult(
                broker="ibkr", success=False, error="entry_timeout",
                latency_ms=round(latency, 1), phase="timeout",
            )
        # Exit market fallback.
        log.warning("EXIT marketable-limit didn't fill — submitting "
                    "market order")
        mkt = sell_to_close_market(qty)
        mkt_trade = _place_option_order(ib, contract, mkt)
        _record_placed_safe(audit_id, mkt_trade)
        mkt_deadline = time.perf_counter() + 5.0
        while not mkt_trade.isDone() and time.perf_counter() < mkt_deadline:
            ib.sleep(0.02)
        latency = (time.perf_counter() - t0) * 1000
        mkt_filled = int(mkt_trade.orderStatus.filled or 0)
        if mkt_filled > 0:
            fp = mkt_trade.orderStatus.avgFillPrice or current_aggressive
            return FillResult(
                broker="ibkr", success=True,
                order_id=str(mkt.orderId),
                filled_qty=mkt_filled, filled_price=fp,
                latency_ms=round(latency, 1), phase="market_fallback",
            )
        # Market also failed (very rare — only happens if liquidity is
        # truly gone or the gateway is dead). Let the caller's retry
        # loop pick it up.
        return FillResult(
            broker="ibkr", success=False, error="exit_market_no_fill",
            latency_ms=round(latency, 1), phase="market_no_fill",
        )

    except Exception as e:
        latency = (time.perf_counter() - t0) * 1000
        err_msg = str(e) or "<empty-str>"
        err_type = type(e).__name__
        log.error(
            "IBKR order failed: type=%s str=%r repr=%r (%.0fms)",
            err_type, err_msg, repr(e), latency,
        )
        log.error("IBKR order failed traceback:\n%s",
                  traceback.format_exc())
        if on_step:
            try:
                on_step({"broker": "ibkr", "status": "rejected",
                         "phase": "error",
                         "price": current_aggressive,
                         "step": 1, "total_steps": 1,
                         "bid": 0, "ask": 0,
                         "reason": f"{err_type}: {err_msg}"})
            except Exception:
                pass
        return FillResult(
            broker="ibkr", success=False,
            error=f"{err_type}: {err_msg}",
            latency_ms=round(latency, 1),
        )


def _ibkr_place_market(
    osi_symbol: str,
    qty: int,
    action: str,
    reference_price: float,
    on_step: Optional[Callable[[dict], None]] = None,
    is_exit: bool = True,
    audit_id: Optional[int] = None,
) -> FillResult:
    """Submit an IBKR market order and wait for fill.

    is_exit defaults to True because every caller in the codebase uses
    this for closing positions (manual market exits, exit fallbacks).
    The `openClose='C'` flag is baked into `sell_to_close_market`'s
    return value — IBKR Error 202 ('trading permissions for this
    options strategy') becomes unreachable from this path.
    """
    t0 = time.perf_counter()
    ib = _get_ib_client()
    contract = _make_option_contract(osi_symbol)
    if not (hasattr(contract, 'conId') and contract.conId > 0):
        qualified = ib.qualifyContracts(contract)
        if qualified:
            contract = qualified[0]

    phase = "market"
    last_price = round(float(reference_price or 0.0), 2)

    try:
        if on_step:
            try:
                on_step({
                    "broker": "ibkr", "step": 1, "total_steps": 1,
                    "phase": phase, "price": last_price,
                    "bid": 0, "ask": 0, "status": "negotiating",
                })
            except Exception:
                pass

        from project003.broker.option_orders import (
            buy_to_open_market, sell_to_close_market,
        )
        order = (sell_to_close_market(qty) if is_exit
                 else buy_to_open_market(qty))
        trade = _place_option_order(ib, contract, order)
        _record_placed_safe(audit_id, trade)

        wait_seconds = 0.05
        deadline = time.perf_counter() + wait_seconds
        while time.perf_counter() < deadline:
            ib.sleep(0.01)
            if trade.isDone():
                break

        latency = (time.perf_counter() - t0) * 1000
        status = trade.orderStatus.status

        if status == "Filled":
            fill_price = trade.orderStatus.avgFillPrice or last_price
            fill_qty = int(trade.orderStatus.filled) or qty
            if on_step:
                try:
                    on_step({"broker": "ibkr", "status": "filled",
                             "step": 1, "total_steps": 1,
                             "phase": phase, "price": fill_price,
                             "bid": 0, "ask": 0})
                except Exception:
                    pass
            return FillResult(
                broker="ibkr", success=True,
                order_id=str(order.orderId),
                filled_qty=fill_qty, filled_price=fill_price,
                latency_ms=round(latency, 1), phase=phase,
            )

        if status not in ("Cancelled", "Inactive", "ApiCancelled"):
            if on_step:
                try:
                    on_step({"broker": "ibkr", "status": "pending",
                             "step": 1, "total_steps": 1,
                             "phase": phase, "price": last_price,
                             "bid": 0, "ask": 0})
                except Exception:
                    pass
            return FillResult(
                broker="ibkr", success=False, pending=True,
                order_id=str(order.orderId),
                filled_qty=0, filled_price=last_price,
                latency_ms=round(latency, 1), phase=phase,
            )

        if on_step:
            try:
                on_step({"broker": "ibkr", "status": "rejected",
                         "step": 1, "total_steps": 1,
                         "phase": phase, "price": last_price,
                         "bid": 0, "ask": 0, "reason": status})
            except Exception:
                pass
        return FillResult(
            broker="ibkr", success=False,
            error=status, latency_ms=round(latency, 1),
        )

    except Exception as e:
        latency = (time.perf_counter() - t0) * 1000
        err_msg = str(e) or "<empty-str>"
        err_type = type(e).__name__
        log.error(
            "IBKR market order failed: type=%s str=%r repr=%r (%.0fms)",
            err_type, err_msg, repr(e), latency,
        )
        log.error("IBKR market order failed traceback:\n%s",
                  traceback.format_exc())
        if on_step:
            try:
                on_step({"broker": "ibkr", "status": "rejected",
                         "step": 1, "total_steps": 1,
                         "phase": phase, "price": last_price,
                         "bid": 0, "ask": 0,
                         "reason": f"{err_type}: {err_msg}"})
            except Exception:
                pass
        return FillResult(
            broker="ibkr", success=False,
            error=f"{err_type}: {err_msg}",
            latency_ms=round(latency, 1),
        )
