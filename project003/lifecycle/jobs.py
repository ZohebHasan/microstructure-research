"""Entry / exit background jobs + exit-engine glue.

Extracted from `manual/execution.py` (2026-05-14 modularity pass).
This module owns the threads spawned by the (dead) entry/exit route
handlers plus the exit-engine lifecycle helpers that wire the engine
to the trade journal and accounting recorders.

`_exit_plan` — the per-trade broker-split cache — used to be a
module-level `global` in `execution.py`. To keep behavior identical
now that `_build_exit_plan` and its readers (`_auto_exit_tranche`,
`_update_position_after_exit`, plus the reconciler) span multiple
modules, it now lives as a shared mutable holder:
`manual.state.exit_plan`. `_build_exit_plan` rebinds
`_state.exit_plan` wholesale exactly as the old `global` assignment
did; every reader reads `_state.exit_plan` fresh.

Cross-module references that stay in `execution.py` / live in
`reconcile.py` are lazy-imported inside the functions to break the
import cycle (the pattern used throughout this codebase).
"""
from __future__ import annotations

import datetime
import threading
import time
import traceback
from typing import Optional
from zoneinfo import ZoneInfo

from project003.lifecycle import state as _state
from project003.lifecycle import pending_orders as _pending
from project003.lifecycle.position import (
    set_local_position, reset_local_position,
    clear_manual_overrides_locked,
)
from project003.services.formatters import live_option_mid
from project003.lifecycle.broker_stops import _create_manual_broker_stop

ET = ZoneInfo("America/New_York")


# Manual sizing hard cap — operator-driven trades can deploy at most 30%
# of the shared pool per trade. The algo applies the same cap
# independently, so both desks can fire in one session and collectively
# deploy up to 60%.
MANUAL_HARD_CAP_FRACTION = 0.30


# Per-active-trade accounting recorder + entry time, populated by
# `_run_entry_job` and read by `_auto_exit_tranche` / `_update_position_after_exit`
# when an exit fills. Cleared at finalize. Previously stashed on the
# exit-engine singleton (now removed).
_active_accounting: dict = {"recorder": None, "entry_time": ""}


def _calc_affordable_contracts(
    ask: float,
    position_pct: float,
    broker_bp: float,
    use_broker: bool,
) -> int:
    """Return current affordable contracts.

    Sizing model: capital × 30% (hardcap) × user_pct/100, MINUS what's
    already invested in the active _state.position (for partial-fill add-ons).

    Capital base:
      Paper mode → PAPER_MANUAL_ALLOCATION (fixed pool).
      Live mode  → session-starting-equity snapshot. This is FROZEN at
                   the day's first BP read, so manual taking 30% at 9am
                   does NOT shrink the algo's later 30% calculation.
                   Falls back to current broker BP if the snapshot isn't
                   set yet (e.g. before market hours).

    Partial-fill add-on: if a _state.position already exists, the dollars already
    deployed are subtracted from the alloc ceiling. Lets you "fill the rest"
    when an entry comes back partially filled or when price drops slightly
    after a partial fill.
    """
    if ask <= 0 or position_pct <= 0:
        return 0

    cost = ask * 100
    from project003 import config as _cfg
    # Manual sizes against the SHARED pool, capped at 30% per trade. The
    # algo independently caps at 30% of the same pool — both can fire in
    # one session and collectively deploy up to 60%. Same rule for paper
    # and live; only the pool source changes.
    if not getattr(_cfg, "IBKR_LIVE", False):
        # No silent fallback to a literal. SHARED_PAPER_CAPITAL is the
        # single source of truth in paper mode; if config is missing it
        # we want to fail loudly rather than size against a stale number.
        capital = float(_cfg.SHARED_PAPER_CAPITAL)
    else:
        from project003.data.market_stream import get_session_starting_equity
        capital = get_session_starting_equity()
        if capital <= 0:
            capital = float(broker_bp) if use_broker else 0.0

    alloc = capital * MANUAL_HARD_CAP_FRACTION * (position_pct / 100.0)

    # Subtract already-invested dollars from the ceiling so partial-fill
    # add-ons stay within the 30% × position_pct cap on the WHOLE _state.position.
    try:
        with _state.state_lock:
            existing_qty = int(_state.position.get("contracts_broker") or 0)
            existing_avg = float(_state.position.get("avg_price") or 0.0)
        invested = max(0.0, existing_qty * existing_avg * 100.0)
        alloc = max(0.0, alloc - invested)
    except Exception:
        pass

    return int(alloc // cost)


def _rebuild_exit_engine_for_remaining_position(
    *,
    trade_id: str,
    direction: str,
    osi_symbol: str,
    current_price: Optional[float] = None,
):
    """After a partial force-exit, sync local position state to whatever
    IBKR still holds. Exit engine is gone — this just refreshes the
    local snapshot (the cascade/model exit engines own their own state)."""
    from project003.broker.services import get_option_position

    ibkr_pos = get_option_position(osi_symbol)
    contracts_broker = int(ibkr_pos.get("qty", 0) or 0)

    if contracts_broker <= 0:
        reset_local_position()
        return {"active": False, "contracts_broker": 0}

    weighted_cost = float(ibkr_pos.get("avg_price", 0.0) or 0.0) * contracts_broker
    avg_price = round(weighted_cost / contracts_broker, 4) if weighted_cost > 0 else 0.0
    current_mid = float(current_price or 0.0) or live_option_mid(osi_symbol) or avg_price

    set_local_position(
        trade_id=trade_id,
        direction=direction,
        option_symbol=osi_symbol,
        avg_price=avg_price,
        contracts_broker=contracts_broker,
        current_price=current_mid,
    )

    return {
        "active": True,
        "contracts_broker": contracts_broker,
        "avg_price": avg_price,
        "current_price": current_mid,
    }


def _choose_exit_execution_style(
    reason: str,
    *,
    bid: float,
    ask: float,
    exit_state=None,
    pending_entry: Optional[dict] = None,
) -> str:
    """Choose between negotiated limit and immediate market exits.

    Profit-taking and orderly failure exits stay on limit. Panic-style aborts
    and clearly escalating failures route to market so the engine does not
    waste time negotiating when the thesis is broken.
    """
    reason_key = str(reason or "").strip().lower()
    trade_state = str(getattr(exit_state, "trade_state", "") or "").upper()
    urgency_rank = int((pending_entry or {}).get("urgency_rank", 0) or 0)
    market_rank = int((pending_entry or {}).get("market_rank", 0) or 0)
    force_execute = bool((pending_entry or {}).get("force_execute", False))

    bid_f = max(float(bid or 0.0), 0.0)
    ask_f = max(float(ask or 0.0), 0.0)
    mid = (bid_f + ask_f) / 2 if bid_f > 0 and ask_f > 0 else 0.0
    spread_pct = (((ask_f - bid_f) / mid) * 100.0) if mid > 0 else 999.0

    if reason_key.startswith("sell_strength_"):
        return "limit"

    controlled_limit_reasons = {
        "first_failure",
        "short_first_failure",
        "second_failure",
        "short_second_failure",
        "five_min_structure_break",
        "chop_take_profit",
        "chop_first_failure",
        "chop_second_failure",
        "no_edge_timeout",
    }
    if reason_key in controlled_limit_reasons:
        return "limit"

    panic_like_reason = reason_key in {
        "panic",
        "opening_hard_stop",
        "probe_failed",
    }
    panic_like_state = trade_state == "PANIC"
    fast_market = force_execute or market_rank >= 2 or urgency_rank >= 3
    severe_spread = spread_pct >= 12.0
    tight_spread = spread_pct <= 4.5

    if panic_like_reason or (panic_like_state and reason_key in {"failure", "failure_probe", "chop_loss"}):
        return "market"

    if reason_key in {"failure", "failure_probe", "chop_loss"}:
        if fast_market or severe_spread:
            return "market"
        if tight_spread:
            return "limit"
        return "limit"

    if reason_key.startswith("manual_exit_"):
        if panic_like_state or severe_spread:
            return "market"
        return "limit"

    if reason_key.startswith("manual_force_exit"):
        return "market"

    return "limit"


def _run_entry_job(
    trade_id: str,
    direction: str,
    osi_symbol: str,
    contracts_broker: int,
    bid: float,
    ask: float,
):
    from project003.lifecycle.execution import _clear_entry_inflight
    from project003.lifecycle.reconcile import (
        _apply_incremental_entry_fill, _verify_broker_fill_after_failure,
    )

    broker_filled = False
    any_success = False
    any_unconfirmed = False
    any_pending = False
    mid = round((bid + ask) / 2, 2)

    # Register pending orders for UI visibility
    if contracts_broker > 0:
        _pending.add(trade_id, "ibkr", "buy", osi_symbol, contracts_broker, mid, bid=bid, ask=ask)

    try:
        from project003.broker.services import execute_entry_parallel as fire_entry_parallel
        from project003.broker.strategy import record_trade
        from project003.data import market_stream as _ms
        from project003.broker.accounting import TradeRecorder

        # Snapshot market state up-front (in-memory reads — fast). The actual
        # SQLite writes for the snapshot/decision rows go to a parallel sub-
        # thread below so they don't gate the broker call.
        _acct_recorder = TradeRecorder("manual", trade_id, osi_symbol, direction)
        state = _ms.get_state()
        fv_data = state.get("fv_long") or {}
        regime_state = _ms._regime_engine.state
        _active_accounting["recorder"] = _acct_recorder
        _active_accounting["entry_time"] = datetime.datetime.now(ET).isoformat()

        def _write_entry_snapshot():
            """Run the entry-time SQLite writes off the critical path so the
            broker call fires immediately. Uses its own thread-local SQLite
            connection (WAL mode), so concurrent appends from the on_fill
            callback don't conflict."""
            try:
                _acct_recorder.record_market_snapshot(
                    tsla_price=state.get("tsla_mid"),
                    tsla_bid=state.get("tsla_bid"),
                    tsla_ask=state.get("tsla_ask"),
                    gap_pct=state.get("gap_pct"),
                    option_bid=bid, option_ask=ask, option_mid=mid,
                    option_spread=round(ask - bid, 4),
                    option_spread_pct=round((ask - bid) / mid * 100, 2) if mid > 0 else 0,
                    bsm_fair_value=fv_data.get("fair_value"),
                    bsm_delta=fv_data.get("delta"),
                    bsm_iv=fv_data.get("iv"),
                    bsm_edge=fv_data.get("edge"),
                    bsm_recommended_limit=fv_data.get("recommended_limit"),
                    regime=regime_state.regime.name if hasattr(regime_state, 'regime') else None,
                    regime_score=regime_state.score if hasattr(regime_state, 'score') else None,
                    flow_pct_2m=state.get("flow_pct"),
                    flow_pct_today=state.get("flow_pct_today"),
                    option_flow_pct=state.get("option_flow_pct"),
                )
                _acct_recorder.record_entry_decision(
                    try_price=mid, aggressive_price=ask,
                    bsm_fair_value=fv_data.get("fair_value"),
                    bid=bid, ask=ask, mid=mid,
                    contracts=contracts_broker,
                )
            except Exception:
                traceback.print_exc()

        threading.Thread(target=_write_entry_snapshot, daemon=True).start()

        def on_step(step_info):
            """Called from negotiation thread at each ladder step."""
            broker = step_info.get("broker", "")
            status = step_info.get("status", "negotiating")
            _pending.update(
                trade_id, broker, status,
                price=step_info.get("price"),
                phase=step_info.get("phase"),
                step=step_info.get("step"),
                total_steps=step_info.get("total_steps"),
                bid=step_info.get("bid") if step_info.get("bid") else None,
                ask=step_info.get("ask") if step_info.get("ask") else None,
                rejection_reason=step_info.get("reason"),
                direction="buy",
            )

        def on_fill(fill):
            nonlocal broker_filled, any_success, any_unconfirmed, any_pending
            if fill.pending:
                any_pending = True
                _pending.update(trade_id, fill.broker, "pending",
                                      price=fill.filled_price, phase=fill.phase, direction="buy")
                return
            if fill.unconfirmed:
                any_unconfirmed = True
                _pending.update(trade_id, fill.broker, "unconfirmed",
                                      price=fill.filled_price, phase=fill.phase, direction="buy")
                return
            if not fill.success or fill.filled_qty <= 0:
                _pending.update(trade_id, fill.broker, "failed", direction="buy")
                return
            any_success = True
            if fill.broker == "ibkr":
                broker_filled = True
            _pending.update(trade_id, fill.broker, "filled",
                                  price=fill.filled_price, phase=fill.phase, direction="buy")
            # Record to accounting DB
            try:
                _acct_recorder.record_negotiation_step({
                    "phase": fill.phase, "status": "filled",
                    "price": fill.filled_price, "latency_ms": fill.latency_ms,
                })
                _acct_recorder.record_entry_fill(
                    filled_price=fill.filled_price,
                    filled_qty=fill.filled_qty,
                    order_id=fill.order_id,
                    latency_ms=fill.latency_ms,
                    phase=fill.phase,
                    slippage_vs_mid=round(fill.filled_price - mid, 4),
                    slippage_vs_bsm=round(fill.filled_price - (fv_data.get("fair_value") or mid), 4),
                )
            except Exception:
                pass
            _apply_incremental_entry_fill(
                direction=direction,
                osi_symbol=osi_symbol,
                broker=fill.broker,
                qty=fill.filled_qty,
                fill_price=fill.filled_price,
                trade_id=trade_id,
            )

        fire_entry_parallel(
            osi_symbol=osi_symbol,
            contracts=contracts_broker,
            bid=bid,
            ask=ask,
            on_fill=on_fill,
            on_step=on_step,
            owner="manual",
            trade_id=trade_id,
        )

        if not any_success:
            # Post-entry broker verification — IBKR _state.position state usually
            # syncs within ~200ms of a fill. Old 1.5s sleep was the source of
            # the user-perceived "3-5 second" lag when the negotiation
            # function returned a false-failure (e.g. a fill that landed
            # while the chase loop was mid-modify). 300ms is enough for
            # paper-mode _state.position propagation in practice.
            time.sleep(0.3)
            any_success = _verify_broker_fill_after_failure(
                trade_id, direction, osi_symbol, on_fill,
            )
            if any_success and not broker_filled:
                from project003.broker.services import get_option_position
                ap = get_option_position(osi_symbol)
                if int(ap.get("qty", 0) or 0) > 0:
                    broker_filled = True

        if any_success:
            with _state.state_lock:
                clear_manual_overrides_locked()
            record_trade()
            _pending.clear_terminal(trade_id)
            # Place broker-native StopOrder as the catastrophic safety net.
            try:
                with _state.state_lock:
                    _entry_avg = float(_state.position.get("avg_price") or 0.0)
                    _entry_qty = int(_state.position.get("contracts_broker") or 0)
                if _entry_avg > 0 and _entry_qty > 0:
                    _create_manual_broker_stop(
                        trade_id=trade_id, osi_symbol=osi_symbol,
                        qty=_entry_qty, entry_price=_entry_avg,
                    )
            except Exception:
                traceback.print_exc()
            # Log manual trade open to trade_log.db so it appears in the trade log UI.
            try:
                from project003.broker.trade_logger import get_trade_log_db
                with _state.state_lock:
                    fill_avg = float(_state.position.get("avg_price") or 0.0)
                    fill_qty = int(_state.position.get("contracts_broker") or 0)
                if fill_qty > 0 and fill_avg > 0:
                    import project003.config as _cfg
                    paper = 0 if getattr(_cfg, "IBKR_LIVE", False) else 1
                    now_iso = datetime.datetime.now(ET).isoformat()
                    get_trade_log_db().record_trade_open(
                        trade_id=trade_id, model="manual",
                        direction=direction, option_symbol=osi_symbol,
                        signal_time=now_iso, entry_time=now_iso,
                        entry_price=fill_avg, entry_bid=bid, entry_ask=ask,
                        entry_mid=round((bid + ask) / 2, 4),
                        entry_contracts=fill_qty,
                        entry_spread_pct=round((ask - bid) / max(1e-6, (ask + bid) / 2) * 100, 2),
                        sizing_method="manual_30pct",
                        paper_mode=paper,
                    )
            except Exception:
                traceback.print_exc()
        elif any_unconfirmed or any_pending:
            # Don't abandon — leave unconfirmed/pending orders visible.
            # Mark the _state.position as potentially active so reconciliation checks it.
            print(f"[ENTRY] Trade {trade_id} has {'unconfirmed' if any_unconfirmed else 'pending'} fills — deferring to reconciliation")
            record_trade()  # lock the day so we don't double-enter
            _pending.clear_terminal(trade_id)
        else:
            _pending.clear(trade_id)

    except Exception:
        if not any_success:
            try:
                time.sleep(0.3)
                any_success = _verify_broker_fill_after_failure(
                    trade_id, direction, osi_symbol,
                )
                if any_success:
                    with _state.state_lock:
                        clear_manual_overrides_locked()
                    from project003.broker.strategy import record_trade
                    record_trade()
                    _pending.clear_terminal(trade_id)
                elif any_unconfirmed or any_pending:
                    print(f"[ENTRY] Trade {trade_id} exception path — {'unconfirmed' if any_unconfirmed else 'pending'} fills")
                    _pending.clear_terminal(trade_id)
                else:
                    _pending.clear(trade_id)
            except Exception:
                if not any_pending:
                    _pending.clear(trade_id)
                traceback.print_exc()
        traceback.print_exc()
    finally:
        _clear_entry_inflight()


def _update_position_after_exit(
    trade_id: Optional[str] = None,
    close_type: str = "auto",
    close_reason: str = "closed",
    actual_remaining: Optional[dict] = None,
):
    """Sync _state.position after a tranche/force exit. The exit engine
    is gone; we work strictly off the broker-truth `actual_remaining`."""
    from project003.lifecycle.execution import _finalize_trade_with_risk

    remaining_qty = int((actual_remaining or {}).get("ibkr", 0) or 0)
    if remaining_qty > 0:
        with _state.state_lock:
            _state.position["contracts_broker"] = remaining_qty
            _state.position["active"] = True
        return

    # Fully closed.
    with _state.state_lock:
        final_position = dict(_state.position)
        _state.position.update(
            active=False, trade_id=None, direction=None, option_symbol=None,
            avg_price=0.0, contracts_broker=0,
            breakeven=0.0, current_price=0.0, pnl_pct=0.0,
        )
    if trade_id:
        _finalize_trade_with_risk(
            trade_id,
            close_type=close_type,
            close_reason=close_reason,
            final_position=final_position,
        )
    _active_accounting["recorder"] = None
    _active_accounting["entry_time"] = ""


def _run_exit_job(*, trade_id, direction, osi, ct_broker, broker_qty,
                  contracts_broker_at_request, bid, ask, sell_mid,
                  exit_action_label, execution_style, manual_reason,
                  order_exit_pct, order_qty):
    """Background worker: fires the broker exit, updates state, logs trade.
    See force_exit() for caller context."""
    from project003.lifecycle.execution import _finalize_trade_with_risk
    try:
        from project003.broker.services import execute_exit as fire_exit

        def _force_exit_on_step(step_info):
            broker = step_info.get("broker", "")
            status = step_info.get("status", "negotiating")
            _pending.update(
                trade_id, broker, status,
                price=step_info.get("price"),
                phase=step_info.get("phase"),
                step=step_info.get("step"),
                total_steps=step_info.get("total_steps"),
                bid=step_info.get("bid") if step_info.get("bid") else None,
                ask=step_info.get("ask") if step_info.get("ask") else None,
                rejection_reason=step_info.get("reason"),
                direction=exit_action_label,
            )

        # Long-only system: SELL to close.
        fills = fire_exit(
            osi_symbol=osi,
            contracts=ct_broker,
            bid=bid, ask=ask,
            exit_pct=100.0,  # we already computed exact quantities
            execution_style=execution_style,
            on_step=_force_exit_on_step,
            owner="manual",
        )

        # Update pending orders with results
        for f in fills:
            if f.success and f.filled_qty > 0:
                _pending.update(trade_id, f.broker, "filled",
                                      price=f.filled_price, phase=f.phase, direction=exit_action_label)
            elif f.pending:
                _pending.update(trade_id, f.broker, "pending",
                                      price=f.filled_price, phase=f.phase, direction=exit_action_label)
            else:
                _pending.update(trade_id, f.broker, "failed", direction=exit_action_label)
        _pending.clear_terminal(trade_id)

        # Trust IBKR over our local state — re-read after the exit to see what
        # actually filled. A "100%" request can come back partially filled
        # (paper liquidity, stale spread, etc); we must NOT zero local state if
        # IBKR still holds contracts, otherwise the _state.position becomes orphaned.
        try:
            from project003.broker.services import get_option_position as _gop
            post_pos = _gop(osi)
            actual_remaining = int(abs(int(post_pos.get("qty", 0) or 0)))
        except Exception:
            actual_remaining = 0

        full_close = (actual_remaining == 0)
        if full_close:
            with _state.state_lock:
                final_position = dict(_state.position)
                final_avg = float(final_position.get("avg_price") or 0.0)
                final_qty = int(final_position.get("contracts_broker") or 0)
                _state.position.update(active=False, trade_id=None, direction=None, option_symbol=None,
                                avg_price=0.0, contracts_broker=0,
                                breakeven=0.0, current_price=0.0, pnl_pct=0.0)
                clear_manual_overrides_locked()
            if trade_id:
                _finalize_trade_with_risk(
                    trade_id,
                    close_type="manual",
                    close_reason=manual_reason,
                    final_position=final_position,
                )
                # Log manual trade close to trade_log.db.
                try:
                    from project003.broker.trade_logger import get_trade_log_db
                    successful = [f for f in fills if f.success and f.filled_qty > 0]
                    total_qty = sum(f.filled_qty for f in successful)
                    if total_qty > 0:
                        avg_exit = sum(f.filled_price * f.filled_qty for f in successful) / total_qty
                    else:
                        avg_exit = round((bid + ask) / 2, 4)
                    pnl_dollar = (avg_exit - final_avg) * final_qty * 100 if final_avg > 0 else 0
                    pnl_pct = ((avg_exit - final_avg) / final_avg * 100) if final_avg > 0 else 0
                    get_trade_log_db().record_trade_close(
                        trade_id,
                        exit_time=datetime.datetime.now(ET).isoformat(),
                        exit_price=avg_exit, exit_reason=manual_reason,
                        exit_mid=round((bid + ask) / 2, 4),
                        exit_bid=bid, exit_ask=ask,
                        pnl_dollar=round(pnl_dollar, 2),
                        pnl_pct=round(pnl_pct, 2),
                    )
                except Exception:
                    traceback.print_exc()
        else:
            # Partial fill OR partial exit by request: IBKR still holds
            # `actual_remaining` contracts. Update local state to match so
            # the user sees the residual _state.position and can act on it.
            with _state.state_lock:
                _state.position["contracts_broker"] = actual_remaining
                _state.position["active"] = True
            _rebuild_exit_engine_for_remaining_position(
                trade_id=trade_id,
                direction=direction,
                osi_symbol=osi,
                current_price=sell_mid,
            )
    except Exception:
        traceback.print_exc()
