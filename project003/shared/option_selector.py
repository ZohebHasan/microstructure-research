"""Option selection for 0DTE TSLA trading.

Picks the optimal call option based on proven backtest data:
- ATM strike (nearest to current stock price)
- 0DTE first, 1DTE fallback
- Premium $1.50-$12 range (sweet spot from 189-trade analysis)
- Bid-ask spread sanity check (reject if > 20% of mid — safety net only)

TSLA 0DTE ATM spreads are typically $0.03-0.10 (1-2% of premium),
so the spread filter almost never triggers. It's a safety net for
abnormal conditions (halt recovery, flash crash, etc).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True, slots=True)
class OptionSelection:
    symbol: str           # OSI symbol e.g. "TSLA260404C00250000"
    strike: float         # strike price
    expiry: dt.date       # expiration date
    dte: int              # days to expiry (0 or 1)
    bid: float
    ask: float
    mid: float
    spread_pct: float     # bid-ask spread as % of mid
    delta: Optional[float]
    gamma: Optional[float]
    iv: Optional[float]
    contracts: int        # suggested contracts
    reason: str           # why this option was selected


# Strike grid for TSLA: $2.50 intervals
TSLA_STRIKE_STEP = 2.5


def build_option_symbol(underlying: str, expiry: dt.date, strike: float,
                        option_type: str = "C") -> str:
    """Build OSI option symbol from components."""
    exp_str = expiry.strftime("%y%m%d")
    strike_str = f"{int(strike * 1000):08d}"
    return f"{underlying.upper()}{exp_str}{option_type}{strike_str}"


def find_nearest_expiry(today: dt.date, available_expiries: list[dt.date]) -> Optional[dt.date]:
    """Find 0DTE first, then 1DTE, then nearest available."""
    if not available_expiries:
        return None
    for target_dte in range(3):  # 0, 1, 2
        target = today + dt.timedelta(days=target_dte)
        if target in available_expiries:
            return target
        # Skip weekends
        while target.weekday() >= 5:
            target += dt.timedelta(days=1)
        if target in available_expiries:
            return target
    # Fallback: nearest
    return min(available_expiries, key=lambda d: abs((d - today).days))


def select_option(
    stock_price: float,
    expiry: dt.date,
    today: dt.date,
    option_quotes: dict[str, dict],
    option_meta: dict[str, dict],
    buying_power: float = 3000.0,
    min_premium: float = 1.50,
    max_premium: float = 12.0,
    max_spread_pct: float = 20.0,
) -> Optional[OptionSelection]:
    """Select the best ATM call option for entry.

    Args:
        stock_price: current TSLA price
        expiry: target expiration date
        today: current date
        option_quotes: {osi_symbol: {"bid": float, "ask": float}} from market_stream
        option_meta: {osi_symbol: {"strike": float, "delta": float, ...}} from chain
        buying_power: available capital
        min_premium: minimum acceptable premium ($)
        max_premium: maximum acceptable premium ($)
        max_spread_pct: maximum bid-ask spread as % of mid (safety net)

    Returns:
        OptionSelection or None if no suitable option found
    """
    if stock_price <= 0 or not option_quotes:
        return None

    dte = (expiry - today).days
    exp_str = expiry.strftime("%y%m%d")

    # Build candidate strikes: ATM ± 3 steps ($7.50 range)
    base_strike = round(stock_price / TSLA_STRIKE_STEP) * TSLA_STRIKE_STEP
    candidates = []

    for offset in [0, 1, -1, 2, -2, 3, -3]:
        strike = base_strike + offset * TSLA_STRIKE_STEP
        if strike <= 0:
            continue

        symbol = f"TSLA{exp_str}C{int(strike * 1000):08d}"

        # Check if we have live quotes
        quote = option_quotes.get(symbol)
        if not quote:
            continue

        bid = float(quote.get("bid", 0))
        ask = float(quote.get("ask", 0))

        if bid <= 0 or ask <= 0 or ask <= bid:
            continue

        mid = (bid + ask) / 2.0
        spread_pct = (ask - bid) / mid * 100.0

        # Premium range filter
        if mid < min_premium or mid > max_premium:
            continue

        # Spread sanity check (safety net — rarely triggers for TSLA ATM)
        if spread_pct > max_spread_pct:
            continue

        # Get greeks if available
        meta = option_meta.get(symbol, {})
        delta = meta.get("delta")
        gamma = meta.get("gamma")
        iv = meta.get("iv")

        # Score: prefer closest to ATM, then highest delta
        moneyness_dist = abs(strike - stock_price) / stock_price
        delta_val = float(delta) if delta else 0.5
        # ATM has highest gamma → most leverage on directional move
        score = -moneyness_dist * 100 + delta_val * 0.5

        candidates.append({
            "symbol": symbol,
            "strike": strike,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "spread_pct": spread_pct,
            "delta": delta,
            "gamma": gamma,
            "iv": iv,
            "score": score,
            "moneyness_dist": moneyness_dist,
        })

    if not candidates:
        return None

    # Pick best candidate (closest to ATM)
    best = max(candidates, key=lambda c: c["score"])

    # Calculate contracts
    contracts = max(1, int(buying_power / (best["mid"] * 100)))

    return OptionSelection(
        symbol=best["symbol"],
        strike=best["strike"],
        expiry=expiry,
        dte=dte,
        bid=best["bid"],
        ask=best["ask"],
        mid=round(best["mid"], 2),
        spread_pct=round(best["spread_pct"], 1),
        delta=best["delta"],
        gamma=best["gamma"],
        iv=best["iv"],
        contracts=contracts,
        reason=f"ATM call, {best['moneyness_dist']*100:.1f}% from strike, ${best['mid']:.2f} premium",
    )
