"""Order book slope tracker — m011-37.

Næs & Skjeltorp (2006) measured the *slope* of the L2 book — how
quickly displayed depth grows as you walk away from the inside. A flat
slope (gentle growth) means deep liquidity; a steep slope (rapid
fall-off) means thin/fragile liquidity that will move easily.

For each side, we fit a simple linear regression of log(cumulative_size)
on distance-from-mid across the top N levels:

    log(cum_size_k) = a + slope * distance_k

A *steep* (large) slope on one side and a *gentler* slope on the other
indicates asymmetric thinning — price tends to move away from the thin
side because there's less resting liquidity to absorb pressure.

Outputs:
    - book_slope_bid     — slope coefficient for the bid stack
    - book_slope_ask     — slope coefficient for the ask stack
    - book_slope_ratio   — bid_slope / ask_slope (>1 means bid steeper)
    - book_slope_asymmetry — bid_slope - ask_slope
    - depth_used         — number of levels actually used

Citation: Næs, R., & Skjeltorp, J. A. (2006) "Order book characteristics
and the volume-volatility relation: Empirical evidence from a limit
order market", Journal of Financial Markets 9(4).
"""
from __future__ import annotations

import math
from typing import Optional


class BookSlopeTracker:
    def __init__(self, depth: int = 10, min_levels: int = 4):
        self.depth = depth
        self.min_levels = min_levels
        self._last_features: dict = self._empty()

    def reset_session(self) -> None:
        self._last_features = self._empty()

    def on_book(self, bid_depth: list[tuple[float, int]],
                ask_depth: list[tuple[float, int]],
                ts: Optional[float] = None) -> None:
        """Ingest a multi-level book snapshot and recompute slopes.

        bid_depth/ask_depth: lists of (price, size) sorted best→worst.
        """
        if not bid_depth or not ask_depth:
            return
        levels = min(len(bid_depth), len(ask_depth), self.depth)
        if levels < self.min_levels:
            return

        best_bid = bid_depth[0][0]
        best_ask = ask_depth[0][0]
        mid = (best_bid + best_ask) / 2.0
        if mid <= 0:
            return

        bid_slope = self._fit_slope(bid_depth[:levels], mid, side=+1)
        ask_slope = self._fit_slope(ask_depth[:levels], mid, side=-1)

        ratio = (bid_slope / ask_slope) if ask_slope > 0 else 0.0
        asym = bid_slope - ask_slope

        self._last_features = {
            "book_slope_bid": bid_slope,
            "book_slope_ask": ask_slope,
            "book_slope_ratio": ratio,
            "book_slope_asymmetry": asym,
            "depth_used": levels,
            "ts": ts or 0.0,
        }

    def features(self) -> dict:
        return dict(self._last_features)

    # ─────────────────────────────────────────────────────────────────
    def _fit_slope(self, depth: list[tuple[float, int]], mid: float, side: int) -> float:
        """OLS fit of log(cum_size) on distance-from-mid across levels.

        side=+1 for bids (mid - price), side=-1 for asks (price - mid).
        Returns the slope coefficient; larger = steeper (thinner) book.
        """
        xs: list[float] = []
        ys: list[float] = []
        cum = 0
        for price, size in depth:
            cum += max(size, 0)
            dist = (mid - price) if side > 0 else (price - mid)
            if dist <= 0 or cum <= 0:
                continue
            xs.append(dist)
            ys.append(math.log(cum))
        n = len(xs)
        if n < self.min_levels:
            return 0.0
        mean_x = sum(xs) / n
        mean_y = sum(ys) / n
        num = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
        den = sum((xs[i] - mean_x) ** 2 for i in range(n))
        return (num / den) if den > 0 else 0.0

    def _empty(self) -> dict:
        return {
            "book_slope_bid": 0.0,
            "book_slope_ask": 0.0,
            "book_slope_ratio": 0.0,
            "book_slope_asymmetry": 0.0,
            "depth_used": 0,
            "ts": 0.0,
        }
