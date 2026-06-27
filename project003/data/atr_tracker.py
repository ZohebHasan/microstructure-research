"""ATR (Average True Range) — Wilder 1978 volatility indicator.

True range:
    TR_t = max(high_t - low_t,
               |high_t - close_{t-1}|,
               |low_t - close_{t-1}|)

ATR_t = Wilder smoothed: ATR_t = ((n-1)*ATR_{t-1} + TR_t) / n

Used by m011-32 (range expansion) and as a sizing input.
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class ATRTracker:
    def __init__(self, period: int = 14):
        self.period = period
        self._atr: Optional[float] = None
        self._prev_close: Optional[float] = None
        self._tr_history: deque[float] = deque(maxlen=period * 4)

    def reset_session(self) -> None:
        self._atr = None
        self._prev_close = None
        self._tr_history.clear()

    def on_bar(self, high: float, low: float, close: float) -> None:
        if high <= 0 or low <= 0 or close <= 0 or high < low:
            return
        if self._prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self._prev_close),
                     abs(low - self._prev_close))
        self._tr_history.append(tr)
        # Wilder smoothing
        if self._atr is None:
            if len(self._tr_history) >= self.period:
                self._atr = sum(self._tr_history) / self.period
        else:
            self._atr = ((self.period - 1) * self._atr + tr) / self.period
        self._prev_close = close

    def features(self) -> dict:
        return {
            "atr": self._atr if self._atr is not None else 0.0,
            "atr_period": self.period,
            "tr_samples": len(self._tr_history),
            "last_tr": self._tr_history[-1] if self._tr_history else 0.0,
        }
