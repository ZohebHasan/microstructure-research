"""Intraday VWAP + intraday-vol tracker.

VWAP — Volume-Weighted Average Price — is the canonical institutional
intraday anchor. Algorithmic VWAP-execution programs constantly buy/sell
to track VWAP, which creates a *reversion magnet*: when price deviates
sharply from VWAP, mean-reversion flow tends to pull it back.

The tracker maintains, from session-open onward:
  - cumulative price × volume  → VWAP
  - rolling intraday return stream → intraday volatility σ
  - session open, prev close
  - current mid (from quotes)

At decision time it exposes:
  vwap                              — running VWAP
  spot                              — most recent mid
  vwap_deviation_pct                — (spot − vwap) / vwap; signed
  vwap_deviation_zscore             — deviation / σ_intraday
  intraday_sigma_pct                — rolling stddev of N-second returns
  open_price                        — today's open
  prev_close                        — previous regular-session close
  session_minutes                   — minutes since session open (for warmup)

Usage:
    vwap = VWAPAnchorTracker(return_window_seconds=30,
                             vol_history_samples=120)
    vwap.reset_session(prev_close=423.50)
    # in the trade-print callback:
    vwap.on_trade(ts, price, size)
    # in the quote callback:
    vwap.on_quote(ts, mid_price)
    # at decision time:
    feats = vwap.features(now_epoch_seconds)
"""
from __future__ import annotations

import math
from collections import deque
from typing import Optional


class VWAPAnchorTracker:
    """Single-session VWAP + intraday vol tracker.

    Designed for live use: feed trade prints to ``on_trade`` and quote
    mids to ``on_quote``; both are O(1). Reads are O(N) over the small
    return-sample buffer for the σ estimate.

    Backtest use: same API, just call ``reset_session`` at the start of
    each historical session and feed historical trades/quotes in
    chronological order.
    """

    def __init__(
        self,
        return_window_seconds: int = 30,
        vol_history_samples: int = 120,    # 120 × 30s = ~1h of return samples
    ):
        if return_window_seconds <= 0:
            raise ValueError("return_window_seconds must be positive")

        self.return_window_seconds = return_window_seconds
        self.vol_history_samples = vol_history_samples

        # VWAP accumulators
        self._cum_pv: float = 0.0
        self._cum_v: float = 0.0

        # quote/mid stream — last (ts, mid) per second for returns
        self._mids: deque[tuple[float, float]] = deque()

        # rolling return samples for σ estimate
        self._returns: deque[float] = deque(maxlen=vol_history_samples)

        # session metadata
        self._open_price: Optional[float] = None
        self._open_ts: Optional[float] = None
        self._prev_close: Optional[float] = None
        self._last_return_ts: Optional[float] = None

    # ─────────────────────────────────────────────────────────────────
    def reset_session(self, prev_close: Optional[float] = None) -> None:
        """Call at session open (e.g. 09:30 ET) — clears all intraday state.

        prev_close is the previous regular-session close, exposed as an
        additional anchor if available.
        """
        self._cum_pv = 0.0
        self._cum_v = 0.0
        self._mids.clear()
        self._returns.clear()
        self._open_price = None
        self._open_ts = None
        self._last_return_ts = None
        self._prev_close = prev_close

    # ─────────────────────────────────────────────────────────────────
    def on_trade(self, ts: float, price: float, size: int) -> None:
        """Ingest one trade print. Updates VWAP + session-open snapshot."""
        if price <= 0 or size <= 0 or ts <= 0:
            return
        self._cum_pv += price * size
        self._cum_v += size
        if self._open_price is None:
            self._open_price = float(price)
            self._open_ts = float(ts)

    # ─────────────────────────────────────────────────────────────────
    def on_quote(self, ts: float, mid_price: float) -> None:
        """Ingest one mid-price quote — feeds the intraday-vol estimator."""
        if mid_price <= 0 or ts <= 0:
            return
        self._mids.append((ts, float(mid_price)))
        # bound the mids buffer at ~2× window so we can always look back
        cutoff = ts - 2 * self.return_window_seconds
        while self._mids and self._mids[0][0] < cutoff:
            self._mids.popleft()

        # sample a return once per return_window_seconds
        if (self._last_return_ts is None or
                ts - self._last_return_ts >= self.return_window_seconds):
            lag_ts = ts - self.return_window_seconds
            lag_mid = self._mid_at_or_before(lag_ts)
            if lag_mid is not None and lag_mid > 0:
                r = math.log(mid_price / lag_mid)
                self._returns.append(r)
                self._last_return_ts = ts

    def _mid_at_or_before(self, ts: float) -> Optional[float]:
        for t, m in reversed(self._mids):
            if t <= ts:
                return m
        return None

    # ─────────────────────────────────────────────────────────────────
    def features(self, now_epoch_seconds: Optional[float] = None) -> dict:
        """Snapshot of VWAP-anchored features for the decision loop."""
        if self._cum_v <= 0 or not self._mids:
            return self._empty_features(now_epoch_seconds)

        now = now_epoch_seconds if now_epoch_seconds is not None else self._mids[-1][0]
        spot = self._mids[-1][1]
        vwap = self._cum_pv / self._cum_v
        dev_pct = (spot - vwap) / vwap if vwap > 0 else 0.0

        # intraday σ — stddev of log returns, annualisation NOT applied
        if len(self._returns) >= 10:
            mean = sum(self._returns) / len(self._returns)
            var = sum((r - mean) ** 2 for r in self._returns) / len(self._returns)
            sigma = math.sqrt(var) if var > 0 else 0.0
        else:
            sigma = 0.0

        z = (dev_pct / sigma) if sigma > 0 else 0.0
        session_min = ((now - self._open_ts) / 60.0) if self._open_ts else 0.0

        return {
            "vwap": vwap,
            "spot": spot,
            "vwap_deviation_pct": dev_pct,
            "vwap_deviation_zscore": z,
            "intraday_sigma_pct": sigma,
            "open_price": self._open_price,
            "prev_close": self._prev_close,
            "session_minutes": session_min,
            "return_samples": len(self._returns),
            "last_update": now,
        }

    def _empty_features(self, now: Optional[float]) -> dict:
        return {
            "vwap": 0.0,
            "spot": 0.0,
            "vwap_deviation_pct": 0.0,
            "vwap_deviation_zscore": 0.0,
            "intraday_sigma_pct": 0.0,
            "open_price": self._open_price,
            "prev_close": self._prev_close,
            "session_minutes": 0.0,
            "return_samples": 0,
            "last_update": now or 0.0,
        }
