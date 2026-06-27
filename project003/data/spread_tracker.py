"""Spread dynamics tracker — m011-38.

The bid-ask spread is the cleanest real-time signal of market-maker
uncertainty. Widening spread predicts vol expansion; tightening spread
follows news absorption. Glosten/Milgrom (1985).

Tracks:
  - current_spread_bps
  - rolling z-score of spread vs trailing window
  - rate-of-change (spread velocity)
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class SpreadTracker:
    def __init__(self, window_seconds: int = 300, sample_seconds: int = 5):
        self.window_seconds = window_seconds
        self.sample_seconds = sample_seconds
        self._samples: deque[tuple[float, float]] = deque()  # (ts, spread_bps)
        self._last_sample_ts: Optional[float] = None

    def reset_session(self) -> None:
        self._samples.clear()
        self._last_sample_ts = None

    def on_quote(self, ts: float, bid: float, ask: float) -> None:
        if bid <= 0 or ask <= 0 or ask < bid:
            return
        if self._last_sample_ts is not None and (ts - self._last_sample_ts) < self.sample_seconds:
            return
        mid = (bid + ask) / 2.0
        spread_bps = (ask - bid) / mid * 10_000.0
        self._samples.append((ts, spread_bps))
        self._last_sample_ts = ts
        cutoff = ts - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def features(self) -> dict:
        if not self._samples:
            return {"spread_bps": 0.0, "spread_zscore": 0.0,
                    "spread_velocity": 0.0, "n_samples": 0}

        current = self._samples[-1][1]
        n = len(self._samples)

        if n < 5:
            return {"spread_bps": current, "spread_zscore": 0.0,
                    "spread_velocity": 0.0, "n_samples": n}

        values = [v for _, v in self._samples]
        mean = sum(values) / n
        var = sum((v - mean) ** 2 for v in values) / n
        sd = math.sqrt(var) if var > 0 else 0.0
        z = (current - mean) / sd if sd > 0 else 0.0

        # velocity: change over last ~10 samples
        recent_samples = list(self._samples)[-10:]
        if len(recent_samples) >= 2:
            dt = recent_samples[-1][0] - recent_samples[0][0]
            ds = recent_samples[-1][1] - recent_samples[0][1]
            velocity = ds / dt if dt > 0 else 0.0
        else:
            velocity = 0.0

        return {"spread_bps": current, "spread_zscore": z,
                "spread_velocity": velocity, "n_samples": n,
                "spread_mean": mean}
