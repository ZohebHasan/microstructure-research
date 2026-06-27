"""Multi-level quote imbalance tracker.

The L2 book has 10 levels per side. A naive 'imbalance' that only looks at
level 1 misses the bigger picture. The multi-level estimator weights deeper
levels by their distance from mid and computes a single normalised
imbalance score.

Formula (Avellaneda/Stoikov 2008-style):

    weighted_bid = Σ (bid_size_k * w_k)
    weighted_ask = Σ (ask_size_k * w_k)
    multi_imb    = (weighted_bid - weighted_ask) / (weighted_bid + weighted_ask)
    where w_k = exp(-decay * k)    # exponential decay from top of book

Used by m011-14.
"""
from __future__ import annotations

import math
from typing import Optional


class MultiLevelQuoteTracker:
    def __init__(self, depth: int = 10, decay: float = 0.5):
        self.depth = depth
        self.decay = decay
        self._weights = [math.exp(-decay * k) for k in range(depth)]
        self._last_features: dict = self._empty()

    def reset_session(self) -> None:
        self._last_features = self._empty()

    def on_book(self, bid_depth: list[tuple[float, int]],
                ask_depth: list[tuple[float, int]],
                ts: Optional[float] = None) -> None:
        """Ingest a multi-level book snapshot.

        bid_depth, ask_depth are lists of (price, size) sorted from
        best to worst (i.e. highest bid first, lowest ask first).
        """
        if not bid_depth or not ask_depth:
            return

        levels = min(len(bid_depth), len(ask_depth), self.depth)
        if levels == 0:
            return

        wbid = sum(bid_depth[k][1] * self._weights[k] for k in range(levels))
        wask = sum(ask_depth[k][1] * self._weights[k] for k in range(levels))
        total = wbid + wask
        imb = (wbid - wask) / total if total > 0 else 0.0

        # also expose raw L1 imbalance for comparison
        l1_total = bid_depth[0][1] + ask_depth[0][1]
        l1_imb = (bid_depth[0][1] - ask_depth[0][1]) / l1_total if l1_total > 0 else 0.0

        self._last_features = {
            "multi_quote_imb": imb,
            "l1_quote_imb": l1_imb,
            "weighted_bid_size": wbid,
            "weighted_ask_size": wask,
            "depth_used": levels,
            "ts": ts or 0.0,
        }

    def features(self) -> dict:
        return dict(self._last_features)

    def _empty(self) -> dict:
        return {"multi_quote_imb": 0.0, "l1_quote_imb": 0.0,
                "weighted_bid_size": 0.0, "weighted_ask_size": 0.0,
                "depth_used": 0, "ts": 0.0}
