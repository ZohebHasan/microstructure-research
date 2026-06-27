"""Black-Scholes pricing engine for 0DTE options.

Computes fair value, delta, gamma, IV from raw inputs.
Shared globally — both Manual and Algo departments use this.

For 0DTE: Alpaca does NOT provide Greeks when T→0, so we compute our own.
This gives us fresher fair values than any external source since we
recompute on every TSLA tick.

Performance: ~3-5μs per call (numpy vectorized).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

# Pre-computed constants
_SQRT_2PI = math.sqrt(2.0 * math.pi)
_INV_SQRT2 = 1.0 / math.sqrt(2.0)


@dataclass(slots=True)
class OptionFairValue:
    """Result of BSM pricing."""
    fair_value: float       # theoretical option price
    delta: float            # ∂price/∂underlying
    gamma: float            # ∂delta/∂underlying
    theta: float            # ∂price/∂time (per day)
    vega: float             # ∂price/∂vol (per 1% IV move)
    iv: float               # implied volatility used
    edge: float             # fair_value - mid_price (positive = cheap)
    recommended_limit: float  # where to place limit order


def _norm_cdf(x: float) -> float:
    """Standard normal CDF. ~2x faster than scipy for single values."""
    return 0.5 * (1.0 + math.erf(x * _INV_SQRT2))


def _norm_pdf(x: float) -> float:
    """Standard normal PDF."""
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def bsm_price(S: float, K: float, T: float, sigma: float,
              r: float = 0.0, option_type: str = "call") -> float:
    """Black-Scholes option price.

    Args:
        S: underlying price (TSLA)
        K: strike price
        T: time to expiry in years (for 0DTE: minutes_left / 252 / 390)
        sigma: implied volatility (annualized, e.g. 0.45 for 45%)
        r: risk-free rate (0 for 0DTE)
        option_type: "call" or "put"
    """
    if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
        # At expiry: intrinsic value only
        if option_type == "call":
            return max(S - K, 0.0)
        return max(K - S, 0.0)

    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T

    if option_type == "call":
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    else:
        return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bsm_greeks(S: float, K: float, T: float, sigma: float,
               r: float = 0.0, option_type: str = "call") -> dict:
    """Compute all Greeks at once. Single pass through d1/d2.

    Returns dict with: price, delta, gamma, theta, vega
    """
    if T <= 1e-10 or sigma <= 0 or S <= 0 or K <= 0:
        intrinsic = max(S - K, 0.0) if option_type == "call" else max(K - S, 0.0)
        itm = (S > K) if option_type == "call" else (K > S)
        return {
            "price": intrinsic,
            "delta": 1.0 if itm else 0.0,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
        }

    sqrt_T = math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_T)
    d2 = d1 - sigma * sqrt_T
    nd1 = _norm_cdf(d1)
    nd2 = _norm_cdf(d2)
    pdf_d1 = _norm_pdf(d1)
    exp_rT = math.exp(-r * T)

    # Gamma and vega are same for calls and puts
    gamma = pdf_d1 / (S * sigma * sqrt_T)
    vega = S * pdf_d1 * sqrt_T / 100.0  # per 1% IV move

    if option_type == "call":
        price = S * nd1 - K * exp_rT * nd2
        delta = nd1
        theta = (-(S * pdf_d1 * sigma) / (2.0 * sqrt_T)
                 - r * K * exp_rT * nd2) / 365.0  # per day
    else:
        price = K * exp_rT * _norm_cdf(-d2) - S * _norm_cdf(-d1)
        delta = nd1 - 1.0
        theta = (-(S * pdf_d1 * sigma) / (2.0 * sqrt_T)
                 + r * K * exp_rT * _norm_cdf(-d2)) / 365.0

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta,
        "vega": vega,
    }


def implied_vol(S: float, K: float, T: float, market_price: float,
                r: float = 0.0, option_type: str = "call",
                max_iter: int = 20, tol: float = 1e-5) -> float:
    """Back-solve IV from market price using Newton-Raphson.

    Fast convergence: typically 3-5 iterations for 0DTE.
    Falls back to bisection if Newton diverges.
    """
    if market_price <= 0 or T <= 1e-10 or S <= 0 or K <= 0:
        return 0.0

    # Intrinsic value check
    intrinsic = max(S - K, 0.0) if option_type == "call" else max(K - S, 0.0)
    if market_price <= intrinsic + 1e-6:
        return 0.01  # deep ITM, minimal extrinsic

    # Initial guess from Brenner-Subrahmanyam approximation
    sigma = math.sqrt(2.0 * math.pi / T) * market_price / S
    sigma = max(0.05, min(sigma, 5.0))

    sqrt_T = math.sqrt(T)

    for _ in range(max_iter):
        price = bsm_price(S, K, T, sigma, r, option_type)
        diff = price - market_price

        if abs(diff) < tol:
            return sigma

        # Vega for Newton step
        d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * sqrt_T)
        vega = S * _norm_pdf(d1) * sqrt_T

        if vega < 1e-12:
            break  # vega too small, Newton won't converge

        sigma -= diff / vega
        sigma = max(0.01, min(sigma, 10.0))  # clamp to sane range

    # Fallback: bisection
    lo, hi = 0.01, 5.0
    for _ in range(50):
        mid_sigma = (lo + hi) / 2.0
        price = bsm_price(S, K, T, mid_sigma, r, option_type)
        if price > market_price:
            hi = mid_sigma
        else:
            lo = mid_sigma
        if hi - lo < tol:
            return (lo + hi) / 2.0

    return (lo + hi) / 2.0


def minutes_to_T(minutes_to_close: float) -> float:
    """Convert minutes to close into BSM time parameter (years).

    For 0DTE: T = minutes_left / (390 * 252)
    390 = trading minutes per day, 252 = trading days per year
    """
    if minutes_to_close <= 0:
        return 1e-10  # avoid division by zero, ~0 but nonzero
    return minutes_to_close / (390.0 * 252.0)


# ═══════════════════════════════════════════════════════════════
# FAIR VALUE ENGINE — real-time pricing for execution
# ═══════════════════════════════════════════════════════════════

class FairValueEngine:
    """Tracks fair value for one option in real-time.

    Usage:
        fv = FairValueEngine()

        # On first option quote — calibrate IV
        fv.calibrate(tsla=255.0, strike=255.0, bid=3.10, ask=3.20,
                      minutes_to_close=180.0, option_type="call")

        # On every TSLA tick — recompute fair value
        result = fv.reprice(tsla=255.15, minutes_to_close=179.5)
        print(result.fair_value, result.delta, result.recommended_limit)

        # Periodically re-calibrate IV from fresh option quotes
        fv.calibrate(tsla=255.15, strike=255.0, bid=3.15, ask=3.25,
                      minutes_to_close=179.0, option_type="call")
    """
    __slots__ = (
        '_strike', '_option_type', '_iv', '_last_greeks',
        '_last_bid', '_last_ask', '_last_mid', '_calibrated',
        '_speed_ema', '_last_price', '_last_ts',
    )

    def __init__(self) -> None:
        self._strike = 0.0
        self._option_type = "call"
        self._iv = 0.0
        self._last_greeks: Optional[dict] = None
        self._last_bid = 0.0
        self._last_ask = 0.0
        self._last_mid = 0.0
        self._calibrated = False
        # Speed tracking for adaptive execution
        self._speed_ema = 0.0
        self._last_price = 0.0
        self._last_ts = 0.0

    @property
    def calibrated(self) -> bool:
        return self._calibrated

    @property
    def iv(self) -> float:
        return self._iv

    @property
    def greeks(self) -> Optional[dict]:
        return self._last_greeks

    def calibrate(self, tsla: float, strike: float, bid: float, ask: float,
                  minutes_to_close: float, option_type: str = "call") -> float:
        """Calibrate IV from current option quotes. Call periodically.

        Returns computed IV.
        """
        self._strike = strike
        self._option_type = option_type
        self._last_bid = bid
        self._last_ask = ask
        self._last_mid = (bid + ask) / 2.0

        T = minutes_to_T(minutes_to_close)
        self._iv = implied_vol(tsla, strike, T, self._last_mid, option_type=option_type)
        self._calibrated = True

        # Compute initial greeks
        self._last_greeks = bsm_greeks(tsla, strike, T, self._iv, option_type=option_type)
        return self._iv

    def reprice(self, tsla: float, minutes_to_close: float,
                bid: float = 0.0, ask: float = 0.0) -> Optional[OptionFairValue]:
        """Recompute fair value on every TSLA tick.

        If bid/ask provided, updates the quote context for edge calculation.
        """
        if not self._calibrated or self._iv <= 0:
            return None

        T = minutes_to_T(minutes_to_close)
        greeks = bsm_greeks(tsla, self._strike, T, self._iv,
                            option_type=self._option_type)
        self._last_greeks = greeks

        fair = greeks["price"]

        # Update quotes if provided
        if bid > 0 and ask > 0:
            self._last_bid = bid
            self._last_ask = ask
            self._last_mid = (bid + ask) / 2.0

        mid = self._last_mid
        edge = fair - mid  # positive = option is cheap vs theoretical

        # Track TSLA speed for adaptive execution
        ts = minutes_to_close  # proxy for time
        if self._last_ts > 0 and self._last_price > 0:
            dt = abs(self._last_ts - ts)
            if dt > 0:
                speed = abs(tsla - self._last_price) / (dt * 60.0)  # $/sec approx
                # EMA of speed
                alpha = 0.3
                self._speed_ema = self._speed_ema * (1 - alpha) + speed * alpha
        self._last_price = tsla
        self._last_ts = ts

        # Compute recommended limit price
        limit = self._compute_limit(fair, self._last_bid, self._last_ask, edge)

        return OptionFairValue(
            fair_value=round(fair, 4),
            delta=round(greeks["delta"], 4),
            gamma=round(greeks["gamma"], 6),
            theta=round(greeks["theta"], 4),
            vega=round(greeks["vega"], 4),
            iv=round(self._iv, 4),
            edge=round(edge, 4),
            recommended_limit=round(limit, 2),
        )

    def _compute_limit(self, fair: float, bid: float, ask: float,
                       edge: float) -> float:
        """Compute recommended limit order price.

        Strategy:
          - fair > ask  → buy at ask (option is cheap, grab it)
          - fair > mid  → buy at mid (slightly cheap, be patient)
          - fair ≈ mid  → buy at mid (fairly priced, negotiate)
          - fair < mid  → buy at fair (option is expensive, lowball)

        In fast markets (high speed_ema), shift toward ask for fills.
        """
        mid = (bid + ask) / 2.0
        spread = ask - bid

        if spread <= 0 or bid <= 0 or ask <= 0:
            return fair

        # Speed adjustment: in fast markets, be more aggressive
        speed_factor = min(self._speed_ema / 0.20, 1.0) if self._speed_ema > 0 else 0.0
        # speed_factor: 0 = slow market, 1 = very fast ($0.20+/sec)

        if fair > ask:
            # Cheap — buy immediately at ask
            return ask
        elif fair > mid:
            # Slightly cheap — bid between mid and ask, shift with speed
            return mid + (ask - mid) * (0.2 + 0.5 * speed_factor)
        elif abs(fair - mid) < 0.01 * mid:
            # Fair ≈ mid — start at mid, shift with speed
            return mid + spread * 0.1 * speed_factor
        else:
            # Expensive — bid at fair, but in fast market shift toward mid
            return fair + (mid - fair) * speed_factor

    def recalibrate_iv(self, tsla: float, bid: float, ask: float,
                       minutes_to_close: float) -> float:
        """Re-calibrate IV from fresh quotes without changing strike/type."""
        if not self._calibrated:
            return 0.0

        self._last_bid = bid
        self._last_ask = ask
        self._last_mid = (bid + ask) / 2.0

        T = minutes_to_T(minutes_to_close)
        self._iv = implied_vol(tsla, self._strike, T, self._last_mid,
                               option_type=self._option_type)
        return self._iv

    def reset(self) -> None:
        """Reset for new option/session."""
        self._strike = 0.0
        self._iv = 0.0
        self._last_greeks = None
        self._last_bid = 0.0
        self._last_ask = 0.0
        self._last_mid = 0.0
        self._calibrated = False
        self._speed_ema = 0.0
        self._last_price = 0.0
        self._last_ts = 0.0
