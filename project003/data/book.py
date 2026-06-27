"""Order-book primitives — `BookLevel` and `OrderBook`.

Pure data + accessor methods. Lives in its own module so other consumers
(strategy code, telemetry, tests) can import the book types without
pulling in the full `L2Stream` and its IBKR dependencies.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(slots=True)
class BookLevel:
    """One price level in the order book."""
    price: float
    size: int
    count: int
    timestamp: float


@dataclass
class OrderBook:
    """Full L2 order book for TSLA."""
    bids: dict[float, BookLevel] = field(default_factory=dict)
    asks: dict[float, BookLevel] = field(default_factory=dict)
    last_update: float = 0.0

    def best_bid(self) -> Optional[BookLevel]:
        if not self.bids:
            return None
        return self.bids[max(self.bids.keys())]

    def best_ask(self) -> Optional[BookLevel]:
        if not self.asks:
            return None
        return self.asks[min(self.asks.keys())]

    def spread(self) -> float:
        bb, ba = self.best_bid(), self.best_ask()
        return ba.price - bb.price if bb and ba else 0.0

    def spread_bps(self) -> float:
        bb, ba = self.best_bid(), self.best_ask()
        if bb and ba and bb.price > 0:
            return (ba.price - bb.price) / ((bb.price + ba.price) / 2) * 10000
        return 0.0

    def mid_price(self) -> float:
        bb, ba = self.best_bid(), self.best_ask()
        return (bb.price + ba.price) / 2 if bb and ba else 0.0

    def bid_depth(self, levels: int = 5) -> list[BookLevel]:
        prices = sorted(self.bids.keys(), reverse=True)[:levels]
        return [self.bids[p] for p in prices]

    def ask_depth(self, levels: int = 5) -> list[BookLevel]:
        prices = sorted(self.asks.keys())[:levels]
        return [self.asks[p] for p in prices]

    def bid_total_size(self, levels: int = 5) -> int:
        return sum(l.size for l in self.bid_depth(levels))

    def ask_total_size(self, levels: int = 5) -> int:
        return sum(l.size for l in self.ask_depth(levels))

    def imbalance(self, levels: int = 5) -> float:
        bid_sz = self.bid_total_size(levels)
        ask_sz = self.ask_total_size(levels)
        total = bid_sz + ask_sz
        return bid_sz / total if total > 0 else 0.5

    def snapshot(self) -> dict:
        bb, ba = self.best_bid(), self.best_ask()
        return {
            "best_bid": bb.price if bb else 0,
            "best_bid_size": bb.size if bb else 0,
            "best_ask": ba.price if ba else 0,
            "best_ask_size": ba.size if ba else 0,
            "spread": round(self.spread(), 4),
            "spread_bps": round(self.spread_bps(), 1),
            "imbalance_5": round(self.imbalance(5), 3),
            "imbalance_10": round(self.imbalance(10), 3),
            "bid_depth_5": self.bid_total_size(5),
            "ask_depth_5": self.ask_total_size(5),
            "bid_levels": len(self.bids),
            "ask_levels": len(self.asks),
            "last_update": self.last_update,
        }
