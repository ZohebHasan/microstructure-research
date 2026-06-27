"""Producers — feed the WebSocket event bus from live data sources.

Each producer owns one event type. Three flavours:

  1. Tick-driven (sync, called from IBKR callback threads)
     - quote          ← market_stream stock callback
     - option_quote   ← market_stream option callback
     - position       ← recomputed on quote/option_quote/fill

  2. State-change-driven (sync, called from various points)
     - alert          ← reliability.alert() (extended in this module)

  3. Periodic (async, runs on the event loop)
     - account, regime, flow, exit_engine, day_signal, best_*, balances,
       l2, system, pending_orders, entry_quality

The periodic producers are intentionally split per-concern so each can
emit at the rate its underlying data actually changes. The default cadence
is 4 Hz for everything; the bus's diff filter drops unchanged repeats so
the real wire rate is much lower for slow fields (regime, daily lock) and
near tick-rate for fast ones (flow, exit_engine while in a trade).

emit() is module-local and goes through project003.ws.bus.emit().
"""
from __future__ import annotations

import asyncio
import logging

from project003 import ws as _ws

log = logging.getLogger("project003.ws.producers")


def emit(event_type: str, data, *, force: bool = False) -> None:
    _ws.bus.emit(event_type, data, force=force)


# ── Tick-driven producers ──────────────────────────────────────────────


def _on_tsla_l1(price: float, bid: float, ask: float, ts: float) -> None:
    """Stock callback. Fires on every TSLA L1 update."""
    try:
        emit("quote", {
            "bid": round(float(bid), 4) if bid else 0.0,
            "ask": round(float(ask), 4) if ask else 0.0,
            "mid": round(float(price), 4) if price else 0.0,
            "ts_src": int(ts * 1000),
        })
    except Exception:
        log.exception("quote producer failed")
    # Position unrealized doesn't depend on TSLA L1 directly (it tracks the
    # option's mid), so we don't recompute position here.


def _on_option_quote(osi: str, bid: float, ask: float, ts: float) -> None:
    """Option callback. Fires on every option tick (any subscribed OSI)."""
    try:
        mid = (float(bid) + float(ask)) / 2.0 if bid > 0 and ask > 0 else 0.0
        emit("option_quote", {
            "osi": osi,
            "bid": round(float(bid), 4) if bid else 0.0,
            "ask": round(float(ask), 4) if ask else 0.0,
            "mid": round(mid, 4),
            "ts_src": int(ts * 1000),
        })
    except Exception:
        log.exception("option_quote producer failed")
    # Position recompute on the active OSI's quote change.
    try:
        _maybe_recompute_position(osi, bid, ask)
    except Exception:
        log.exception("position recompute failed")


def _maybe_recompute_position(osi: str, bid: float, ask: float) -> None:
    """If the active manual or algo position is on this OSI, recompute
    unrealized P&L and emit a `position` event. This is the hot path —
    keep it cheap (no DB hits, no API calls)."""
    from project003.lifecycle.position import position_snapshot as _position_snapshot
    try:
        pos = _position_snapshot()
    except Exception:
        return
    if not pos.get("active"):
        return
    if pos.get("option_symbol") != osi:
        return
    avg = float(pos.get("avg_price") or 0.0)
    qty = int(pos.get("contracts_broker") or 0)
    if avg <= 0 or qty <= 0:
        return
    mid = (float(bid) + float(ask)) / 2.0 if bid > 0 and ask > 0 else 0.0
    if mid <= 0:
        return
    unrealized_per_ct = (mid - avg) * 100.0  # options are $100/contract
    unrealized_total = unrealized_per_ct * qty
    pnl_pct = ((mid - avg) / avg) * 100.0 if avg > 0 else 0.0
    # F32 fix (2026-05-14 audit): include `owner`/`department` so the
    # dashboard's per-model routing can fire (m001 vs m002 cards).
    # Previously the position event lacked these fields and the m002
    # dashboard card only updated via 5s REST poll.
    owner = pos.get("owner") or pos.get("department") or ""
    emit("position", {
        "active": True,
        "owner": owner,
        "department": owner,  # back-compat alias for consumers
        "trade_id": pos.get("trade_id"),
        "direction": pos.get("direction"),
        "option_symbol": osi,
        "option_pretty": pos.get("option_pretty"),
        "qty": qty,
        "avg_price": round(avg, 4),
        "current_price": round(mid, 4),
        "breakeven": round(avg, 4),
        "unrealized_pnl_dollar": round(unrealized_total, 2),
        "unrealized_pnl_pct": round(pnl_pct, 3),
        "pending_orders": pos.get("pending_orders"),
    })


def emit_position_flat() -> None:
    """Producer called from the fill bookkeeping when a position closes,
    so the UI clears the active-trade panel immediately rather than
    waiting for the next option_quote tick."""
    emit("position", {"active": False}, force=True)


# ── Periodic producers ─────────────────────────────────────────────────


async def _periodic_loop(interval_s: float = 0.25) -> None:
    """Tick the slow-lane producers. Each call may emit zero or many
    events; the bus drops unchanged ones. Cheap enough to run at 4Hz.

    M8 fix (2026-05-13 audit): the heavy producers (DB hits, full
    state assembly) used to be awaited without a per-call timeout.
    A slow SQLite query under WAL contention would stall the whole
    periodic loop, freezing every other producer for the duration.
    Now each heavy await is bounded by `HEAVY_EMITTER_TIMEOUT_S`."""
    counter = 0
    while True:
        try:
            _emit_account()
            _emit_system()
            _emit_balances()
            _emit_flow()
            _emit_regime()
            _emit_day_signal()
            _emit_best_candidates()
            _emit_entry_quality()
            _emit_l2()
            _emit_pending_orders()
            _emit_model001()
            # Heavier handlers (DB hits, full state assembly) — run every
            # 4th tick (~1Hz) instead of every tick. Diff filter still
            # drops unchanged frames so wire rate is even lower in
            # practice. Each is bounded by HEAVY_EMITTER_TIMEOUT_S so
            # one slow producer can't stall every other event type.
            if counter % 4 == 0:
                for heavy in (
                    _emit_model001_full,
                    _emit_model001_cascade,
                    _emit_model001_cascade_debug,
                    _emit_model002_full,
                    _emit_system_status,
                    _emit_issues,
                ):
                    try:
                        await asyncio.wait_for(
                            heavy(), timeout=HEAVY_EMITTER_TIMEOUT_S,
                        )
                    except asyncio.TimeoutError:
                        log.warning(
                            "ws_producers: heavy emitter %s exceeded "
                            "%.1fs — skipping this tick",
                            heavy.__name__, HEAVY_EMITTER_TIMEOUT_S,
                        )
                    except Exception:
                        log.exception(
                            "ws_producers: heavy emitter %s raised",
                            heavy.__name__,
                        )
            _emit_model001_halt()
        except Exception:
            log.exception("periodic producer loop iteration failed")
        counter += 1
        await asyncio.sleep(interval_s)


# M8: per-emitter wait_for ceiling. 500 ms is well above healthy DB
# read latency (a few ms) but short enough that a stalled producer
# stops blocking the whole loop within one tick.
HEAVY_EMITTER_TIMEOUT_S: float = 0.5


# ── Heavier producers (replace previously-polled endpoints) ────────────


async def _emit_model001_full() -> None:
    """Mirror of /api/model001/status. Replaces the pollStatus poll on
    /model001 — page subscribes to the `model001_full` event instead."""
    try:
        from project003.routes.model001 import model001_status
        data = await model001_status()
        emit("model001_full", data)
    except Exception:
        pass


async def _emit_model002_full() -> None:
    """Mirror of /api/model002/status. Replaces the fetchStatus REST
    poll on /model002 — page subscribes to `model002_full` instead."""
    try:
        from project003.routes.model002 import model002_status
        data = await model002_status()
        emit("model002_full", data)
    except Exception:
        pass


async def _emit_model001_cascade() -> None:
    try:
        from project003.routes.model001 import model001_cascade_status
        emit("model001_cascade", await model001_cascade_status())
    except Exception:
        pass


async def _emit_model001_cascade_debug() -> None:
    try:
        from project003.routes.model001 import model001_cascade_debug
        emit("model001_cascade_debug", await model001_cascade_debug())
    except Exception:
        pass


def _emit_model001_halt() -> None:
    """Halt is just a bool — emit every tick, diff filter does the work."""
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        emit("model001_halt", {"halted": bool(getattr(_m1cfg, "TRADING_HALTED", False))})
    except Exception:
        pass


async def _emit_system_status() -> None:
    """Full /api/system/status response — replaces the periodic poll on
    /status and the ET-offset refresh in model001.js."""
    try:
        from project003.routes.system import system_status
        emit("system_status", await system_status())
    except Exception:
        pass


async def _emit_issues() -> None:
    """Open-issues list — replaces the /issues page's _refreshIssues poll."""
    try:
        from project003.services.issues import compute_active_issues as _compute_active_issues
        issues = _compute_active_issues()
        emit("issues", {"issues": issues, "count": len(issues)})
    except Exception:
        pass


def _emit_account() -> None:
    try:
        from project003.data import market_stream as ms
        bp = float(getattr(ms, "_last_ibkr_bp", 0) or 0)
        ac = dict(getattr(ms, "_account_cache", {}) or {})
        emit("account", {
            "broker_bp": round(bp, 2),
            "portfolio_value": round(float(ac.get("portfolio_value") or 0.0), 2),
            "today_pnl": round(float(ac.get("today_pnl") or 0.0), 2),
            "today_change_pct": round(float(ac.get("today_change_pct") or 0.0), 4),
        })
    except Exception:
        pass


def _emit_system() -> None:
    try:
        from project003.data import market_stream as ms
        from project003.broker.strategy import (
            can_trade_today, get_broker_availability, trading_window_status,
        )
        import project003.config as cfg
        raw = ms.get_state()
        broker_status = get_broker_availability(True)
        win = trading_window_status()
        emit("system", {
            "mode": "live" if getattr(cfg, "IBKR_LIVE", False) else "paper",
            "stock_stream_status": raw.get("stock_stream_status"),
            "option_stream_status": raw.get("option_stream_status"),
            "trading_stream_status": raw.get("trading_stream_status"),
            "live_data_ready": raw.get("stock_stream_status") == "live"
                                and raw.get("option_stream_status") == "live",
            "tsla_halted": bool(raw.get("tsla_halted")),
            "tsla_halt_reason": raw.get("tsla_halt_reason"),
            "luld_upper": raw.get("luld_upper"),
            "luld_lower": raw.get("luld_lower"),
            "time_et": win.get("current_time_et"),
            "in_window": win.get("in_window"),
            "traded_today": not can_trade_today(),
            "daily_locked": broker_status.get("daily_locked", False),
            "daily_lock_reason": broker_status.get("daily_lock_reason"),
            "prev_close": raw.get("prev_close"),
            "gap_pct": raw.get("gap_pct"),
            "expiration": raw.get("expiration"),
            "last_tick": raw.get("last_tick"),
        })
    except Exception:
        pass


def _emit_balances() -> None:
    try:
        from project003.services.snapshots import _get_header_balances
        emit("balances", _get_header_balances())
    except Exception:
        pass


def _emit_flow() -> None:
    try:
        from project003.data import market_stream as ms
        from project003.services.sse_event import _market_signal_snapshot
        raw = ms.get_state()
        ms_sig = _market_signal_snapshot(raw, ms._regime_engine.state)
        emit("flow", {
            "buy": raw.get("buy_vol_2m", 0),
            "sell": raw.get("sell_vol_2m", 0),
            "pct": raw.get("flow_pct", 50),
            "buy_today": raw.get("buy_vol_today", 0),
            "sell_today": raw.get("sell_vol_today", 0),
            "pct_today": raw.get("flow_pct_today", 50),
            "total": raw.get("total_vol_today", 0),
            "optionBullPremium": raw.get("option_bull_prem_2m", 0.0),
            "optionBearPremium": raw.get("option_bear_prem_2m", 0.0),
            "optionPct": raw.get("option_flow_pct", 50),
            "optionPctToday": raw.get("option_flow_pct_today", 50),
            "optionTotalPremiumToday": raw.get("option_total_premium_today", 0.0),
            "atmIv": raw.get("atm_iv"),
            "atmGamma": raw.get("atm_gamma"),
            "atmIvChange5mPct": raw.get("atm_iv_change_5m_pct", 0.0),
            "state": ms_sig.get("state"),
            "stateTone": ms_sig.get("state_tone"),
            "control": ms_sig.get("control"),
            "controlTone": ms_sig.get("control_tone"),
            "sentiment": ms_sig.get("sentiment"),
            "sentimentTone": ms_sig.get("sentiment_tone"),
            "marketVolume": ms_sig.get("market_volume"),
            "modeLabel": ms_sig.get("mode_label"),
            "modeTone": ms_sig.get("mode_tone"),
        })
    except Exception:
        pass


def _emit_regime() -> None:
    try:
        from project003.data import market_stream as ms
        from project003.services.snapshots import _regime_snapshot
        emit("regime", _regime_snapshot(ms._regime_engine.state))
    except Exception:
        pass


def _emit_day_signal() -> None:
    try:
        from project003.services.snapshots import _get_day_signal
        emit("day_signal", _get_day_signal())
    except Exception:
        pass


def _emit_best_candidates() -> None:
    try:
        from project003.data import market_stream as ms
        from project003.lifecycle.jobs import _calc_affordable_contracts
        from project003.lifecycle.execution import _opening_entry_size_multiplier_for_now
        from project003.lifecycle.state import ui as _ui
        from project003.services.sse_event import _effective_entry_position_pct
        from project003.broker.strategy import get_broker_availability
        raw = ms.get_state()
        bp = float(getattr(ms, "_last_ibkr_bp", 0) or 0)
        broker_status = get_broker_availability(True)
        broker_available = broker_status["broker_available"]
        pct = _ui["position_pct"]
        eff = _effective_entry_position_pct(
            pct, manual_override=False, position_active=False,
        )
        out = {}
        for raw_opt, label in [(raw.get("best_long"), "long"),
                               (raw.get("best_short"), "short")]:
            if not raw_opt:
                out[label] = None
                continue
            scored = dict(raw_opt)
            ct = _calc_affordable_contracts(
                ask=scored["ask"], position_pct=eff,
                broker_bp=bp, use_broker=broker_available,
            )
            ct_max = _calc_affordable_contracts(
                ask=scored["ask"], position_pct=100.0,
                broker_bp=bp, use_broker=broker_available,
            )
            scored["contracts_broker"] = ct
            scored["total_contracts"] = ct
            scored["max_affordable_contracts"] = ct_max
            scored["effective_position_pct"] = eff
            scored["opening_size_multiplier"] = _opening_entry_size_multiplier_for_now()
            out[label] = scored
        emit("best_long", out["long"])
        emit("best_short", out["short"])
    except Exception:
        pass


def _emit_entry_quality() -> None:
    try:
        from project003.data import market_stream as ms
        from project003.services.sse_event import _entry_quality_snapshot
        from project003.lifecycle.state import ui as _ui
        emit("entry_quality", _entry_quality_snapshot(
            ms.get_state(), ms._regime_engine.state, _ui["direction"]))
    except Exception:
        pass


def _emit_l2() -> None:
    try:
        from project003.services.snapshots import _get_l2_snapshot
        emit("l2", _get_l2_snapshot())
    except Exception:
        pass


def _emit_model001() -> None:
    """Emit model001 scheduler + engine state. The /model001 page reads
    this nested dict to render the session/position/ensemble panels."""
    try:
        from project003.models.series_00.model001 import get_scheduler as get_m1
        from project003.data import market_stream as ms
        from project003.allocator import get_capital_allocator
        m1 = get_m1()
        eng = ms.get_model001_engine()
        try:
            pool = round(float(get_capital_allocator().pool()), 2)
        except Exception:
            pool = 0.0
        emit("model001", {
            "session_started": bool(m1._session_started),
            "paper_mode": bool(m1._paper_mode),
            "entry_fired": bool(m1._entry_fired),
            "position_active": bool(m1._position_active),
            "active_osi": m1._active_osi,
            "paper_bp": pool,
            "models_loaded": bool(eng.models_loaded) if eng else False,
            "ensemble": eng.ensemble_state if eng else {},
        })
    except Exception:
        pass


def _emit_pending_orders() -> None:
    try:
        from project003.lifecycle.pending_orders import (
            snapshot_all as _get_pending_orders_snapshot,
            snapshot_buys as _get_pending_buys_snapshot,
            snapshot_sells as _get_pending_sells_snapshot,
        )
        emit("pending_orders", {
            "orders": _get_pending_orders_snapshot(),
            "buys": _get_pending_buys_snapshot(),
            "sells": _get_pending_sells_snapshot(),
        })
    except Exception:
        pass


# ── Wire-up ────────────────────────────────────────────────────────────


def start() -> None:
    """Register tick-driven callbacks and launch the periodic loop.
    Called from app.py startup AFTER market_stream.start() has set up
    the callback registries."""
    try:
        from project003.data import market_stream
        market_stream.register_stock_callback("ws_quote", _on_tsla_l1)
        market_stream.register_option_callback("ws_option", _on_option_quote)
        log.info("WS tick producers registered")
    except Exception:
        log.exception("failed to register tick callbacks")
    try:
        asyncio.create_task(_periodic_loop(0.25))
        log.info("WS periodic loop started (4Hz)")
    except Exception:
        log.exception("failed to start periodic loop")
