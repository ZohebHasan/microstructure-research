"""Donchian channel tracker.

Donchian (1960s) / Turtle Traders: an N-bar Donchian channel is simply
(highest high, lowest low) over the last N bars. Breakouts of the upper
band trigger long entries; lower band, short entries.

Used by m011-31.
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class DonchianTracker:
    def __init__(self, period: int = 20):
        self.period = period
        self._highs: deque[float] = deque(maxlen=period * 4)
        self._lows: deque[float] = deque(maxlen=period * 4)

    def reset_session(self) -> None:
        self._highs.clear()
        self._lows.clear()

    def on_bar(self, high: float, low: float) -> None:
        if high > 0 and low > 0:
            self._highs.append(high)
            self._lows.append(low)

    def features(self) -> dict:
        if len(self._highs) < self.period:
            return {"donch_upper": 0.0, "donch_lower": 0.0,
                    "donch_mid": 0.0, "n_bars": len(self._highs)}
        window_h = list(self._highs)[-self.period:]
        window_l = list(self._lows)[-self.period:]
        upper = max(window_h)
        lower = min(window_l)
        return {"donch_upper": upper, "donch_lower": lower,
                "donch_mid": (upper + lower) / 2.0,
                "donch_width": upper - lower,
                "n_bars": len(self._highs)}
