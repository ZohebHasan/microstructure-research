"""
Real-time TSLA + option price stream via IBKR (L1, L2, OPRA via IB Gateway).

Architecture:
  - IBKR L2 Stream: real-time TSLA bid/ask, L2 depth, tick-by-tick trades
  - IBKR Option Quotes: real-time quotes for ±$10 strikes (calls + puts)
  - REST only for: initial chain discovery, buying power (30s)
  - Option chain re-subscription only when TSLA moves >$5 from last anchor
"""
import json
import os
import threading
import time
import traceback
from collections import deque
from typing import Optional

from project003.config import SYMBOL
from project003.shared.regime import RegimeEngine
from project003.models.manual._compat import _NoOpAlgoEngine as Model001AlgoEngine
from project003.shared.pricing import FairValueEngine

# ── Regime engine ─────────────────────────────────────────────
_regime_engine = RegimeEngine()

# ── Model001 engine (v2.0 L2 ensemble) ────────────────────────
_model001_engine = Model001AlgoEngine(paper_mode=True)

# ── Fair Value Engine (GLOBAL — shared by Manual + Algo) ──────
# Computes BSM fair value, delta, gamma for the best option.
# Both departments read from this for execution pricing.
_fv_long = FairValueEngine()   # tracks best long option
_fv_short = FairValueEngine()  # tracks best short option
_fv_lock = threading.Lock()
_fv_recal_interval = 5.0       # re-calibrate IV every 5 seconds
_fv_last_recal = 0.0

# ── L2 Data Health Monitor ──────────────────────────────────
# Tracks when we last received L2 book updates so we can detect
# silent data outages before they cost us a missed entry.
_l2_last_update_ts = 0.0
_l2_update_count = 0
_l2_health_last_warn_ts = 0.0

# ═══════════════════════════════════════════════════════════════
# CALLBACK REGISTRY — Departments register independent handlers.
# Each callback is wrapped in try/except so one dept crashing
# never affects the other.
# ═══════════════════════════════════════════════════════════════
_callbacks_stock: list[tuple[str, callable]] = []    # (name, fn(price, bid, ask, ts))
_callbacks_option: list[tuple[str, callable]] = []   # (name, fn(osi, bid, ask, ts))
_callbacks_trade: list[tuple[str, callable]] = []    # (name, fn(size, signed, ts))


def reset_streaming_state() -> None:
    """Tear down all in-memory streaming-layer state so the next mode's
    bootstrap starts from a clean slate. Called by the paper↔cash swap
    orchestrator BEFORE the docker container is relaunched.

    What gets reset:
      - Model001AlgoEngine: replaced with a fresh instance bound to the
        target mode's paper_mode flag (the engine reads cfg.IBKR_LIVE on
        construction)
      - Session-starting-equity: cleared so the next IBKR account update
        from the new gateway populates a fresh snapshot
      - L2 health monitor counters
      - FairValueEngine recalibration cache
      - prev_close cache (the new gateway will deliver its own snapshot)

    Callbacks are intentionally NOT cleared — they describe app-level
    wiring (manual + model001) that is independent of which gateway is
    upstream. The same handlers fire against whichever stream is active.

    The regime engine + book-feature buffer are kept since their content
    is pure TSLA market data, which is identical between the paper and
    live gateways. Clearing them would just cost ~30s of warmup with no
    correctness benefit.
    """
    global _model001_engine
    global _session_starting_equity, _session_starting_equity_date
    global _l2_last_update_ts, _l2_update_count, _l2_health_last_warn_ts
    global _fv_last_recal, _prev_close_refreshed_today
    import project003.config as _cfg

    # Model001 engine — recreate against the TARGET mode. cfg.IBKR_LIVE has
    # already been flipped by the orchestrator before this is called.
    target_paper_mode = not bool(getattr(_cfg, "IBKR_LIVE", False))
    _model001_engine = Model001AlgoEngine(paper_mode=target_paper_mode)
    try:
        _model001_engine.load_models()
    except Exception:
        traceback.print_exc()

    # Session BP snapshot — must be re-read from the new account on the
    # next IBKR account update, not carried over from the prior mode.
    _session_starting_equity = 0.0
    _session_starting_equity_date = None

    # Health monitor counters
    _l2_last_update_ts = 0.0
    _l2_update_count = 0
    _l2_health_last_warn_ts = 0.0

    # Fair-value re-cal timestamp — force a re-calibrate on next tick.
    _fv_last_recal = 0.0

    # Prev-close cache — clear so the new gateway repopulates from its
    # own SIP/regular-session snapshot. The state dict holds it under
    # "prev_close"; the refresh-once-after-4PM flag also resets so the
    # post-close refresh re-fires on the new gateway if needed.
    try:
        state["prev_close"] = None
        state["gap_pct"] = None
        _prev_close_refreshed_today = False
    except Exception:
        traceback.print_exc()

    # F4 fix (2026-05-14 audit): reset cached account/BP snapshots so
    # paper buying-power / portfolio values don't leak into live trades
    # during the ~3-30s window before the new gateway's first
    # accountSummary arrives. Without this, position-sizing on the
    # first new-mode entry used STALE pre-swap numbers.
    global _bp_cache, _account_cache, _last_ibkr_bp, _account_last, _bp_last
    try:
        _bp_cache = {"ibkr": 0.0}
        _account_cache = {
            "portfolio_value": 0.0, "today_pnl": 0.0,
            "today_change_pct": 0.0, "ibkr": {},
        }
        _last_ibkr_bp = 0.0
        _account_last = 0.0
        _bp_last = 0.0
    except Exception:
        traceback.print_exc()

    # NB: callbacks list is intentionally NOT touched. The model001
    # callbacks (`_m002_stock_cb` etc., registered in start_streams) are
    # closures over the module-level `_model001_engine` global. Reassigning
    # that global in this function makes the closures pick up the new
    # engine on their next invocation; no re-registration needed.


# F-CON-004: callback lists are mutated from the registration thread
# (boot, mode swap) AND iterated from the IBKR worker thread on every
# tick. List iteration under concurrent append is undefined behavior in
# CPython — observed in practice as dropped/duplicated callback fires.
# RLock protects mutation; the fire-* path snapshots to a local tuple
# (cheap — handful of items) before iterating outside the lock so a
# slow callback doesn't block new registrations.
_callbacks_lock = threading.RLock()


def register_stock_callback(name: str, fn) -> None:
    """Register a callback for every TSLA stock quote tick."""
    with _callbacks_lock:
        _callbacks_stock.append((name, fn))
    print(f"[STREAM] Registered stock callback: {name}")


def register_option_callback(name: str, fn) -> None:
    """Register a callback for every option quote tick."""
    with _callbacks_lock:
        _callbacks_option.append((name, fn))
    print(f"[STREAM] Registered option callback: {name}")


def register_trade_callback(name: str, fn) -> None:
    """Register a callback for every TSLA trade tick."""
    with _callbacks_lock:
        _callbacks_trade.append((name, fn))
    print(f"[STREAM] Registered trade callback: {name}")


def _fire_stock_callbacks(price: float, bid: float, ask: float, ts: float) -> None:
    with _callbacks_lock:
        snapshot = tuple(_callbacks_stock)
    for name, fn in snapshot:
        try:
            fn(price, bid, ask, ts)
        except Exception:
            print(f"[CALLBACK] {name} stock error: {traceback.format_exc()}")


def _fire_option_callbacks(osi: str, bid: float, ask: float, ts: float) -> None:
    with _callbacks_lock:
        snapshot = tuple(_callbacks_option)
    for name, fn in snapshot:
        try:
            fn(osi, bid, ask, ts)
        except Exception:
            print(f"[CALLBACK] {name} option error: {traceback.format_exc()}")


def _fire_trade_callbacks(size: int, signed: int, ts: float) -> None:
    with _callbacks_lock:
        snapshot = tuple(_callbacks_trade)
    for name, fn in snapshot:
        try:
            fn(size, signed, ts)
        except Exception:
            print(f"[CALLBACK] {name} trade error: {traceback.format_exc()}")

# ── Shared state ─────────────────────────────────────────────
state = {
    "tsla_bid": None,
    "tsla_ask": None,
    "tsla_mid": None,
    "prev_close": None,       # yesterday's regular-session close (IBKR)
    "gap_pct": None,           # % change from prev_close — the only number we show
    "expiration": None,
    "best_long": None,
    "best_short": None,
    "last_tick": None,
    "stream_status": "starting",
    "stock_stream_status": "starting",
    "option_stream_status": "starting",
    "trading_stream_status": "starting",
    # ── Volume flow ──
    "buy_vol_2m": 0,      # buyer-initiated share volume, rolling 2 min
    "sell_vol_2m": 0,     # seller-initiated share volume, rolling 2 min
    "flow_pct": 50,       # buy_vol / total * 100, 0-100
    "buy_vol_today": 0,   # buyer-initiated share volume, full session
    "sell_vol_today": 0,  # seller-initiated share volume, full session
    "flow_pct_today": 50, # buy_vol_today / total_vol_today * 100
    "total_vol_today": 0, # all TSLA share volume since market open (session accumulator)
    # ── Option premium flow ──
    "option_bull_prem_2m": 0.0,
    "option_bear_prem_2m": 0.0,
    "option_flow_pct": 50,
    "option_bull_prem_today": 0.0,
    "option_bear_prem_today": 0.0,
    "option_flow_pct_today": 50,
    "option_total_premium_today": 0.0,
    # ── ATM greek context ──
    "atm_iv": None,
    "atm_gamma": None,
    "atm_iv_change_5m_pct": 0.0,
    "session_volume_ratio": 1.0,
    # ── BSM Fair Value (global, shared) ──
    "fv_long": None,    # {fair_value, delta, gamma, theta, vega, iv, edge, recommended_limit}
    "fv_short": None,
    # ── Trading halt / LULD ──
    "tsla_halted": False,       # True if TSLA is halted
    "tsla_halt_reason": None,   # halt reason code
    "tsla_halt_ts": None,       # when halt started
    "luld_upper": None,         # LULD upper band
    "luld_lower": None,         # LULD lower band
    "luld_indicator": None,     # LULD indicator value
    "luld_ts": None,            # last LULD update
}
_lock = threading.Lock()

# Live option quotes from OPRA WebSocket — keyed by OSI symbol
_option_quotes = {}  # osi_symbol -> {"bid", "ask", "mid", "spread", "strike", "type"}
_option_quotes_lock = threading.Lock()

# Option metadata from initial chain fetch (greeks, etc.)
_option_meta = {}  # osi_symbol -> {"delta", "gamma", "theta", "strike", "type"}
_option_meta_lock = threading.Lock()

# Anchor price for strike range — re-subscribe when TSLA moves >$15
_anchor_price = None
_anchor_lock = threading.Lock()
_reanchor_event = threading.Event()  # signaled when anchor drifts

# Currently subscribed option symbols
_subscribed_symbols = set()

# Expiration date — auto-refreshed at each trading day start
_expiration = None
_expiration_refreshed_today = False
_last_expiration_check_date = None
_last_expiration_refresh_attempt = 0.0

# Option-chain health watchdog state. Continuous RTH check that the
# option chain is actually delivering quotes — auto-recovers a zombie
# subscription (2026-05-20 incident: after-hours restart left the chain
# subscribed but quote-dead all session, m002 couldn't trade).
_option_chain_first_empty_ts = 0.0      # when quotes first went empty in RTH
_option_chain_last_resub_ts = 0.0       # last forced re-subscribe attempt
_option_chain_health_warn_ts = 0.0      # log rate-limit
_OPTION_CHAIN_EMPTY_GRACE_S = 45.0      # tolerate this long before recovering
_OPTION_CHAIN_RESUB_COOLDOWN_S = 90.0   # min seconds between re-subscribe attempts
_OPTION_CHAIN_MIN_QUOTES = 3            # below this = "chain effectively dead"

# Buying power cache
_bp_cache = {"ibkr": 0.0}
_bp_last = 0.0  # start at 0 so first fetch is immediate
_last_ibkr_bp = 0.0

# Session-starting equity snapshot — frozen once per trading day on the
# first successful BP read. Used as the BUDGET REFERENCE for both manual
# and algo sizing, so manual taking 30% at 9am doesn't shrink the algo's
# 30% calculation later. Live BP is still used for affordability checks
# (can we actually afford this order right now?), but never for the 30%
# budget base.
_session_starting_equity: float = 0.0
_session_starting_equity_date: str | None = None
_account_cache = {
    "portfolio_value": 0.0,
    "today_pnl": 0.0,
    "today_change_pct": 0.0,
    "ibkr": {},
}
_account_last = 0.0

# Scoring throttle
_last_score_time = 0.0
_last_stock_ws_ts = 0.0
_last_option_ws_ts = 0.0
_last_greeks_ts = 0.0  # greeks refresh is slow (2 REST calls) — throttle to 60s

# ── Volume flow data ──────────────────────────────────────────
# Classify each TSLA trade as buyer or seller initiated via Lee-Ready tick rule:
#   price >= ask  → buyer initiated (buy volume)
#   price <= bid  → seller initiated (sell volume)
#   mid-spread    → inherit last direction
_trade_ticks: deque = deque()   # (timestamp, signed_volume)
_last_trade_direction: int = 1  # +1 buy, -1 sell — for mid-spread prints
_total_vol_today: int = 0       # session accumulator — all prints, reset at midnight ET
_buy_vol_today: int = 0
_sell_vol_today: int = 0
_total_vol_date: str = ""       # tracks current ET date for daily reset

_option_trade_ticks: deque = deque()  # (timestamp, signed_bullish_premium)
_last_option_trade_direction: dict[str, int] = {}  # osi -> +1 buy, -1 sell
_option_bull_premium_today: float = 0.0
_option_bear_premium_today: float = 0.0
_option_flow_date: str = ""
_atm_greek_history: deque = deque(maxlen=64)  # (timestamp, iv, gamma)
_last_atm_greek_snapshot_ts: float = 0.0

def _update_volume_delta():
    """Recompute rolling 2-minute buy/sell volume from trade ticks."""
    now = time.time()
    buy_2m = sell_2m = 0
    for ts, v in _trade_ticks:
        if now - ts <= 120:
            if v > 0: buy_2m += v
            else:     sell_2m += abs(v)
    total = buy_2m + sell_2m
    pct = round(buy_2m / total * 100) if total > 0 else 50
    day_total = _buy_vol_today + _sell_vol_today
    day_pct = round(_buy_vol_today / day_total * 100) if day_total > 0 else 50
    with _lock:
        state["buy_vol_2m"] = buy_2m
        state["sell_vol_2m"] = sell_2m
        state["flow_pct"] = pct
        state["buy_vol_today"] = _buy_vol_today
        state["sell_vol_today"] = _sell_vol_today
        state["flow_pct_today"] = day_pct
        state["total_vol_today"] = _total_vol_today


def _update_option_flow_delta():
    """Recompute rolling bullish/bearish option premium flow from option trades."""
    now = time.time()
    bull_2m = bear_2m = 0.0
    for ts, signed_premium in _option_trade_ticks:
        if now - ts <= 120:
            if signed_premium > 0:
                bull_2m += signed_premium
            else:
                bear_2m += abs(signed_premium)

    total = bull_2m + bear_2m
    pct = round(bull_2m / total * 100) if total > 0 else 50
    day_total = _option_bull_premium_today + _option_bear_premium_today
    day_pct = round(_option_bull_premium_today / day_total * 100) if day_total > 0 else 50

    with _lock:
        state["option_bull_prem_2m"] = round(bull_2m, 2)
        state["option_bear_prem_2m"] = round(bear_2m, 2)
        state["option_flow_pct"] = pct
        state["option_bull_prem_today"] = round(_option_bull_premium_today, 2)
        state["option_bear_prem_today"] = round(_option_bear_premium_today, 2)
        state["option_flow_pct_today"] = day_pct
        state["option_total_premium_today"] = round(day_total, 2)


def _update_atm_greek_snapshot(tsla_mid: float):
    """Track the nearest-ATM IV/gamma context from cached chain greeks."""
    global _last_atm_greek_snapshot_ts

    now = time.time()
    if tsla_mid <= 0 or (now - _last_atm_greek_snapshot_ts) < 20:
        return
    _last_atm_greek_snapshot_ts = now

    with _option_meta_lock:
        meta_items = list(_option_meta.values())

    nearest_call = None
    nearest_put = None
    for meta in meta_items:
        strike = float(meta.get("strike") or 0.0)
        if strike <= 0:
            continue
        dist = abs(strike - tsla_mid)
        if meta.get("type") == "call":
            if nearest_call is None or dist < nearest_call[0]:
                nearest_call = (dist, meta)
        elif meta.get("type") == "put":
            if nearest_put is None or dist < nearest_put[0]:
                nearest_put = (dist, meta)

    iv_values = []
    gamma_values = []
    for picked in (nearest_call, nearest_put):
        if not picked:
            continue
        meta = picked[1]
        iv = meta.get("iv")
        gamma = meta.get("gamma")
        if iv is not None:
            iv_values.append(float(iv))
        if gamma is not None:
            gamma_values.append(float(gamma))

    atm_iv = round(sum(iv_values) / len(iv_values), 4) if iv_values else None
    atm_gamma = round(sum(gamma_values) / len(gamma_values), 4) if gamma_values else None

    if atm_iv is not None or atm_gamma is not None:
        _atm_greek_history.append((now, float(atm_iv or 0.0), float(atm_gamma or 0.0)))

    iv_change_pct = 0.0
    if atm_iv and _atm_greek_history:
        target = now - 300.0
        prior_iv = None
        for ts, iv_val, _ in reversed(_atm_greek_history):
            if ts <= target and iv_val > 0:
                prior_iv = iv_val
                break
        if prior_iv is None:
            for ts, iv_val, _ in _atm_greek_history:
                if iv_val > 0:
                    prior_iv = iv_val
                    break
        if prior_iv and prior_iv > 0:
            iv_change_pct = ((atm_iv - prior_iv) / prior_iv) * 100.0

    with _lock:
        state["atm_iv"] = atm_iv
        state["atm_gamma"] = atm_gamma
        state["atm_iv_change_5m_pct"] = round(iv_change_pct, 2)


_stock_stream = None
_option_stream = None
_stop_event = threading.Event()


def _refresh_buying_power(force: bool = False):
    """Refresh IBKR buying-power cache."""
    global _bp_last, _last_ibkr_bp

    now = time.time()
    if not force and now - _bp_last <= 30:
        return

    _bp_last = now
    from project003.broker.services import get_ibkr_buying_power
    try:
        _bp_cache["ibkr"] = get_ibkr_buying_power()
        _last_ibkr_bp = _bp_cache["ibkr"]
        _maybe_snapshot_session_equity()
    except Exception:
        traceback.print_exc()


def _maybe_snapshot_session_equity():
    """Snapshot starting equity once per trading day.

    Uses IBKR's PreviousDayEquityWithLoanValue (yesterday's close) as the
    "morning allocation" — independent of when the snapshot fires during
    the day, so a service restart mid-session still picks up the correct
    starting reference instead of post-deployment BuyingPower (which is
    NetLiq − cash deployed in positions and would shrink the pool every
    time a trade was open at restart).

    Day-rollover detection uses America/New_York date.
    """
    global _session_starting_equity, _session_starting_equity_date
    try:
        from zoneinfo import ZoneInfo as _ZI
        import datetime as _dt
        today = _dt.datetime.now(_ZI("America/New_York")).date().isoformat()
    except Exception:
        return
    if _session_starting_equity_date == today:
        return

    # Primary: yesterday's closing equity (stable, doesn't drift with PnL).
    equity = 0.0
    try:
        from project003.broker.services import get_account_summary
        summary = get_account_summary() or {}
        equity = float(summary.get("start_equity") or 0.0)
    except Exception:
        equity = 0.0
    # Fallback: NetLiquidation (today's equity inclusive of PnL — still
    # better than BuyingPower since it isn't shrunk by deployed positions).
    if equity <= 0:
        try:
            equity = float(summary.get("portfolio_value") or 0.0)
        except Exception:
            equity = 0.0
    # Last-ditch fallback: BuyingPower (the old behavior, only used if the
    # account-summary path is broken).
    if equity <= 0:
        equity = float(_bp_cache.get("ibkr", 0.0) or 0.0)
    if equity <= 0:
        return
    _session_starting_equity = equity
    _session_starting_equity_date = today
    print(f"[SESSION] Starting-equity snapshot for {today}: ${equity:,.2f}")


def get_session_starting_equity() -> float:
    """Return today's starting-equity snapshot. Zero before first BP read."""
    return float(_session_starting_equity or 0.0)


def _refresh_account_summary(force: bool = False):
    # F-STC-008: missing `global _last_ibkr_bp` declaration made the
    # `_last_ibkr_bp = ...` at the end create a function-local variable,
    # so the module-level value (consumed by ws_producers._emit_account
    # and _emit_best_candidates for affordability sizing) was never
    # updated from this path.
    global _account_last, _account_cache, _last_ibkr_bp

    now = time.time()
    if not force and now - _account_last <= 15:
        return

    _account_last = now
    from project003.broker.services import get_effective_account_summary, get_ibkr_buying_power

    try:
        _account_cache = get_effective_account_summary()
    except Exception:
        traceback.print_exc()

    try:
        _bp_cache["ibkr"] = get_ibkr_buying_power()
        _last_ibkr_bp = _bp_cache["ibkr"]
        _maybe_snapshot_session_equity()
    except Exception:
        traceback.print_exc()


def _session_volume_ratio_snapshot(total_today: float) -> float:
    try:
        from zoneinfo import ZoneInfo
        import datetime as _dt

        et = ZoneInfo("America/New_York")
        now = _dt.datetime.now(et)
        market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
        market_close = now.replace(hour=16, minute=0, second=0, microsecond=0)
        if now <= market_open:
            minutes_since_open = 2.0
        elif now >= market_close:
            minutes_since_open = 390.0
        else:
            minutes_since_open = max((now - market_open).total_seconds() / 60.0, 2.0)
        expected = max(minutes_since_open / 390.0, 0.01)
        avg_so_far = total_today / expected if expected > 0 else 0.0
        recent_total = float(state.get("buy_vol_2m", 0) or 0) + float(state.get("sell_vol_2m", 0) or 0)
        recent_rate = recent_total / 2.0
        avg_rate = avg_so_far / max(minutes_since_open, 1.0)
        if avg_rate <= 0:
            return 1.0
        return round(max(recent_rate / avg_rate, 0.0), 2)
    except Exception:
        return 1.0


def _is_connection_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "connection limit exceeded" in msg or "http 429" in msg


def _recompute_stream_status():
    with _lock:
        stock_status = state.get("stock_stream_status", "starting")
        option_status = state.get("option_stream_status", "starting")
        if stock_status == "live" and option_status == "live":
            state["stream_status"] = "live"
        elif stock_status == "blocked" or option_status == "blocked":
            state["stream_status"] = "blocked"
        elif stock_status == "error" or option_status == "error":
            state["stream_status"] = "error"
        else:
            state["stream_status"] = "polling"


def _is_ibkr_connected() -> bool:
    """Check if IBKR L2 stream is connected."""
    try:
        from project003.data.l2_stream import get_l2_stream
        return get_l2_stream()._connected
    except Exception:
        return False


def _build_strike_symbols(tsla_mid: float, expiration) -> list[str]:
    """Build OSI symbols for ±$20 strikes around current price.

    TSLA uses $2.50 strike intervals for weeklies.
    ±$20 = 16 strikes each way = ~32 strikes × 2 (call+put) = ~64 symbols.
    Wide enough to cover a $15-20 intraday move without re-subscribing.
    """
    base_strike = round(tsla_mid / 2.5) * 2.5

    symbols = []
    exp_str = expiration.strftime("%y%m%d")

    # Subscribe ATM-out so if IBKR drops the tail of the subscription queue
    # (which it has historically — see throttle in l2_stream._process_pending_options),
    # the dropped strikes are at the extremes rather than all-on-one-side.
    # Order: offset 0, +1, -1, +2, -2, ..., +8, -8
    offsets = [0]
    for d in range(1, 9):
        offsets.append(d)
        offsets.append(-d)

    for offset in offsets:
        strike = base_strike + (offset * 2.5)
        if strike <= 0:
            continue
        strike_str = f"{int(strike * 1000):08d}"
        symbols.append(f"TSLA{exp_str}C{strike_str}")
        symbols.append(f"TSLA{exp_str}P{strike_str}")

    return symbols


def _fetch_greeks_for_symbols(symbols: list[str], expiration):
    """Fetch greeks via IBKR model greeks from subscribed option tickers."""
    try:
        from project003.data.l2_stream import get_l2_stream
        l2 = get_l2_stream()
        if not l2._ib or not l2._connected:
            return

        for osi in symbols:
            if osi not in l2._option_contracts:
                continue
            contract = l2._option_contracts[osi]
            for ticker in l2._ib.tickers():
                if ticker.contract and ticker.contract.conId == contract.conId:
                    strike = float(contract.strike)
                    opt_type = "call" if contract.right == "C" else "put"
                    meta = {
                        "strike": strike,
                        "type": opt_type,
                        "delta": None,
                        "gamma": None,
                        "theta": None,
                        "iv": None,
                    }
                    try:
                        g = ticker.modelGreeks
                        if g:
                            meta["delta"] = float(g.delta) if g.delta else None
                            meta["gamma"] = float(g.gamma) if g.gamma else None
                            meta["theta"] = float(g.theta) if g.theta else None
                            meta["iv"] = float(g.impliedVol) if g.impliedVol else None
                    except Exception:
                        pass
                    with _option_meta_lock:
                        _option_meta[osi] = meta
                    break
    except Exception:
        traceback.print_exc()


def _score_and_pick(direction: str, tsla_mid: float, affordability_bp: float) -> Optional[dict]:
    """Pick best option from live WebSocket quotes + cached greeks."""
    from project003.shared.scoring import OptionCandidate, pick_best_option

    opt_type = "call" if direction == "long" else "put"
    candidates = []

    with _option_quotes_lock:
        quotes = dict(_option_quotes)
    with _option_meta_lock:
        meta = dict(_option_meta)

    _OPTION_QUOTE_MAX_AGE_S = 5.0  # F42: reject quotes older than this
    _now = time.time()
    for osi, q in quotes.items():
        # F42 fix (2026-05-14 audit): drop stale per-symbol quotes.
        # A slow-quoted OTM wing whose last update is >5s old must NOT
        # be a tradeable candidate — we'd be scoring (and potentially
        # ordering against) a frozen bid/ask.
        q_ts = q.get("ts", 0.0)
        if q_ts > 0 and (_now - q_ts) > _OPTION_QUOTE_MAX_AGE_S:
            continue
        # Filter by type
        is_call = osi[-9] == "C"
        if (opt_type == "call" and not is_call) or (opt_type == "put" and is_call):
            continue

        bid = q["bid"]
        ask = q["ask"]
        if ask <= 0 or bid <= 0:
            continue

        mid = (bid + ask) / 2
        spread = ask - bid
        strike = int(osi[-8:]) / 1000

        # Get greeks from metadata
        m = meta.get(osi, {})

        candidates.append(OptionCandidate(
            osi_symbol=osi,
            strike=strike,
            option_type=opt_type,
            expiration=str(_expiration) if _expiration else "",
            bid=bid,
            ask=ask,
            mid=mid,
            spread=spread,
            spread_pct=(spread / mid * 100) if mid > 0 else 999,
            volume=0,
            open_interest=0,
            delta=m.get("delta"),
            gamma=m.get("gamma"),
            theta=m.get("theta"),
            iv=m.get("iv"),
        ))

    if not candidates:
        return None

    # Get gap_pct from state
    with _lock:
        gap_pct = state.get("gap_pct") or 0.0

    best = pick_best_option(
        candidates=candidates,
        tsla_mid=tsla_mid,
        gap_pct=gap_pct,
        direction=direction,
        buying_power=affordability_bp,
    )

    if best is None:
        return None

    return {
        "osi_symbol": best.osi_symbol,
        "strike": best.strike,
        "bid": best.bid,
        "ask": best.ask,
        "mid": best.mid,
        "spread": round(best.spread, 2),
        "spread_pct": round(best.spread_pct, 2),
        "delta": best.delta,
        "gamma": best.gamma,
        "theta": best.theta,
        "iv": best.iv,
        "score": best.score,
        "contracts": best.contracts,
        "total_contracts": best.total_contracts,
    }


def _rescore():
    """Re-score options from live quotes. Throttled to 20x/sec."""
    global _last_score_time
    now = time.time()
    if now - _last_score_time < 0.05:
        return
    _last_score_time = now

    with _lock:
        tsla_mid = state["tsla_mid"]
    if tsla_mid is None:
        return

    # Affordability budget = capital × 30% hardcap. The user's per-trade
    # position_pct is applied DOWNSTREAM by _calc_affordable_contracts,
    # so this is the maximum-possible spend (when user picks 100% of 30%).
    # Paper mode: PAPER_MANUAL_ALLOCATION (fixed pool, immune to live BP).
    # Live mode:  session-starting-equity snapshot — does NOT shrink as
    #             trades are entered, so manual + algo each get a real
    #             30% off the same starting reference.
    from project003 import config as _cfg
    HARD_CAP = 0.30
    if not getattr(_cfg, "IBKR_LIVE", False):
        capital = float(getattr(_cfg, "PAPER_MANUAL_ALLOCATION", 3000.0))
    else:
        capital = get_session_starting_equity()
        if capital <= 0:
            capital = float(_bp_cache.get("ibkr", 0.0) or 0.0)
    affordability_bp = capital * HARD_CAP
    best_long  = _score_and_pick("long",  tsla_mid, affordability_bp)
    best_short = _score_and_pick("short", tsla_mid, affordability_bp)
    _update_atm_greek_snapshot(tsla_mid)

    with _lock:
        session_volume_ratio = _session_volume_ratio_snapshot(
            float(state.get("total_vol_today") or 0.0)
        )

    with _lock:
        state["best_long"] = best_long
        state["best_short"] = best_short
        state["session_volume_ratio"] = session_volume_ratio

    # Re-calibrate fair value engines when best option changes
    global _fv_last_recal
    now = time.time()
    if now - _fv_last_recal >= _fv_recal_interval:
        _fv_last_recal = now
        try:
            _fv_calibrate_from_best("long")
            _fv_calibrate_from_best("short")
        except Exception:
            pass


def _minutes_to_close() -> float:
    """Minutes until 16:00 ET market close."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    diff = (close - now).total_seconds() / 60.0
    return max(diff, 0.0)


def _fv_calibrate_from_best(direction: str):
    """Calibrate fair value engine from the current best option."""
    with _lock:
        tsla_mid = state.get("tsla_mid")
        best = state.get("best_long") if direction == "long" else state.get("best_short")
    if not tsla_mid or not best:
        return

    bid = best.get("bid", 0)
    ask = best.get("ask", 0)
    strike = best.get("strike", 0)
    opt_type = best.get("option_type", "call" if direction == "long" else "put")
    if bid <= 0 or ask <= 0 or strike <= 0:
        return

    mins = _minutes_to_close()
    fv_engine = _fv_long if direction == "long" else _fv_short
    with _fv_lock:
        fv_engine.calibrate(
            tsla=tsla_mid, strike=strike,
            bid=bid, ask=ask,
            minutes_to_close=mins,
            option_type=opt_type,
        )


def _fv_reprice_on_stock_tick(tsla_mid: float):
    """Reprice fair value on every TSLA tick. ~5μs per engine."""
    mins = _minutes_to_close()
    with _fv_lock:
        for direction, fv_engine in [("long", _fv_long), ("short", _fv_short)]:
            if not fv_engine.calibrated:
                continue
            result = fv_engine.reprice(tsla=tsla_mid, minutes_to_close=mins)
            if result:
                with _lock:
                    state["fv_" + direction] = {
                        "fair_value": result.fair_value,
                        "delta": result.delta,
                        "gamma": result.gamma,
                        "theta": result.theta,
                        "vega": result.vega,
                        "iv": result.iv,
                        "edge": result.edge,
                        "recommended_limit": result.recommended_limit,
                    }


def _fv_reprice_on_option_quote(osi: str, bid: float, ask: float):
    """Update fair value when the best option's quote changes."""
    mins = _minutes_to_close()
    with _lock:
        tsla_mid = state.get("tsla_mid")
        best_long = state.get("best_long")
        best_short = state.get("best_short")

    if not tsla_mid:
        return

    # Check if this quote is for our tracked option
    for direction, best, fv_engine in [
        ("long", best_long, _fv_long),
        ("short", best_short, _fv_short),
    ]:
        if not best or best.get("osi_symbol") != osi:
            continue
        with _fv_lock:
            if not fv_engine.calibrated:
                continue
            # Re-calibrate IV from fresh quote
            fv_engine.recalibrate_iv(tsla_mid, bid, ask, mins)
            result = fv_engine.reprice(tsla=tsla_mid, minutes_to_close=mins,
                                       bid=bid, ask=ask)
            if result:
                with _lock:
                    state["fv_" + direction] = {
                        "fair_value": result.fair_value,
                        "delta": result.delta,
                        "gamma": result.gamma,
                        "theta": result.theta,
                        "vega": result.vega,
                        "iv": result.iv,
                        "edge": result.edge,
                        "recommended_limit": result.recommended_limit,
                    }


_prev_close_refreshed_today = False
_regular_hours_cleared = False

def _maybe_refresh_prev_close():
    """After 4 PM ET, update prev_close to today's close so gap_pct
    becomes the after-hours change. Resets at 9:30 AM next day."""
    global _prev_close_refreshed_today, _regular_hours_cleared
    from zoneinfo import ZoneInfo
    import datetime as _dt
    now_et = _dt.datetime.now(ZoneInfo("America/New_York"))
    h, m = now_et.hour, now_et.minute
    is_regular = (h > 9 or (h == 9 and m >= 30)) and h < 16

    if is_regular:
        # Reset so we refresh again after today's close
        _prev_close_refreshed_today = False
        _regular_hours_cleared = True
        return

    _regular_hours_cleared = False
    if _prev_close_refreshed_today:
        return
    # After 4 PM: set prev_close = today's close (from IBKR)
    try:
        from project003.data.options import get_previous_close
        pc = get_previous_close()
        if pc > 0:
            with _lock:
                state["prev_close"] = pc
            _prev_close_refreshed_today = True
            print(f"[PREV_CLOSE] Updated to today's close: ${pc:.2f}")
    except Exception:
        pass


def _maybe_refresh_expiration():
    """Auto-roll option expiration at each trading day start.

    _expiration is set once at bootstrap, which means a long-running server
    would keep using stale expirations day after day. This function checks
    daily and refreshes to the nearest valid expiry. If expiration changed,
    it re-subscribes the option chain so best_long/best_short stay valid.

    Runs from the background worker loop. One attempt per day on success,
    backoff-retry every 60s on failure.
    """
    global _expiration, _expiration_refreshed_today, _last_expiration_check_date
    global _last_expiration_refresh_attempt, _anchor_price

    from zoneinfo import ZoneInfo
    import datetime as _dt
    now_et = _dt.datetime.now(ZoneInfo("America/New_York"))

    # Reset the per-day flag when we cross to a new calendar day
    current_date = now_et.date()
    if _last_expiration_check_date != current_date:
        _expiration_refreshed_today = False
        _last_expiration_check_date = current_date

    if _expiration_refreshed_today:
        return

    # Only refresh on weekdays, from 6 AM ET onward (gives time before 9:30 open)
    if now_et.weekday() >= 5:
        return
    if now_et.hour < 6:
        return

    # Backoff — don't hammer IBKR with expiration queries on failure
    now_ts = time.time()
    if now_ts - _last_expiration_refresh_attempt < 60:
        return
    _last_expiration_refresh_attempt = now_ts

    try:
        from project003.data.options import get_expiration_date
        new_exp = get_expiration_date()
    except Exception as e:
        # Log once; next retry is in 60s via backoff
        print(f"[EXPIRATION] Refresh attempt failed: {e}")
        return

    if new_exp is None:
        return

    try:
        # Detect "subscriptions dead" case: expiration matches but option_quotes
        # is empty during market hours. This happens when a long-running server
        # holds zombie subscriptions to expired contracts (Issue 019).
        with _option_quotes_lock:
            quotes_alive = len(_option_quotes) > 0
        # Only treat as "dead" inside RTH (9:30–16:00 ET) — pre-market
        # genuinely has no quotes for many contracts.
        rth = (now_et.hour > 9 or (now_et.hour == 9 and now_et.minute >= 30)) \
              and now_et.hour < 16
        subscriptions_dead = rth and not quotes_alive

        if _expiration == new_exp and not subscriptions_dead:
            # Already on the right expiration and subscriptions look healthy
            _expiration_refreshed_today = True
            return

        old_exp = _expiration
        if subscriptions_dead and _expiration == new_exp:
            print(f"[EXPIRATION] Subscriptions dead on {new_exp} — forcing resubscribe")
        else:
            print(f"[EXPIRATION] Refreshing: {old_exp} -> {new_exp}")
        _expiration = new_exp
        with _lock:
            state["expiration"] = str(new_exp)

        # Re-subscribe option chain for the new expiration
        with _lock:
            tsla_mid = state.get("tsla_mid") or 0

        if tsla_mid > 0:
            new_symbols = _build_strike_symbols(tsla_mid, new_exp)
            _subscribed_symbols.clear()
            _subscribed_symbols.update(new_symbols)
            with _anchor_lock:
                _anchor_price = tsla_mid
            with _option_quotes_lock:
                _option_quotes.clear()
            with _option_meta_lock:
                _option_meta.clear()
            try:
                from project003.data.l2_stream import get_l2_stream
                get_l2_stream().subscribe_options(list(new_symbols))
            except Exception:
                traceback.print_exc()
            _fetch_greeks_for_symbols(list(new_symbols), new_exp)
            print(f"[EXPIRATION] Re-subscribed {len(new_symbols)} contracts for {new_exp}")

        _expiration_refreshed_today = True
    except Exception:
        traceback.print_exc()


def _update_price(tsla_mid: float, tsla_bid: float, tsla_ask: float):
    """Fast path — update TSLA price on every tick."""
    if tsla_mid <= 0:
        return
    global _last_stock_ws_ts
    with _lock:
        prev_close = state["prev_close"]
        # Only compute gap_pct if prev_close is actually loaded.
        # Null means "bootstrap hasn't finished" — UI will show "—" not "0%".
        gap_pct = round(((tsla_mid - prev_close) / prev_close * 100), 2) if prev_close else None
        _last_stock_ws_ts = time.time()
        state.update(
            tsla_bid=tsla_bid,
            tsla_ask=tsla_ask,
            tsla_mid=tsla_mid,
            gap_pct=gap_pct,
            last_tick=time.strftime("%H:%M:%S"),
            stock_stream_status="live",
        )
    _recompute_stream_status()

    # Reprice fair value on every TSLA tick (global, ~5μs)
    try:
        _fv_reprice_on_stock_tick(tsla_mid)
    except Exception:
        pass

    # Fire stock callbacks — each department processes independently
    _fire_stock_callbacks(tsla_mid, tsla_bid, tsla_ask, time.time())

    # Check if we need to re-anchor (TSLA moved >$15 from anchor)
    global _anchor_price
    with _anchor_lock:
        if _anchor_price is not None and abs(tsla_mid - _anchor_price) > 15:
            _anchor_price = None
            _reanchor_event.set()  # Wake option WS immediately


# ── L2 Health Check ─────────────────────────────────────────

def _check_l2_health():
    """Warn if L2 data stops flowing during market hours.
    Model001 needs continuous L2 updates for flex_3of7. If data
    goes silent for >30s during 9:30-16:00 ET, something is wrong."""
    global _l2_health_last_warn_ts
    from zoneinfo import ZoneInfo
    import datetime as dt

    now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    h, m = now_et.hour, now_et.minute

    # Only check during market hours (9:30 - 16:00 ET, weekdays)
    if now_et.weekday() >= 5:
        return
    if h < 9 or (h == 9 and m < 30) or h >= 16:
        return

    now_ts = time.time()
    gap = now_ts - _l2_last_update_ts if _l2_last_update_ts > 0 else 0

    if _l2_last_update_ts == 0:
        # Never received L2 data
        if now_ts - _l2_health_last_warn_ts > 60:
            _l2_health_last_warn_ts = now_ts
            print(f"[L2 HEALTH] WARNING: No L2 book data received yet! "
                  f"Model001 cannot evaluate entries without L2 data. "
                  f"Check IBKR connection (l2_updates={_l2_update_count})")
        # Treat "never received" as a stale gap large enough to trigger
        # the watchdog — same path zombie subscriptions take.
        try:
            from project003.services.l2_recovery import maybe_recover
            maybe_recover(l2_gap_s=999.0)
        except Exception:
            traceback.print_exc()
    elif gap > 30:
        if now_ts - _l2_health_last_warn_ts > 60:
            _l2_health_last_warn_ts = now_ts
            print(f"[L2 HEALTH] WARNING: L2 data gap {gap:.0f}s "
                  f"(last update {int(gap)}s ago, total updates={_l2_update_count}). "
                  f"Model001 ring buffer may be stale.")
        # Auto-recovery escalator: stage 1 at 60s, stage 2 at 120s,
        # stage 3 (gateway bounce) at 180s. See services/l2_recovery.py.
        try:
            from project003.services.l2_recovery import maybe_recover
            maybe_recover(l2_gap_s=gap)
        except Exception:
            traceback.print_exc()
    else:
        # L2 is healthy — reset the escalator so a future incident
        # starts fresh from stage 1.
        try:
            from project003.services.l2_recovery import reset as _l2rec_reset
            _l2rec_reset()
        except Exception:
            pass


def _check_option_chain_health(now_et=None):
    """Continuous RTH watchdog: if the option chain is delivering no
    quotes (zombie subscription), force a re-subscribe.

    2026-05-20 incident: an after-hours restart left the option chain
    subscribed to contracts that never delivered quotes once the market
    opened. `_maybe_refresh_expiration` runs only once per day and its
    dead-subscription check only triggers during RTH — if that single
    run happened pre-9:30, the dead chain was never detected. Every m002
    signal hit `no_option`, burned a daily-cap slot, and the session was
    lost. This watchdog runs every loop (~5s) and recovers within
    ~45s + 90s cooldown.

    `now_et` is injectable for tests; defaults to real ET wall-clock.
    """
    global _option_chain_first_empty_ts, _option_chain_last_resub_ts
    global _option_chain_health_warn_ts, _anchor_price

    from zoneinfo import ZoneInfo
    import datetime as dt

    if now_et is None:
        now_et = dt.datetime.now(ZoneInfo("America/New_York"))
    # Only during RTH (9:30–16:00 ET, weekdays). Outside RTH option
    # quotes are legitimately sparse/absent.
    if now_et.weekday() >= 5:
        return
    h, m = now_et.hour, now_et.minute
    if h < 9 or (h == 9 and m < 30) or h >= 16:
        # Outside RTH — reset the empty-timer so a fresh RTH starts clean.
        _option_chain_first_empty_ts = 0.0
        return

    now_ts = time.time()
    with _option_quotes_lock:
        n_quotes = sum(
            1 for q in _option_quotes.values()
            if (q.get("bid", 0) or 0) > 0 or (q.get("ask", 0) or 0) > 0
        )

    if n_quotes >= _OPTION_CHAIN_MIN_QUOTES:
        # Chain healthy — clear the empty timer.
        _option_chain_first_empty_ts = 0.0
        return

    # Chain is effectively dead. Start / continue the empty timer.
    if _option_chain_first_empty_ts == 0.0:
        _option_chain_first_empty_ts = now_ts
        return
    empty_for = now_ts - _option_chain_first_empty_ts
    if empty_for < _OPTION_CHAIN_EMPTY_GRACE_S:
        return  # within grace — quotes may just be warming up

    # Past grace. Warn (rate-limited) + attempt recovery (cooldown-limited).
    if now_ts - _option_chain_health_warn_ts > 60:
        _option_chain_health_warn_ts = now_ts
        print(f"[OPTION CHAIN HEALTH] WARNING: only {n_quotes} live option "
              f"quotes after {empty_for:.0f}s in RTH — chain looks zombie. "
              f"Forcing re-subscribe.")
    if now_ts - _option_chain_last_resub_ts < _OPTION_CHAIN_RESUB_COOLDOWN_S:
        return
    _option_chain_last_resub_ts = now_ts

    # Recovery: rebuild strike symbols + re-subscribe + clear stale caches.
    try:
        with _lock:
            tsla_mid = state.get("tsla_mid") or 0
        if tsla_mid <= 0 or _expiration is None:
            return
        new_symbols = _build_strike_symbols(tsla_mid, _expiration)
        _subscribed_symbols.clear()
        _subscribed_symbols.update(new_symbols)
        with _anchor_lock:
            _anchor_price = tsla_mid
        with _option_quotes_lock:
            _option_quotes.clear()
        with _option_meta_lock:
            _option_meta.clear()
        from project003.data.l2_stream import get_l2_stream
        get_l2_stream().subscribe_options(list(new_symbols))
        _fetch_greeks_for_symbols(list(new_symbols), _expiration)
        print(f"[OPTION CHAIN HEALTH] re-subscribed {len(new_symbols)} "
              f"contracts for {_expiration} (recovery)")
        try:
            from project003 import reliability as _rel
            _rel.alert("WARN", "option_chain_recovery",
                       f"Option chain was quote-dead in RTH — auto "
                       f"re-subscribed {len(new_symbols)} contracts.")
        except Exception:
            pass
    except Exception:
        traceback.print_exc()


# ── Background worker ────────────────────────────────────────

def _background_worker():
    """Chain discovery, greeks refresh, BP fetch. Runs in own thread."""
    global _expiration, _anchor_price

    from project003.data.options import get_expiration_date, get_session_closes, get_tsla_price

    # ── Parallel bootstrap: fetch prev close, TSLA price, and expiration
    #    at the same time so the OPRA WebSocket can connect ASAP.
    _closes_result = {"prev": 0.0}
    _tsla_result = {"val": None}
    _exp_result = {"val": None}

    def _fetch_closes():
        """Fetch prev_close and ALSO set state directly so even a late
        return (after the bootstrap join timeout) still populates the UI."""
        try:
            from project003.data.options import get_previous_close
            pc = get_previous_close()
            _closes_result["prev"] = pc
            if pc and pc > 0:
                with _lock:
                    # Only set if not already set by the main bootstrap path
                    if not state.get("prev_close"):
                        state["prev_close"] = pc
                        print(f"[PREV_CLOSE] Set via late fetch: ${pc:.2f}")
        except Exception:
            traceback.print_exc()

    def _fetch_tsla():
        try:
            _tsla_result["val"] = get_tsla_price()
        except Exception:
            traceback.print_exc()

    def _fetch_exp():
        try:
            _exp_result["val"] = get_expiration_date()
        except Exception:
            traceback.print_exc()

    threads = [
        threading.Thread(target=_fetch_closes, daemon=True),
        threading.Thread(target=_fetch_tsla, daemon=True),
        threading.Thread(target=_fetch_exp, daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    prev_close = _closes_result["prev"]
    if prev_close > 0:
        with _lock:
            state["prev_close"] = prev_close
        print(f"[STREAM] prev_close=${prev_close:.2f} (from IBKR)")
    else:
        print("[STREAM] WARNING: No prev_close available")

    _expiration = _exp_result["val"]
    with _lock:
        state["expiration"] = str(_expiration) if _expiration else None

    # Seed the UI from the REST TSLA quote
    q = _tsla_result["val"]
    if q and q["mid"] > 0:
        tsla_bid = q["bid"]
        tsla_ask = q["ask"]
        tsla_mid = q["mid"]
        gap_pct = round(((tsla_mid - prev_close) / prev_close * 100), 2) if prev_close else 0.0
        with _lock:
            state.update(
                tsla_bid=tsla_bid,
                tsla_ask=tsla_ask,
                tsla_mid=tsla_mid,
                gap_pct=gap_pct,
                last_tick=time.strftime("%H:%M:%S"),
                stock_stream_status="polling",
            )
        _recompute_stream_status()
        # Fire callbacks for REST polling path too
        _fire_stock_callbacks(tsla_mid, tsla_bid, tsla_ask, time.time())

    # Wait for a real, LIVE TSLA price from the IBKR L1 stream.
    #
    # IBKR's first `reqMktData` snapshot can be a delayed/cached value (e.g.
    # the price from when the gateway last fetched it minutes ago). Accepting
    # the first non-zero mid let us subscribe options around a stale strike
    # range — we then reanchored once the live tick arrived, but in the gap
    # the bot logged "Missing bracket" thousands of times and any entries
    # that fired during the window picked options on the wrong side.
    #
    # Confirm "live" by waiting for either:
    #   (a) a second mid different from the first (price moved → live ticks
    #       are flowing), OR
    #   (b) the first mid to remain steady for 4s (quiet moment, still live).
    # Total timeout extended to 15s to allow for both phases. After-hours
    # boots fall through to the prev_close fallback below.
    print("[STREAM] Waiting for live TSLA tick from IBKR...")
    _wait_start = time.time()
    first_mid = None
    first_ts = 0.0
    tsla_mid = 0.0
    while time.time() - _wait_start < 15:
        with _lock:
            cur = state["tsla_mid"] or 0
        if cur > 0:
            if first_mid is None:
                first_mid = cur
                first_ts = time.time()
                print(f"[STREAM] first tsla_mid=${cur:.2f} — waiting to confirm live...")
            elif abs(cur - first_mid) > 1e-6:
                tsla_mid = cur
                print(f"[STREAM] confirmed live tsla_mid=${cur:.2f} (first was ${first_mid:.2f})")
                break
            elif time.time() - first_ts > 4.0:
                tsla_mid = cur
                print(f"[STREAM] tsla_mid steady at ${cur:.2f} for 4s — accepting")
                break
        time.sleep(0.2)
    else:
        # Timeout. Falling back to prev_close is correct AFTER HOURS (IBKR
        # isn't sending live quotes), but during RTH it would mean
        # subscribing to options around a stale strike range. The main loop
        # handles "no tsla_mid yet" gracefully — it retries subscription
        # once the L1 stream catches up — so during RTH we drop through
        # WITHOUT setting tsla_mid, letting the main loop re-run.
        # NB: previously this referenced undefined `datetime` and
        # `ZoneInfo` (neither imported in this scope) — NameError on the
        # bootstrap-timeout path. See F-STC-013 / pyflakes baseline.
        import datetime
        from zoneinfo import ZoneInfo
        now_et = datetime.datetime.now(ZoneInfo("America/New_York"))
        in_rth = (
            now_et.weekday() < 5
            and (now_et.hour, now_et.minute) >= (9, 30)
            and (now_et.hour, now_et.minute) < (16, 0)
        )
        with _lock:
            tsla_mid = state["tsla_mid"]
            late_pc = state.get("prev_close")
        if late_pc and late_pc > 0:
            prev_close = float(late_pc)
        if not tsla_mid or tsla_mid <= 0:
            if in_rth:
                print("[STREAM] RTH bootstrap timeout — NOT falling back to prev_close. "
                      "Main loop will retry subscription when L1 stream catches up.")
            else:
                fallback = prev_close
                if fallback > 0:
                    with _lock:
                        state["tsla_mid"] = fallback
                        state["tsla_bid"] = fallback
                        state["tsla_ask"] = fallback
                        state["gap_pct"] = round(((fallback - prev_close) / prev_close * 100), 2) if prev_close > 0 else 0.0
                    tsla_mid = fallback
                    print(f"[STREAM] After-hours bootstrap — using close price: ${fallback:.2f}")
                else:
                    print("[STREAM] WARNING: No TSLA price available — entering main loop, will retry")
    if tsla_mid and tsla_mid > 0:
        print(f"[STREAM] Got TSLA price: ${tsla_mid:.2f}")

    # Build initial strike range and subscribe via IBKR
    with _lock:
        tsla_mid = state["tsla_mid"]
    print(f"[STREAM] Bootstrap: prev_close={state.get('prev_close')}, tsla_mid={tsla_mid}, expiration={_expiration}")
    if not _expiration:
        print("[STREAM] WARNING: No expiration found — retrying...")
        from project003.data.options import get_expiration_date
        try:
            _expiration = get_expiration_date()
            with _lock:
                state["expiration"] = str(_expiration) if _expiration else None
            print(f"[STREAM] Retry got expiration: {_expiration}")
        except Exception:
            traceback.print_exc()
    if _expiration and tsla_mid:
        symbols = _build_strike_symbols(tsla_mid, _expiration)
        _subscribed_symbols.update(symbols)
        with _anchor_lock:
            _anchor_price = tsla_mid
        _fetch_greeks_for_symbols(symbols, _expiration)
        # Subscribe IBKR to stream option quotes going forward
        try:
            from project003.data.l2_stream import get_l2_stream
            get_l2_stream().subscribe_options(list(symbols))
        except Exception:
            traceback.print_exc()
        _rescore()

    # Main loop
    while True:
        if _stop_event.is_set():
            return
        try:
            global _last_greeks_ts
            with _lock:
                tsla_mid = state["tsla_mid"]
                pc = state.get("prev_close")

            # Retry prev_close if bootstrap didn't get one
            if not pc or pc <= 0:
                try:
                    from project003.data.options import get_previous_close
                    new_pc = get_previous_close()
                    if new_pc and new_pc > 0:
                        with _lock:
                            state["prev_close"] = new_pc
                        print(f"[PREV_CLOSE] Recovered via background retry: ${new_pc:.2f}")
                except Exception:
                    pass

            if _expiration:
                # Refresh greeks every 60s — 2 slow REST calls, no need to hammer
                now_ts = time.time()
                if now_ts - _last_greeks_ts >= 60:
                    _last_greeks_ts = now_ts
                    _fetch_greeks_for_symbols(list(_subscribed_symbols), _expiration)

                # If no WebSocket option quotes, fall back to REST
                with _option_quotes_lock:
                    has_ws_quotes = len(_option_quotes) > 0
                if not has_ws_quotes:
                    with _lock:
                        if state.get("option_stream_status") not in ("blocked", "error"):
                            state["option_stream_status"] = "polling"
                    _recompute_stream_status()

            # Stock quotes come from IBKR L2 stream — no REST fallback needed
            pass

            # Retry the initial option subscription if bootstrap skipped it.
            # Happens when the IBKR gateway wasn't ready during bootstrap (so
            # `tsla_mid` and/or `_expiration` were still missing). Once both
            # become available, we subscribe to the live chain here so the
            # bot doesn't sit idle waiting for the next reanchor event.
            if (
                _expiration
                and tsla_mid
                and tsla_mid > 0
                and not _subscribed_symbols
            ):
                symbols = _build_strike_symbols(tsla_mid, _expiration)
                _subscribed_symbols.update(symbols)
                with _anchor_lock:
                    _anchor_price = tsla_mid
                try:
                    from project003.data.l2_stream import get_l2_stream as _gl2
                    _gl2().subscribe_options(list(symbols))
                    _fetch_greeks_for_symbols(list(symbols), _expiration)
                    print(f"[STREAM] Late bootstrap subscribed at ${tsla_mid:.2f}, "
                          f"{len(symbols)} symbols")
                except Exception:
                    traceback.print_exc()

            # Handle reanchor — TSLA moved >$15 from anchor, resubscribe options
            if _reanchor_event.is_set():
                _reanchor_event.clear()
                if _expiration and tsla_mid:
                    new_symbols = _build_strike_symbols(tsla_mid, _expiration)
                    _subscribed_symbols.clear()
                    _subscribed_symbols.update(new_symbols)
                    with _anchor_lock:
                        _anchor_price = tsla_mid
                    with _option_quotes_lock:
                        _option_quotes.clear()
                    try:
                        from project003.data.l2_stream import get_l2_stream
                        get_l2_stream().subscribe_options(list(new_symbols))
                    except Exception:
                        traceback.print_exc()
                    _fetch_greeks_for_symbols(list(new_symbols), _expiration)
                    print(f"[STREAM] Reanchored options at ${tsla_mid:.2f}, {len(new_symbols)} symbols")

            # Refresh buying power every 30s
            _refresh_buying_power()
            _refresh_account_summary()

            now = time.time()
            with _lock:
                # Stock: TSLA ticks 5–50× per second during RTH, so a 1.5s gap
                # is a real signal that the stream stalled.
                if now - _last_stock_ws_ts > 1.5 and state.get("stock_stream_status") == "live":
                    state["stock_stream_status"] = "polling"
                # Options: 34 subscribed contracts, many OTM. OTM 0DTE options
                # naturally have 3–8s gaps between quote updates as MMs only
                # refresh on stock moves. 1.5s was too tight — caused the UI
                # to oscillate between "EXECUTE" and "WAIT LIVE DATA" every
                # few seconds. 8s captures real stalls without flickering.
                if now - _last_option_ws_ts > 8.0 and state.get("option_stream_status") == "live":
                    state["option_stream_status"] = "polling"
            _recompute_stream_status()

            _rescore()

            # Refresh prev_close once after 4:00 PM ET (regular session ended)
            _maybe_refresh_prev_close()

            # Auto-roll option expiration at each trading day start
            _maybe_refresh_expiration()

            # ── L2 data health check ──
            # During market hours, warn if L2 data stops flowing.
            # Model001 needs continuous L2 updates to fill its flex_3of7 ring buffer.
            _check_l2_health()

            # ── Option-chain health check ──
            # During RTH, if the option chain is quote-dead (zombie
            # subscription after an after-hours restart), force a
            # re-subscribe. Without this, m002 hits no_option all session.
            _check_option_chain_health()

        except Exception:
            traceback.print_exc()

        time.sleep(5)  # Fallback REST refresh every 5s when WS silent


# ── Start ────────────────────────────────────────────────────
# (Alpaca WebSocket streams removed — all data now from IBKR L2 stream)


_stop_event = threading.Event()


def register_l2_callbacks() -> None:
    """(Re)register the market_stream IBKR data callbacks on the CURRENT
    L2Stream singleton.

    These callbacks live on the L2Stream *instance*, not on module
    globals. A paper<->live mode swap calls shutdown_l2_stream() (which
    nulls the singleton) then bootstrap_l2_stream() (which builds a fresh
    L2Stream with EMPTY callback lists). Without re-running this after a
    swap, the new stream's ticks go nowhere: state["tsla_mid"] and every
    UI field derived from it silently freeze on the pre-swap values.

    Called by start() at boot and by perform_mode_toggle() Phase 3.
    """
    from project003.data.l2_stream import get_l2_stream
    ibkr = get_l2_stream()

    def _ibkr_stock_cb(price, bid, ask, ts):
        """IBKR L1 quote -> feeds into market_stream state."""
        _update_price(price, bid, ask)

    def _ibkr_trade_cb(price, size, ts):
        """IBKR trade print -> volume classification (Lee-Ready)."""
        global _last_trade_direction, _total_vol_today, _buy_vol_today, _sell_vol_today, _total_vol_date
        with _lock:
            bid = state.get("tsla_bid") or price
            ask = state.get("tsla_ask") or price
        if price >= ask:
            signed = size
            _last_trade_direction = 1
        elif price <= bid:
            signed = -size
            _last_trade_direction = -1
        else:
            signed = _last_trade_direction * size
        now = time.time()
        _trade_ticks.append((now, signed))
        cutoff = now - 300
        while _trade_ticks and _trade_ticks[0][0] < cutoff:
            _trade_ticks.popleft()
        import datetime
        from zoneinfo import ZoneInfo
        today_et = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        if today_et != _total_vol_date:
            _total_vol_today = 0
            _buy_vol_today = 0
            _sell_vol_today = 0
            _total_vol_date = today_et
        _total_vol_today += size
        if signed > 0:
            _buy_vol_today += size
        else:
            _sell_vol_today += size
        _update_volume_delta()
        _fire_trade_callbacks(size, signed, now)

    def _ibkr_option_cb(osi, bid, ask, last, ts):
        """IBKR option quote -> feeds into market_stream option state.

        Slow-quoted (far OTM) strikes have bid and ask arrive in SEPARATE
        ticker events. The earlier "store only if bid>0 AND ask>0" check
        rejected the partial quote, so the option never made it into
        _option_quotes for slow-quoted strikes. Merge logic: keep the
        prior bid/ask if the new update is 0 (i.e., that side wasn't in
        this event), so a contract that has EVER seen both sides stays
        stored permanently.
        """
        global _last_option_ws_ts
        _now_ts = time.time()
        _last_option_ws_ts = _now_ts
        with _option_quotes_lock:
            prev = _option_quotes.get(osi, {"bid": 0.0, "ask": 0.0})
            merged_bid = bid if bid > 0 else prev.get("bid", 0.0)
            merged_ask = ask if ask > 0 else prev.get("ask", 0.0)
            if merged_bid > 0 and merged_ask > 0:
                # F42 fix (2026-05-14 audit): stamp each quote with `ts`
                # so downstream consumers (scorer, pricer, negotiation
                # reference) can detect a per-symbol stale quote. A
                # contract that stops quoting (slow OTM wing, gateway
                # hiccup) used to keep returning its last bid/ask
                # forever with no way to tell it was frozen.
                _option_quotes[osi] = {
                    "bid": merged_bid, "ask": merged_ask, "ts": _now_ts,
                }
                fire_downstream = True
            else:
                fire_downstream = False
        if not fire_downstream:
            return
        with _lock:
            state["option_stream_status"] = "live"
        _recompute_stream_status()
        _rescore()
        try:
            _fv_reprice_on_option_quote(osi, merged_bid, merged_ask)
        except Exception:
            pass
        _fire_option_callbacks(osi, merged_bid, merged_ask, time.time())

    ibkr.register_stock_callback(_ibkr_stock_cb)
    ibkr.register_trade_callback(_ibkr_trade_cb)
    ibkr.register_option_callback(_ibkr_option_cb)

    # ── L2 depth callback for model001 + model002 ──
    # Every book update triggers an ensemble score (v1 + mega) on the
    # current 48-feature L2 vector, which feeds the flex_3of7 ring buffer.
    def _ibkr_l2_cb(book_snapshot):
        """L2 depth update -> feed model001 + model002 engines."""
        global _l2_last_update_ts, _l2_update_count
        try:
            book = ibkr._book
            bid_levels = [(lv.price, lv.size) for lv in book.bid_depth(10)]
            ask_levels = [(lv.price, lv.size) for lv in book.ask_depth(10)]
            if not bid_levels or not ask_levels:
                return
            _l2_last_update_ts = time.time()
            _l2_update_count += 1
            book_ts = book_snapshot.get("last_update", time.time())
            _model001_engine.on_book_update(
                bid_levels, ask_levels, book_ts,
            )
            # Also feed model002's BookFeatureExtractor with the same
            # snapshot. Same L2 stream, two consumers. Fetched via the
            # scheduler singleton (not a closure var) so a mode swap that
            # rebuilds the scheduler is picked up automatically.
            try:
                from project003.models.series_00.model002.scheduler import get_scheduler as _get_m002v2
                _get_m002v2().on_book_update(bid_levels, ask_levels, book_ts)
            except Exception:
                import traceback
                traceback.print_exc()
        except Exception:
            import traceback
            traceback.print_exc()

    ibkr.register_callback(_ibkr_l2_cb)


def start():
    """Start all background threads."""
    _stop_event.clear()
    with _lock:
        state["stock_stream_status"] = "starting"
        state["option_stream_status"] = "starting"
    _recompute_stream_status()
    _refresh_buying_power(force=True)
    _refresh_account_summary(force=True)

    # ── Register Manual department callbacks ──
    def _manual_stock_cb(price, bid, ask, ts):
        _regime_engine.tick(price, bid, ask, ts)

    register_stock_callback("manual", _manual_stock_cb)

    # Manual-only deployment (2026-05-31): m001 + m002 callback wiring
    # disabled. Set MH_MODELS_ENABLED=1 to re-enable both at boot.
    # All model code remains importable so unit tests still pass.
    if os.getenv("MH_MODELS_ENABLED", "0") == "1":
        # ── Register Model001 callbacks (v2.0 L2 ensemble) ──
        try:
            _model001_engine.load_models()
        except Exception:
            print(f"[MODEL001] model load failed: {traceback.format_exc()}")

        def _m002_stock_cb(price, bid, ask, ts):
            _model001_engine.on_stock_tick(price, bid, ask, 0.0, True, ts)
            try:
                from project003.models.series_00.model001 import get_scheduler as get_m002_scheduler
                get_m002_scheduler().on_stock_tick()
            except Exception as e:
                import traceback
                traceback.print_exc()

        def _m002_trade_cb(size, signed, ts):
            _model001_engine.on_stock_tick(
                0, 0, 0, float(abs(signed)), signed > 0, ts,
            )

        def _m002_option_cb(osi, bid, ask, ts):
            try:
                from project003.models.series_00.model001 import get_scheduler as get_m002_scheduler
                get_m002_scheduler().on_option_tick(osi, bid, ask)
            except Exception:
                pass

        register_stock_callback("model001", _m002_stock_cb)
        register_trade_callback("model001", _m002_trade_cb)
        register_option_callback("model001", _m002_option_cb)

        # ── Register Model002 callbacks (XGB-driven, cascade_30_80 exit) ──
        try:
            from project003.models.series_00.model002.scheduler import get_scheduler as get_m002v2_sched
            _m002v2_sched = get_m002v2_sched()
            _m002v2_sched.start()
        except Exception:
            print(f"[MODEL002] scheduler start failed: {traceback.format_exc()}")
            _m002v2_sched = None

        def _m002v2_stock_cb(price, bid, ask, ts):
            if _m002v2_sched is None:
                return
            try:
                _m002v2_sched.on_stock_tick(price, bid, ask, ts)
            except Exception:
                import traceback
                traceback.print_exc()

        def _m002v2_option_cb(osi, bid, ask, ts):
            if _m002v2_sched is None:
                return
            try:
                _m002v2_sched.on_option_tick(osi, bid, ask)
            except Exception:
                pass

        def _m002v2_trade_cb(size, signed, ts):
            if _m002v2_sched is None:
                return
            try:
                _m002v2_sched.on_trade(size, signed, ts)
            except Exception:
                traceback.print_exc()

        register_stock_callback("model002", _m002v2_stock_cb)
        register_option_callback("model002", _m002v2_option_cb)
        register_trade_callback("model002", _m002v2_trade_cb)
    else:
        print("[MARKET_STREAM] m001/m002 callbacks DISABLED (manual-only mode)")
    # ── Register IBKR data stream callbacks ──
    # IBKR provides L1 (TSLA quotes), L2 (depth), trades, and option
    # quotes. These callbacks live on the L2Stream *instance*, so they
    # are wired through register_l2_callbacks() — which the paper<->live
    # mode-swap path (perform_mode_toggle Phase 3) also calls after
    # rebuilding the L2Stream singleton.
    register_l2_callbacks()

    from project003.data.l2_stream import get_l2_stream
    ibkr = get_l2_stream()
    # IBKR stream is started from app.py startup — don't start it again
    # here. But if it's not started yet, start it.
    if not ibkr.connected:
        ibkr.start()

    # Background worker for buying power, greeks, etc.
    threading.Thread(target=_background_worker, daemon=True).start()


def stop():
    """Best-effort stream shutdown."""
    _stop_event.set()
    try:
        from project003.data.l2_stream import get_l2_stream
        get_l2_stream().stop()
    except Exception:
        pass


def get_state() -> dict:
    with _lock:
        return dict(state)


def get_l2_health() -> dict:
    """Return L2 data health status for monitoring."""
    now_ts = time.time()
    gap = now_ts - _l2_last_update_ts if _l2_last_update_ts > 0 else -1
    return {
        "l2_updates_total": _l2_update_count,
        "l2_last_update_ago_s": round(gap, 1) if gap >= 0 else None,
        "l2_healthy": gap < 30 if gap >= 0 else False,
    }


def get_model001_engine() -> Model001AlgoEngine:
    """Access the model001 v2.0 L2 ensemble engine singleton."""
    return _model001_engine


def get_fair_value(direction: str = "long") -> Optional[dict]:
    """Get current BSM fair value for the best option. Global — any dept can call.

    Returns dict with: fair_value, delta, gamma, theta, vega, iv, edge, recommended_limit
    Or None if not yet calibrated.
    """
    with _lock:
        return state.get(f"fv_{direction}")


def get_fair_value_engine(direction: str = "long") -> FairValueEngine:
    """Direct access to the fair value engine. For advanced use."""
    return _fv_long if direction == "long" else _fv_short
