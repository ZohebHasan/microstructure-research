"""Microprice (Stoikov 2018) — refined fair value beyond mid.

The midpoint is the naive estimate of fair value. Microprice corrects
for queue imbalance:

    microprice = (ask_size * bid + bid_size * ask) / (bid_size + ask_size)

When bid_size > ask_size (more demand), microprice > mid, suggesting
imminent uptick. Reverse for ask-heavy books.

The signal m011-56 uses is:
    microprice_signal = (microprice - mid) / spread

In [-0.5, 0.5]; sign indicates next-tick direction with empirical hit
rate ~55–60% at sub-second horizons.
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class MicropriceTracker:
    def __init__(self, history_seconds: int = 60):
        self.history_seconds = history_seconds
        # (ts, microprice, mid)
        self._history: deque[tuple[float, float, float]] = deque()

    def reset_session(self) -> None:
        self._history.clear()

    def on_book(self, ts: float, bid: float, bid_size: int,
                ask: float, ask_size: int) -> None:
        if bid <= 0 or ask <= 0 or bid_size <= 0 or ask_size <= 0:
            return
        total_sz = bid_size + ask_size
        mid = (bid + ask) / 2.0
        microprice = (ask_size * bid + bid_size * ask) / total_sz
        self._history.append((ts, microprice, mid))
        cutoff = ts - self.history_seconds
        while self._history and self._history[0][0] < cutoff:
            self._history.popleft()

    def features(self) -> dict:
        if not self._history:
            return {"microprice": 0.0, "microprice_signal": 0.0, "n_samples": 0}
        ts, mp, mid = self._history[-1]
        # signal: normalised by spread proxy
        spread = max(mid * 0.0001, 0.01)  # at least 1 cent
        signal = (mp - mid) / spread
        # clip
        signal = max(-1.0, min(1.0, signal))
        return {
            "microprice": mp,
            "microprice_signal": signal,
            "n_samples": len(self._history),
        }
