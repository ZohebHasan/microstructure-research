"""Pricing math for the negotiation ladder.

Pure-ish helpers: tick rounding, mid/aggressive resolution from the
live L1 quote, step interpolation, fair-value queries from
`data.market_stream`. The negotiation engine glues these together.

`_is_adverse_momentum` + `_exit_urgency` decide whether an exit should
collapse to a single "critical" step instead of walking the normal
ladder — used when TSLA is moving against us during a stop-out.
"""
from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

_PHASE1_POLL_MS = 40
_MOMENTUM_TRIP_THRESHOLD = 0.03

# Per-symbol cache of the last L1 bid/ask we saw. Used as a fallback
# when `_get_live_quote` returns None mid-step (rare microsecond gaps).
_last_good_quote: dict[str, tuple[float, float]] = {}


def _is_open_burst() -> bool:
    """First 2 minutes after RTH open. Used to tighten ladder timings —
    quotes are noisy and we want to fill fast."""
    now = datetime.datetime.now(ET)
    open_dt = now.replace(hour=9, minute=30, second=0, microsecond=0)
    delta = (now - open_dt).total_seconds()
    return 0 <= delta < 120


def _build_negotiation_plan(is_exit: bool = False,
                            urgency: str = "normal"
                            ) -> list[tuple[float, int, str]]:
    """Two-step execution: fair value → aggressive. Total ~30-50ms.

    IBKR round-trip is ~5ms. Fill confirmation arrives in ~10ms.
    No reason to wait 100s of ms between steps.
    """
    if urgency == "critical":
        return [(1.0, 15, "critical_exit")]
    if is_exit:
        return [
            (0.0, 15, "fair_value"),
            (1.0, 30, "aggressive"),
        ]
    return [
        (0.0, 15, "fair_value"),
        (1.0, 30, "aggressive"),
    ]


def _get_live_quote(osi_symbol: str) -> Optional[tuple[float, float]]:
    """Read the most recent L1 bid/ask from `data.market_stream`'s
    per-symbol quote cache. Returns None when the symbol isn't being
    streamed or the quote is degenerate."""
    try:
        from project003.data import market_stream
        with market_stream._option_quotes_lock:
            quote = market_stream._option_quotes.get(osi_symbol)
        if not quote:
            return None
        bid = round(float(quote["bid"]), 2)
        ask = round(float(quote["ask"]), 2)
        if bid <= 0 or ask <= 0:
            return None
        return bid, ask
    except Exception:
        return None


def _round_to_increment(price: float, increment: float) -> float:
    if increment <= 0:
        return round(price, 2)
    stepped = (
        (Decimal(str(price)) / Decimal(str(increment)))
        .quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        * Decimal(str(increment))
    )
    return round(float(stepped), 2)


def _snap_nickel(price: float) -> float:
    return _round_to_increment(price, 0.05)


def _fallback_option_increment(price: float) -> float:
    return 0.05


def _refresh_reference_prices(
    osi_symbol: str,
    is_buy: bool,
    fallback_try: float,
    fallback_aggressive: float,
    snapper: Optional[Callable[[float], float]] = None,
) -> tuple[float, float]:
    live_quote = _get_live_quote(osi_symbol)
    if live_quote:
        _last_good_quote[osi_symbol] = live_quote
    else:
        live_quote = _last_good_quote.get(osi_symbol)
    if not live_quote:
        if snapper:
            return snapper(fallback_try), snapper(fallback_aggressive)
        return round(fallback_try, 2), round(fallback_aggressive, 2)

    bid, ask = live_quote
    if snapper:
        live_mid = snapper((bid + ask) / 2)
        aggressive = snapper(ask if is_buy else bid)
    else:
        live_mid = round((bid + ask) / 2, 2)
        aggressive = round(ask if is_buy else bid, 2)
    return live_mid, aggressive


def _resolve_step_price(
    try_price: float,
    aggressive_price: float,
    fraction: float,
    snapper: Optional[Callable[[float], float]] = None,
) -> float:
    try_price = round(try_price, 2)
    aggressive_price = round(aggressive_price, 2)
    distance = abs(aggressive_price - try_price)
    if distance <= 0:
        return snapper(aggressive_price) if snapper else aggressive_price
    sign = 1 if aggressive_price >= try_price else -1
    raw = try_price + (sign * distance * fraction)
    return snapper(raw) if snapper else round(raw, 2)


def _compute_entry_try_price(bid: float, ask: float) -> float:
    """Initial limit for entry: pull toward fair value if it disagrees
    with mid, otherwise just use mid."""
    mid = round((bid + ask) / 2, 2)
    fv_data = _get_precomputed_fv("long")
    if fv_data:
        fv = fv_data["fair_value"]
        if fv > ask:
            return round(ask, 2)
        elif fv < mid and abs(fv - mid) >= 0.02 * mid:
            return round(max(fv, bid + 0.05), 2)
    return mid


def _is_adverse_momentum() -> bool:
    """True when TSLA is moving against a long position fast enough that
    we should compress the exit ladder to a single critical step."""
    try:
        from project003.data import market_stream
        fv_engine = market_stream.get_fair_value_engine("long")
        if fv_engine._speed_ema > 0.10:
            with market_stream._lock:
                tsla_mid = market_stream.state.get("tsla_mid", 0)
            if fv_engine._last_price > 0 and tsla_mid > 0:
                if tsla_mid < fv_engine._last_price:
                    return True
        regime_state = market_stream._regime_engine.state
        if hasattr(regime_state, 'regime'):
            from project003.shared.types import Regime
            if regime_state.regime == Regime.ADVERSE:
                return True
    except Exception:
        pass
    return False


def _exit_urgency(exit_reason: str) -> str:
    if exit_reason == "hard_close":
        return "critical"
    if exit_reason in ("stop_loss", "breakeven_stop"):
        if _is_adverse_momentum():
            return "critical"
    return "normal"


def _get_fair_value_limit(osi_symbol: str,
                          direction: str = "long") -> Optional[float]:
    try:
        from project003.data import market_stream
        fv_data = market_stream.state.get(f"fv_{direction}")
        if fv_data and fv_data.get("fair_value", 0) > 0:
            return fv_data["fair_value"]
    except Exception:
        pass
    return None


def _get_precomputed_fv(direction: str = "long") -> Optional[dict]:
    try:
        from project003.data import market_stream
        return market_stream.state.get(f"fv_{direction}")
    except Exception:
        return None
