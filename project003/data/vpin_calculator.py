"""VPIN — Volume-Synchronised Probability of Informed Trading.

Easley, Lopez de Prado, O'Hara (2012). A high-frequency proxy for
"toxicity" of order flow. VPIN spiked dramatically before the May 2010
Flash Crash and other turbulent episodes, making it a regime/risk
indicator AND a directional voter (when extreme).

Mechanism (volume-bucketing):
  1. Define a fixed *volume bucket* size V (e.g., 50,000 shares).
  2. Walk the trade tape; classify each trade as buy or sell via
     bulk-volume classification (BVC) using z-score on per-bar return.
  3. When cumulative volume fills a bucket, finalise:
        bucket_imb = |buy_vol - sell_vol| / V
  4. VPIN = average of bucket_imb over the last N buckets (default 50).

High VPIN = high informed flow → next price tends to follow imbalance
direction. m011-35 uses this as a voter; also feeds the regime classifier.
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class VPINCalculator:
    def __init__(self, bucket_volume: int = 50_000, n_buckets: int = 50,
                 z_window_bars: int = 50):
        self.bucket_volume = bucket_volume
        self.n_buckets = n_buckets
        self.z_window_bars = z_window_bars

        self._current_volume: int = 0
        self._current_buy_vol: float = 0.0
        self._current_sell_vol: float = 0.0
        self._buckets: deque[float] = deque(maxlen=n_buckets)
        self._buy_vol_buckets: deque[float] = deque(maxlen=n_buckets)
        # for BVC: rolling mid-price returns
        self._returns: deque[float] = deque(maxlen=z_window_bars)
        self._last_mid: Optional[float] = None

    def reset_session(self) -> None:
        self._current_volume = 0
        self._current_buy_vol = 0.0
        self._current_sell_vol = 0.0
        self._buckets.clear()
        self._buy_vol_buckets.clear()
        self._returns.clear()
        self._last_mid = None

    def on_quote(self, ts: float, mid: float) -> None:
        if mid <= 0:
            return
        if self._last_mid is not None and self._last_mid > 0:
            r = math.log(mid / self._last_mid)
            self._returns.append(r)
        self._last_mid = mid

    def on_trade(self, ts: float, price: float, size: int) -> None:
        if price <= 0 or size <= 0:
            return
        # BVC classification: fraction buy/sell based on standardised return
        # If we don't have enough returns yet, assume 50/50.
        if len(self._returns) >= 10:
            mean = sum(self._returns) / len(self._returns)
            var = sum((r - mean) ** 2 for r in self._returns) / max(1, len(self._returns) - 1)
            sd = math.sqrt(var) if var > 0 else 0.0
            if sd > 0 and self._last_mid is not None:
                last_r = self._returns[-1] if self._returns else 0.0
                z = last_r / sd
                # phi(z) — fraction buys
                buy_frac = _phi(z)
            else:
                buy_frac = 0.5
        else:
            buy_frac = 0.5

        buy_vol = size * buy_frac
        sell_vol = size * (1 - buy_frac)
        self._current_buy_vol += buy_vol
        self._current_sell_vol += sell_vol
        self._current_volume += size

        # finalise buckets
        while self._current_volume >= self.bucket_volume:
            # take a full bucket's worth proportionally
            frac = self.bucket_volume / self._current_volume
            bv = self._current_buy_vol * frac
            sv = self._current_sell_vol * frac
            imb = abs(bv - sv) / self.bucket_volume
            self._buckets.append(imb)
            self._buy_vol_buckets.append(bv - sv)   # signed imbalance per bucket
            self._current_buy_vol -= bv
            self._current_sell_vol -= sv
            self._current_volume -= self.bucket_volume

    def features(self) -> dict:
        if not self._buckets:
            return {"vpin": 0.0, "vpin_n_buckets": 0,
                    "vpin_signed_imb": 0.0}
        vpin = sum(self._buckets) / len(self._buckets)
        signed = sum(self._buy_vol_buckets) / len(self._buy_vol_buckets)
        return {
            "vpin": vpin,
            "vpin_n_buckets": len(self._buckets),
            "vpin_signed_imb": signed,    # sign indicates net direction
        }


def _phi(z: float) -> float:
    """Standard normal CDF."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))
