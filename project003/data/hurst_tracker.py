"""Hurst exponent tracker — trend vs mean-reversion regime indicator.

H ≈ 0.5 → random walk
H >  0.5 → trending (persistent)
H <  0.5 → mean-reverting (anti-persistent)

Computed via rescaled-range (R/S) analysis on rolling log-return windows.

Used by m011-119 to gate which strategies activate (trending vs reverting
regime).
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class HurstTracker:
    def __init__(self, window_minutes: int = 60, sample_seconds: int = 30):
        self.window_minutes = window_minutes
        self.sample_seconds = sample_seconds
        self._returns: deque[tuple[float, float]] = deque()  # (ts, log_ret)
        self._last_sample_ts: Optional[float] = None
        self._last_sample_mid: Optional[float] = None

    def reset_session(self) -> None:
        self._returns.clear()
        self._last_sample_ts = None
        self._last_sample_mid = None

    def on_quote(self, ts: float, mid: float) -> None:
        if mid <= 0 or ts <= 0:
            return
        if self._last_sample_ts is None:
            self._last_sample_ts = ts
            self._last_sample_mid = mid
            return
        if ts - self._last_sample_ts >= self.sample_seconds:
            if self._last_sample_mid > 0:
                r = math.log(mid / self._last_sample_mid)
                self._returns.append((ts, r))
                self._last_sample_ts = ts
                self._last_sample_mid = mid
                cutoff = ts - self.window_minutes * 60
                while self._returns and self._returns[0][0] < cutoff:
                    self._returns.popleft()

    def _rs_analysis(self, series: list[float]) -> float:
        """Compute R/S statistic on a single series. Returns log(R/S) for
        feeding into the Hurst regression."""
        n = len(series)
        if n < 4:
            return 0.0
        mean = sum(series) / n
        demeaned = [r - mean for r in series]
        cum = []
        s = 0.0
        for d in demeaned:
            s += d
            cum.append(s)
        r = max(cum) - min(cum)
        var = sum(d * d for d in demeaned) / n
        sd = math.sqrt(var) if var > 0 else 0.0
        if sd <= 0 or r <= 0:
            return 0.0
        return math.log(r / sd)

    def features(self) -> dict:
        n_total = len(self._returns)
        if n_total < 30:
            return {"hurst": 0.5, "hurst_n_samples": n_total,
                    "hurst_regime": "unknown"}

        series = [r for _, r in self._returns]
        # Compute R/S at multiple chunk sizes
        chunk_sizes = [s for s in [10, 20, 40] if s * 2 <= n_total]
        if len(chunk_sizes) < 2:
            return {"hurst": 0.5, "hurst_n_samples": n_total,
                    "hurst_regime": "unknown"}

        log_n = []
        log_rs = []
        for size in chunk_sizes:
            chunks = [series[i:i + size] for i in range(0, n_total - size + 1, size)]
            rs_values = [self._rs_analysis(c) for c in chunks if len(c) >= 4]
            if not rs_values:
                continue
            mean_rs = sum(rs_values) / len(rs_values)
            log_n.append(math.log(size))
            log_rs.append(mean_rs)

        if len(log_n) < 2:
            return {"hurst": 0.5, "hurst_n_samples": n_total, "hurst_regime": "unknown"}

        # linear regression slope = Hurst exponent
        mean_x = sum(log_n) / len(log_n)
        mean_y = sum(log_rs) / len(log_rs)
        num = sum((log_n[i] - mean_x) * (log_rs[i] - mean_y) for i in range(len(log_n)))
        den = sum((log_n[i] - mean_x) ** 2 for i in range(len(log_n)))
        hurst = num / den if den > 0 else 0.5

        if hurst > 0.55:
            regime = "trending"
        elif hurst < 0.45:
            regime = "mean_reverting"
        else:
            regime = "random_walk"

        return {"hurst": hurst, "hurst_n_samples": n_total, "hurst_regime": regime}
