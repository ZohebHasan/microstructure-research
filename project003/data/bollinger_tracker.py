"""Bollinger Bands tracker.

BB = SMA(n) ± k × σ(n) of close prices.
Default: n=20 bars, k=2 (the canonical Bollinger 1980s formulation).

Outputs:
    bb_upper, bb_lower, bb_middle
    bb_position — where current price sits in [0, 1] inside the band
                  (0.5 = at middle, 0 = at lower, 1 = at upper, >1/below 0 = outside)
    bb_width    — band width as fraction of middle
                  (volatility expansion/compression indicator)

Used by m011-20.
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class BollingerTracker:
    def __init__(self, period: int = 20, k_sigma: float = 2.0):
        self.period = period
        self.k_sigma = k_sigma
        self._closes: deque[float] = deque(maxlen=period * 4)

    def reset_session(self) -> None:
        self._closes.clear()

    def on_bar(self, close: float) -> None:
        if close > 0:
            self._closes.append(close)

    def features(self) -> dict:
        if len(self._closes) < self.period:
            return {"bb_upper": 0.0, "bb_middle": 0.0, "bb_lower": 0.0,
                    "bb_position": 0.5, "bb_width": 0.0, "n_bars": len(self._closes)}
        window = list(self._closes)[-self.period:]
        mean = sum(window) / self.period
        var = sum((c - mean) ** 2 for c in window) / self.period
        sigma = math.sqrt(var) if var > 0 else 0.0
        upper = mean + self.k_sigma * sigma
        lower = mean - self.k_sigma * sigma
        current = self._closes[-1]
        # position: 0 = at lower, 1 = at upper
        position = ((current - lower) / (upper - lower)) if (upper - lower) > 0 else 0.5
        width = (upper - lower) / mean if mean > 0 else 0.0
        return {"bb_upper": upper, "bb_middle": mean, "bb_lower": lower,
                "bb_position": position, "bb_width": width, "n_bars": len(self._closes)}
