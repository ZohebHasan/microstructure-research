"""Kyle's lambda tracker — m011-36.

Kyle (1985) modelled the marginal price impact per unit of signed
order flow as a linear coefficient λ:

    dP_t = λ * signed_volume_t + noise

High λ means informed traders are pushing the market hard — a small
amount of signed volume is moving price a lot. λ spikes precede
directional bursts; it's a canonical measure of market impact and is
used throughout the HFT literature.

This tracker maintains a rolling window of (timestamp, dP, signed_volume)
tuples and computes λ via simple OLS regression of |dP| on |signed_volume|.

Reports:
    - kyle_lambda          — current rolling lambda (raw price units per share)
    - kyle_lambda_zscore   — z-score of current lambda vs trailing baseline
    - kyle_signed_flow     — recent net signed volume (sign of next move)
    - n_samples            — count in window

Citation: Kyle, A. S. (1985) "Continuous Auctions and Insider Trading",
Econometrica 53(6).
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class KyleLambdaTracker:
    def __init__(
        self,
        window_seconds: int = 300,          # 5-min rolling regression window
        zscore_history_seconds: int = 1800, # 30-min baseline for z-score
        min_samples: int = 20,              # need at least this many points
    ):
        self.window_seconds = window_seconds
        self.zscore_history_seconds = zscore_history_seconds
        self.min_samples = min_samples
        # rolling samples — (ts, abs_dP, abs_signed_vol, signed_vol)
        self._samples: deque[tuple[float, float, float, float]] = deque()
        # history of computed lambdas for z-score
        self._lambda_history: deque[tuple[float, float]] = deque()
        self._last_mid: Optional[float] = None
        self._last_ts: Optional[float] = None

    def reset_session(self) -> None:
        self._samples.clear()
        self._lambda_history.clear()
        self._last_mid = None
        self._last_ts = None

    def on_quote(self, ts: float, mid: float) -> None:
        if mid > 0:
            self._last_mid = mid
            self._last_ts = ts

    def on_trade(self, ts: float, price: float, signed_size: float, mid_after: Optional[float] = None) -> None:
        """Record a trade and its price impact.

        signed_size is positive for buys, negative for sells (Lee-Ready
        classification done upstream). mid_after is optional; if None we
        use the next quote mid via on_quote.
        """
        if price <= 0 or signed_size == 0:
            return
        if self._last_mid is None:
            return
        # price change since last known mid
        new_mid = mid_after if mid_after is not None else price
        dP = new_mid - self._last_mid
        self._samples.append((ts, abs(dP), abs(signed_size), float(signed_size)))
        self._last_mid = new_mid

        cutoff = ts - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def features(self, now_epoch: Optional[float] = None) -> dict:
        if len(self._samples) < self.min_samples:
            return {
                "kyle_lambda": 0.0,
                "kyle_lambda_zscore": 0.0,
                "kyle_signed_flow": 0.0,
                "n_samples": len(self._samples),
            }

        # OLS: |dP| = lambda * |signed_volume|  (no intercept; pure impact)
        sum_xy = 0.0
        sum_xx = 0.0
        net_signed = 0.0
        for ts, abs_dp, abs_sv, signed in self._samples:
            sum_xy += abs_dp * abs_sv
            sum_xx += abs_sv * abs_sv
            net_signed += signed
        lam = (sum_xy / sum_xx) if sum_xx > 0 else 0.0

        # record + z-score
        now = now_epoch if now_epoch is not None else self._samples[-1][0]
        self._lambda_history.append((now, lam))
        cutoff_z = now - self.zscore_history_seconds
        while self._lambda_history and self._lambda_history[0][0] < cutoff_z:
            self._lambda_history.popleft()

        if len(self._lambda_history) >= 5:
            vals = [v for _, v in self._lambda_history]
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            sd = math.sqrt(var) if var > 0 else 0.0
            z = (lam - mean) / sd if sd > 0 else 0.0
        else:
            z = 0.0

        return {
            "kyle_lambda": lam,
            "kyle_lambda_zscore": z,
            "kyle_signed_flow": net_signed,
            "n_samples": len(self._samples),
        }
