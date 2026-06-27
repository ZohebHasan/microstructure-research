"""Cross-asset lead-lag tracker for QQQ → TSLA.

Background:
  TSLA has a sustained beta ≈ 1.8-2.5 to QQQ on intraday horizons. In fast
  moves QQQ leads by 1-5 seconds because it (a) is the index proxy that
  institutional flow hits first, and (b) prices in via futures and the
  TQQQ/SQQQ ETFs almost immediately, while single-name follow-through is
  paced by individual-stock liquidity. Documented in Hasbrouck (1995,
  "One Security, Many Markets") and reproduced across thousands of
  single-name studies since.

  At decision time the tracker exposes:

    qqq_return_30s        — % return of QQQ over the lookback window
    tsla_return_30s       — % return of TSLA over the lookback window
    lag_gap_pct           — β·qqq_return − tsla_return; signed
                              positive ⇒ TSLA should catch up UP
                              negative ⇒ TSLA should catch up DOWN
    beta                  — beta used for the gap calc
    qqq_current / tsla_current
    last_update

Usage:
    tracker = CrossAssetLagTracker(lookback_seconds=30, beta=2.0)
    # plumbed into both tickers' quote callbacks:
    tracker.on_quote("TSLA", ts_epoch, mid_price)
    tracker.on_quote("QQQ",  ts_epoch, mid_price)
    # at decision time:
    feats = tracker.features(now_epoch)
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class CrossAssetLagTracker:
    """Rolling lead-lag tracker for QQQ → TSLA (or any A → B pair).

    The tracker is symbol-agnostic internally; we use the convention that
    the "leader" is QQQ and the "follower" is TSLA. Beta is the expected
    sensitivity of the follower to the leader.
    """

    def __init__(
        self,
        lookback_seconds: int = 30,
        beta: float = 2.0,
        leader_symbol: str = "QQQ",
        follower_symbol: str = "TSLA",
        history_max_seconds: int = 90,  # keep ~3× lookback for safety
    ):
        if lookback_seconds <= 0:
            raise ValueError("lookback_seconds must be positive")
        if history_max_seconds < lookback_seconds * 2:
            raise ValueError("history_max_seconds must be ≥ 2× lookback_seconds")

        self.lookback_seconds = lookback_seconds
        self.beta = float(beta)
        self.leader_symbol = leader_symbol
        self.follower_symbol = follower_symbol
        self.history_max_seconds = history_max_seconds

        # (ts, price) deques per symbol
        self._leader: deque[tuple[float, float]] = deque()
        self._follower: deque[tuple[float, float]] = deque()

    # ─────────────────────────────────────────────────────────────────
    def on_quote(self, symbol: str, ts: float, mid_price: float) -> None:
        """Ingest one mid-price quote for one symbol.

        Quotes with non-positive prices or timestamps are silently dropped.
        """
        if mid_price <= 0 or ts <= 0:
            return

        if symbol == self.leader_symbol:
            buf = self._leader
        elif symbol == self.follower_symbol:
            buf = self._follower
        else:
            return  # unknown symbol — ignore

        buf.append((ts, float(mid_price)))
        cutoff = ts - self.history_max_seconds
        while buf and buf[0][0] < cutoff:
            buf.popleft()

    # ─────────────────────────────────────────────────────────────────
    def features(self, now_epoch_seconds: Optional[float] = None) -> dict:
        """Return current lead-lag features. Empty/no-history → zeros."""
        if not self._leader or not self._follower:
            return self._empty_features(now_epoch_seconds)

        now = now_epoch_seconds
        if now is None:
            # use the later of the two tickers' last updates
            now = max(self._leader[-1][0], self._follower[-1][0])

        leader_now = self._latest_price_at_or_before(self._leader, now)
        follower_now = self._latest_price_at_or_before(self._follower, now)
        if leader_now is None or follower_now is None:
            return self._empty_features(now)

        lag_ts = now - self.lookback_seconds
        leader_lag = self._latest_price_at_or_before(self._leader, lag_ts)
        follower_lag = self._latest_price_at_or_before(self._follower, lag_ts)
        if leader_lag is None or follower_lag is None:
            return self._empty_features(now)

        r_leader = (leader_now / leader_lag) - 1.0
        r_follower = (follower_now / follower_lag) - 1.0
        gap = self.beta * r_leader - r_follower

        return {
            f"{self.leader_symbol.lower()}_return_{self.lookback_seconds}s": r_leader,
            f"{self.follower_symbol.lower()}_return_{self.lookback_seconds}s": r_follower,
            "lag_gap_pct": gap,
            "lag_beta_used": self.beta,
            f"{self.leader_symbol.lower()}_current": leader_now,
            f"{self.follower_symbol.lower()}_current": follower_now,
            "last_update": now,
        }

    def _empty_features(self, now: Optional[float]) -> dict:
        return {
            f"{self.leader_symbol.lower()}_return_{self.lookback_seconds}s": 0.0,
            f"{self.follower_symbol.lower()}_return_{self.lookback_seconds}s": 0.0,
            "lag_gap_pct": 0.0,
            "lag_beta_used": self.beta,
            f"{self.leader_symbol.lower()}_current": 0.0,
            f"{self.follower_symbol.lower()}_current": 0.0,
            "last_update": now or 0.0,
        }

    @staticmethod
    def _latest_price_at_or_before(buf: deque, ts: float) -> Optional[float]:
        """Find the most recent price with timestamp ≤ ts. None if no such price.

        Linear scan from the right — fine because the typical buffer is
        only the last few seconds of ticks.
        """
        for t, p in reversed(buf):
            if t <= ts:
                return p
        return None

    # ─────────────────────────────────────────────────────────────────
    def reset(self) -> None:
        self._leader.clear()
        self._follower.clear()
