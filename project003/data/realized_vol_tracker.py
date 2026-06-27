"""Realized volatility tracker — rolling RV from log returns.

Used by m011-11 (RV/IV gap gate). Maintains a deque of fixed-interval
log returns and reports an annualized realized-volatility estimate over
a rolling window.

Annualization conventions for US equities:
  trading minutes per year ≈ 252 days × 6.5 hours × 60 min = 98 280

  σ_annual = σ_window × sqrt(98 280 / window_minutes)

This matches the convention used in most academic vol literature and in
broker-side IV displays.

Usage:
    rv = RealizedVolTracker(window_minutes=30, sample_interval_seconds=30)
    rv.reset_session()
    # feed mids from the L2 stream:
    rv.on_quote(ts, mid)
    # at decision time:
    feats = rv.features()
    # → {'rv_annualized': 0.42, 'samples': 56, ...}
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class RealizedVolTracker:
    """Rolling realized-vol estimator from mid-price quotes."""

    TRADING_MIN_PER_YEAR = 252 * 6.5 * 60   # 98 280

    def __init__(
        self,
        window_minutes: int = 30,
        sample_interval_seconds: int = 30,
    ):
        if window_minutes <= 0 or sample_interval_seconds <= 0:
            raise ValueError("window_minutes and sample_interval_seconds must be positive")

        self.window_minutes = window_minutes
        self.sample_interval_seconds = sample_interval_seconds

        # rolling log returns, sampled at fixed interval
        max_samples = max(2, int(window_minutes * 60 / sample_interval_seconds) + 4)
        self._returns: deque[tuple[float, float]] = deque(maxlen=max_samples)

        # recent quote samples for return computation
        self._last_sample_ts: Optional[float] = None
        self._last_sample_mid: Optional[float] = None

    # ─────────────────────────────────────────────────────────────────
    def reset_session(self) -> None:
        self._returns.clear()
        self._last_sample_ts = None
        self._last_sample_mid = None

    # ─────────────────────────────────────────────────────────────────
    def on_quote(self, ts: float, mid_price: float) -> None:
        """Ingest one mid-price quote.

        Samples a log return every ``sample_interval_seconds``. Quotes
        between samples are ignored (avoids over-counting microstructure
        noise; the window-level σ is what matters).
        """
        if mid_price <= 0 or ts <= 0:
            return

        if self._last_sample_ts is None:
            self._last_sample_ts = ts
            self._last_sample_mid = mid_price
            return

        if ts - self._last_sample_ts >= self.sample_interval_seconds:
            r = math.log(mid_price / self._last_sample_mid) if self._last_sample_mid > 0 else 0.0
            self._returns.append((ts, r))
            self._last_sample_ts = ts
            self._last_sample_mid = mid_price

    # ─────────────────────────────────────────────────────────────────
    def features(self, now_epoch_seconds: Optional[float] = None) -> dict:
        """Snapshot of realized-vol features."""
        if len(self._returns) < 3:
            return self._empty_features(now_epoch_seconds)

        now = now_epoch_seconds if now_epoch_seconds is not None else self._returns[-1][0]
        cutoff = now - self.window_minutes * 60

        window_returns = [r for ts, r in self._returns if ts >= cutoff]
        if len(window_returns) < 3:
            return self._empty_features(now)

        mean = sum(window_returns) / len(window_returns)
        var = sum((r - mean) ** 2 for r in window_returns) / len(window_returns)
        # σ over the SAMPLE interval (not the full window). To get σ over
        # the window, multiply by sqrt(samples). To get annual, multiply
        # σ_window by sqrt(year_mins / window_mins).
        # Equivalent: σ_per_sample × sqrt(samples_per_year)
        sigma_per_sample = math.sqrt(var) if var > 0 else 0.0
        samples_per_year = self.TRADING_MIN_PER_YEAR * 60 / self.sample_interval_seconds
        rv_annualized = sigma_per_sample * math.sqrt(samples_per_year)

        return {
            "rv_annualized": rv_annualized,
            "rv_window_minutes": self.window_minutes,
            "rv_samples": len(window_returns),
            "rv_last_update": now,
        }

    def _empty_features(self, now: Optional[float]) -> dict:
        return {
            "rv_annualized": 0.0,
            "rv_window_minutes": self.window_minutes,
            "rv_samples": 0,
            "rv_last_update": now or 0.0,
        }
