"""Trade sign autocorrelation tracker — m011-39.

Lillo & Farmer (2004) showed that the sign of incoming trades is *strongly*
positively autocorrelated on essentially every liquid equity — order flow
arrives in clustered bursts, not as a random sequence. The lag-1
autocorrelation of trade signs is typically 0.4–0.7 for liquid US names.

When autocorrelation is high AND recent net sign is non-zero, expect
*continuation* of that sign — i.e., one more push in the same direction.
When autocorrelation falls or flips negative, the burst is exhausting.

Features:
    - trade_sign_autocorr_lag1   — lag-1 Pearson autocorr of signed trades
    - trade_sign_net             — sum of signs in current window
    - trade_sign_count           — number of classified trades in window
    - trade_sign_mean            — mean sign (fraction net-buy)

Citation: Lillo, F., & Farmer, J. D. (2004) "The Long Memory of the
Efficient Market", Studies in Nonlinear Dynamics & Econometrics 8(3).
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class TradeSignAutocorrTracker:
    def __init__(self, window_seconds: int = 300, min_samples: int = 20):
        self.window_seconds = window_seconds
        self.min_samples = min_samples
        # (ts, sign) where sign ∈ {-1, 0, +1}
        self._signs: deque[tuple[float, int]] = deque()
        # cached top-of-book for Lee-Ready
        self._last_mid: Optional[float] = None
        self._last_trade_price: Optional[float] = None
        self._last_sign: int = 0

    def reset_session(self) -> None:
        self._signs.clear()
        self._last_mid = None
        self._last_trade_price = None
        self._last_sign = 0

    def on_quote(self, ts: float, bid: float, ask: float) -> None:
        if bid > 0 and ask > 0 and ask >= bid:
            self._last_mid = (bid + ask) / 2.0

    def on_trade(self, ts: float, price: float, size: int) -> None:
        if price <= 0 or size <= 0 or self._last_mid is None:
            return
        if price > self._last_mid:
            sign = +1
        elif price < self._last_mid:
            sign = -1
        else:
            if self._last_trade_price is not None:
                if price > self._last_trade_price:
                    sign = +1
                elif price < self._last_trade_price:
                    sign = -1
                else:
                    sign = self._last_sign
            else:
                sign = 0
        self._signs.append((ts, sign))
        cutoff = ts - self.window_seconds
        while self._signs and self._signs[0][0] < cutoff:
            self._signs.popleft()
        self._last_trade_price = price
        if sign != 0:
            self._last_sign = sign

    def on_signed_trade(self, ts: float, sign: int) -> None:
        """Direct ingestion if upstream already classified the trade."""
        if sign not in (-1, 0, +1):
            return
        self._signs.append((ts, sign))
        cutoff = ts - self.window_seconds
        while self._signs and self._signs[0][0] < cutoff:
            self._signs.popleft()

    def features(self) -> dict:
        n = len(self._signs)
        if n < self.min_samples:
            return {
                "trade_sign_autocorr_lag1": 0.0,
                "trade_sign_net": 0,
                "trade_sign_count": n,
                "trade_sign_mean": 0.0,
            }
        signs = [s for _, s in self._signs]
        net = sum(signs)
        mean = net / n
        # Pearson lag-1 autocorrelation
        num = 0.0
        for i in range(1, n):
            num += (signs[i] - mean) * (signs[i - 1] - mean)
        den = sum((s - mean) ** 2 for s in signs)
        ac1 = (num / den) if den > 0 else 0.0
        return {
            "trade_sign_autocorr_lag1": ac1,
            "trade_sign_net": net,
            "trade_sign_count": n,
            "trade_sign_mean": mean,
        }
