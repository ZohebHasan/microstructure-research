"""Order book feature extraction for TSLA 0DTE entry/exit signals.

Extracts a fixed-size feature vector from L2 order book data.
Works with both live (IBKR) and historical (Databento) data.

Feature Groups (48 total):
  1. Imbalance (8)       — distance-weighted, multi-level bid/ask pressure
  2. Walls (6)           — large orders, proximity, persistence
  3. Spread (4)          — absolute, relative, trend, percentile
  4. Velocity (4)        — depth change rate, acceleration, tick pressure
  5. Absorption (4)      — hidden buying/selling at best bid/ask
  6. Microstructure (6)  — level count, density, top-heaviness, depth ratio
  7. Order Count (6)     — orders per level, institutional vs retail, concentration
  8. Event Flow (6)      — add/cancel rates, cancel ratio, trade aggressiveness
  9. Trade Flow (4)      — large trade ratio, arrival rate, buy/sell imbalance, intensity

Usage:
    extractor = BookFeatureExtractor()
    extractor.update(book_snapshot)              # basic (from IBKR)
    extractor.update_rich(rich_snapshot)          # full (from Databento)
    vec = extractor.feature_vector()              # np.array shape (48,)
"""
from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import numpy as np


FEATURE_NAMES = [
    # ── Imbalance (8) ──
    "imb_1",                # top-of-book bid vs ask size
    "imb_3",                # top 3 levels
    "imb_5",                # top 5 levels
    "imb_10",               # top 10 levels
    "imb_weighted_5",       # distance-weighted, 5 levels
    "imb_weighted_10",      # distance-weighted, 10 levels
    "imb_delta_5s",         # change in imb_weighted_5 over 5s
    "imb_delta_10s",        # change over 10s

    # ── Walls (6) ──
    "bid_wall_size",        # largest bid within 0.5% (normalized)
    "bid_wall_dist",        # distance of bid wall from mid (%)
    "ask_wall_size",        # largest ask within 0.5%
    "ask_wall_dist",        # distance of ask wall from mid
    "wall_imbalance",       # bid_wall_size - ask_wall_size
    "wall_count_ratio",     # large bid levels / total large levels

    # ── Spread (4) ──
    "spread_bps",           # current spread in basis points
    "spread_vs_avg",        # current / 30s average (>1 = widening)
    "spread_trend",         # slope over last 10s
    "spread_percentile",    # rank in last 60s (0=tight, 1=wide)

    # ── Velocity (4) ──
    "bid_depth_velocity",   # rate of change of bid depth (shares/sec)
    "ask_depth_velocity",   # rate of change of ask depth
    "depth_accel",          # acceleration of net depth change
    "tick_pressure",        # signed trade imbalance over last 10s

    # ── Absorption (4) ──
    "bid_absorption",       # cumulative bid absorption (0 to 1)
    "ask_absorption",       # cumulative ask absorption
    "net_absorption",       # bid - ask (-1 to +1)
    "absorption_intensity", # max(bid, ask)

    # ── Microstructure (6) ──
    "bid_levels",           # number of active bid levels
    "ask_levels",           # number of active ask levels
    "bid_level_density",    # avg size per bid level
    "ask_level_density",    # avg size per ask level
    "top_heaviness",        # % of depth in top 3 levels
    "book_depth_ratio",     # total bid / total ask depth

    # ── Order Count (6) — NEW: from bid_ct/ask_ct fields ──
    "bid_orders_top1",      # number of orders at best bid (1=institution, many=retail)
    "ask_orders_top1",      # number of orders at best ask
    "order_count_imb",      # bid order count vs ask order count at top 5 (-1 to +1)
    "avg_order_size_bid",   # avg size per order on bid side (large = institutional)
    "avg_order_size_ask",   # avg size per order on ask side
    "order_concentration",  # are orders concentrated (few big) or dispersed (many small)? 0-1

    # ── Event Flow (6) — NEW: from action/side fields ──
    "add_rate_bid",         # bid adds per second (last 10s)
    "add_rate_ask",         # ask adds per second
    "cancel_rate_bid",      # bid cancels per second
    "cancel_rate_ask",      # ask cancels per second
    "cancel_ratio",         # total cancels / total adds (high = spoofing, normal ~0.3-0.5)
    "trade_aggressor_imb",  # trades hitting ask (buy) vs bid (sell) in last 10s

    # ── Trade Flow (4) — NEW: from trade events ──
    "large_trade_ratio",    # % of volume from trades > 500 shares (institutional)
    "trade_arrival_rate",   # trades per second (last 10s)
    "trade_size_trend",     # are trades getting bigger or smaller? slope over 30s
    "trade_intensity",      # volume in last 10s / avg volume per 10s (>1 = spike)
]

NUM_FEATURES = len(FEATURE_NAMES)  # 48

# Rolling-history retention. Feature windows are time-based (longest is
# 60s); the history buffers are pruned by AGE, not by a fixed entry
# count — so the windowed features are independent of the data's update
# RATE. This is what keeps the live feed (IBKR, throttled) and the
# training feed (Databento, every-event) computing equal features.
HISTORY_MAX_AGE_S = 120.0
_HIST_CAP = 200_000   # hard overflow guard; time-pruning does the real work


@dataclass
class BookSnapshot:
    """Basic book snapshot (works with IBKR and simple Databento)."""
    bids: list[tuple[float, int]]   # [(price, size), ...] sorted high→low
    asks: list[tuple[float, int]]   # [(price, size), ...] sorted low→high
    mid: float
    spread: float
    timestamp: float


@dataclass
class RichBookSnapshot(BookSnapshot):
    """Extended snapshot with order counts and event data (Databento full)."""
    # Order counts per level: [(price, size, count), ...] for bid/ask
    bid_counts: list[tuple[float, int, int]] = field(default_factory=list)  # (price, size, order_count)
    ask_counts: list[tuple[float, int, int]] = field(default_factory=list)
    # Event that triggered this snapshot
    action: str = ""     # A=Add, C=Cancel, M=Modify, T=Trade
    side: str = ""       # B=Bid, A=Ask, N=Neither
    event_price: float = 0.0
    event_size: int = 0


class BookFeatureExtractor:
    """Stateful feature extractor — 48 features from order book data.

    Maintains rolling history for velocity, trend, and flow features.
    """

    def __init__(self, history_seconds: float = 60.0):
        self._history_seconds = history_seconds

        # Rolling histories — pruned by AGE (see HISTORY_MAX_AGE_S);
        # maxlen is only an overflow guard.
        self._imb_history: deque = deque(maxlen=_HIST_CAP)
        self._spread_history: deque = deque(maxlen=_HIST_CAP)
        self._depth_history: deque = deque(maxlen=_HIST_CAP)
        self._tick_history: deque = deque(maxlen=_HIST_CAP)

        # Absorption state
        self._last_best_bid: float = 0.0
        self._last_best_ask: float = 0.0
        self._last_bid_size: int = 0
        self._last_ask_size: int = 0
        self._absorption_bid: float = 0.0
        self._absorption_ask: float = 0.0
        self._absorption_decay_ts: float = 0.0

        # Volume context
        self._volume_window: deque = deque(maxlen=_HIST_CAP)
        self._session_volume: int = 0

        # Event flow tracking (NEW)
        self._event_history: deque = deque(maxlen=_HIST_CAP)  # (ts, action, side, size)
        self._trade_history: deque = deque(maxlen=_HIST_CAP)  # (ts, size, aggressor_side)
        self._trade_size_history: deque = deque(maxlen=_HIST_CAP)  # (ts, avg_size_10s)

        # Features
        self._features: dict = {name: 0.0 for name in FEATURE_NAMES}
        self._last_snapshot: Optional[BookSnapshot] = None

    def update(self, snap: BookSnapshot) -> dict:
        """Process a basic book snapshot (32 core features, 16 event features = 0)."""
        self._last_snapshot = snap
        now = snap.timestamp
        self._prune_history(now)
        if not snap.bids or not snap.asks or snap.mid <= 0:
            return self._features

        self._compute_imbalance(snap, now)
        self._compute_walls(snap, now)
        self._compute_spread(snap, now)
        self._compute_velocity(snap, now)
        self._compute_absorption(snap, now)
        self._compute_microstructure(snap)
        return self._features

    def update_rich(self, snap: RichBookSnapshot) -> dict:
        """Process a rich snapshot with order counts + event data (all 48 features)."""
        self.update(snap)
        now = snap.timestamp

        self._compute_order_count_features(snap)
        self._record_event(snap, now)
        self._compute_event_flow(now)
        self._compute_trade_flow(now)
        return self._features

    def update_from_book(self, book) -> dict:
        """Update from an L2Stream OrderBook object."""
        bids = [(l.price, l.size) for l in book.bid_depth(20)]
        asks = [(l.price, l.size) for l in book.ask_depth(20)]
        mid = book.mid_price()
        spread = book.spread()
        snap = BookSnapshot(bids=bids, asks=asks, mid=mid, spread=spread, timestamp=time.time())
        return self.update(snap)

    def add_trade(self, size: int, signed: int) -> None:
        """Record a trade for tick pressure."""
        now = time.time()
        self._tick_history.append((now, signed))
        self._volume_window.append((now, abs(size)))
        self._session_volume += abs(size)
        # Also record in trade history for trade flow features
        aggressor = "B" if signed > 0 else "A"
        self._trade_history.append((now, abs(size), aggressor))

    def features(self) -> dict:
        return dict(self._features)

    def feature_vector(self) -> np.ndarray:
        return np.array([self._features[name] for name in FEATURE_NAMES], dtype=np.float32)

    @staticmethod
    def feature_names() -> list[str]:
        return list(FEATURE_NAMES)

    # ── Core features (same as before) ───────────────────────

    def _compute_imbalance(self, snap: BookSnapshot, now: float) -> None:
        f = self._features
        bids, asks, mid = snap.bids, snap.asks, snap.mid

        for n, key in [(1, "imb_1"), (3, "imb_3"), (5, "imb_5"), (10, "imb_10")]:
            bid_sz = sum(s for _, s in bids[:n])
            ask_sz = sum(s for _, s in asks[:n])
            total = bid_sz + ask_sz
            f[key] = (bid_sz / total - 0.5) * 2 if total > 0 else 0.0

        for n, key in [(5, "imb_weighted_5"), (10, "imb_weighted_10")]:
            w_bid = sum(s * math.exp(-3.0 * abs(mid - p) / mid * 100) for p, s in bids[:n])
            w_ask = sum(s * math.exp(-3.0 * abs(p - mid) / mid * 100) for p, s in asks[:n])
            total = w_bid + w_ask
            f[key] = (w_bid / total - 0.5) * 2 if total > 0 else 0.0

        self._imb_history.append((now, f["imb_weighted_5"]))
        f["imb_delta_5s"] = self._get_delta(self._imb_history, now, 5.0)
        f["imb_delta_10s"] = self._get_delta(self._imb_history, now, 10.0)

    def _compute_walls(self, snap: BookSnapshot, now: float) -> None:
        f = self._features
        mid = snap.mid
        threshold = self._adaptive_wall_threshold()

        best_bid_wall = (0, 0.0)
        for price, size in snap.bids:
            dist = (mid - price) / mid * 100
            if dist > 0.5:
                break
            if size > best_bid_wall[0]:
                best_bid_wall = (size, dist)

        best_ask_wall = (0, 0.0)
        for price, size in snap.asks:
            dist = (price - mid) / mid * 100
            if dist > 0.5:
                break
            if size > best_ask_wall[0]:
                best_ask_wall = (size, dist)

        f["bid_wall_size"] = best_bid_wall[0] / threshold if threshold > 0 else 0
        f["bid_wall_dist"] = best_bid_wall[1]
        f["ask_wall_size"] = best_ask_wall[0] / threshold if threshold > 0 else 0
        f["ask_wall_dist"] = best_ask_wall[1]
        f["wall_imbalance"] = f["bid_wall_size"] - f["ask_wall_size"]

        big_bids = sum(1 for _, s in snap.bids[:10] if s >= threshold)
        big_asks = sum(1 for _, s in snap.asks[:10] if s >= threshold)
        total_big = big_bids + big_asks
        f["wall_count_ratio"] = big_bids / total_big if total_big > 0 else 0.5

    def _compute_spread(self, snap: BookSnapshot, now: float) -> None:
        f = self._features
        mid = snap.mid
        spread_bps = (snap.spread / mid * 10000) if mid > 0 else 0

        f["spread_bps"] = spread_bps
        self._spread_history.append((now, spread_bps))

        cutoff_30 = now - 30
        recent = [sp for ts, sp in self._spread_history if ts > cutoff_30]
        avg = sum(recent) / len(recent) if recent else spread_bps
        f["spread_vs_avg"] = spread_bps / avg if avg > 0 else 1.0
        f["spread_trend"] = self._get_delta(self._spread_history, now, 10.0)

        cutoff_60 = now - 60
        all_sp = sorted([sp for ts, sp in self._spread_history if ts > cutoff_60])
        if len(all_sp) >= 3:
            f["spread_percentile"] = sum(1 for sp in all_sp if sp <= spread_bps) / len(all_sp)
        else:
            f["spread_percentile"] = 0.5

    def _compute_velocity(self, snap: BookSnapshot, now: float) -> None:
        f = self._features
        bid_total = sum(s for _, s in snap.bids[:10])
        ask_total = sum(s for _, s in snap.asks[:10])
        self._depth_history.append((now, bid_total, ask_total))

        target = now - 5.0
        old = None
        for ts, ob, oa in reversed(self._depth_history):
            if ts <= target:
                old = (ts, ob, oa)
                break

        if old and (now - old[0]) > 0.5:
            elapsed = now - old[0]
            f["bid_depth_velocity"] = (bid_total - old[1]) / elapsed
            f["ask_depth_velocity"] = (ask_total - old[2]) / elapsed
        else:
            f["bid_depth_velocity"] = 0.0
            f["ask_depth_velocity"] = 0.0

        target_10 = now - 10.0
        old_10 = None
        for ts, ob, oa in reversed(self._depth_history):
            if ts <= target_10:
                old_10 = (ts, ob, oa)
                break

        if old and old_10:
            e1 = now - old[0]
            e2 = old[0] - old_10[0]
            if e1 > 0.5 and e2 > 0.5:
                v_now = (bid_total - old[1] - (ask_total - old[2])) / e1
                v_prev = (old[1] - old_10[1] - (old[2] - old_10[2])) / e2
                f["depth_accel"] = v_now - v_prev
            else:
                f["depth_accel"] = 0.0
        else:
            f["depth_accel"] = 0.0

        cutoff = now - 10.0
        buy = sum(s for ts, s in self._tick_history if ts > cutoff and s > 0)
        sell = sum(abs(s) for ts, s in self._tick_history if ts > cutoff and s < 0)
        total = buy + sell
        f["tick_pressure"] = (buy / total - 0.5) * 2 if total > 0 else 0.0

    def _compute_absorption(self, snap: BookSnapshot, now: float) -> None:
        f = self._features
        if not snap.bids or not snap.asks:
            return

        bb_price, bb_size = snap.bids[0]
        ba_price, ba_size = snap.asks[0]

        if now - self._absorption_decay_ts > 1.0:
            self._absorption_bid *= 0.8
            self._absorption_ask *= 0.8
            self._absorption_decay_ts = now

        if bb_price == self._last_best_bid and bb_price > 0:
            if self._last_bid_size > 50 and bb_size >= self._last_bid_size * 0.8:
                if max(self._last_bid_size - bb_size, 0) == 0:
                    self._absorption_bid += self._last_bid_size * 0.1
        else:
            self._absorption_bid *= 0.5

        if ba_price == self._last_best_ask and ba_price > 0:
            if self._last_ask_size > 50 and ba_size >= self._last_ask_size * 0.8:
                if max(self._last_ask_size - ba_size, 0) == 0:
                    self._absorption_ask += self._last_ask_size * 0.1
        else:
            self._absorption_ask *= 0.5

        self._last_best_bid = bb_price
        self._last_best_ask = ba_price
        self._last_bid_size = bb_size
        self._last_ask_size = ba_size

        max_abs = 5000.0
        bid_norm = min(self._absorption_bid / max_abs, 1.0)
        ask_norm = min(self._absorption_ask / max_abs, 1.0)
        f["bid_absorption"] = bid_norm
        f["ask_absorption"] = ask_norm
        f["net_absorption"] = bid_norm - ask_norm
        f["absorption_intensity"] = max(bid_norm, ask_norm)

    def _compute_microstructure(self, snap: BookSnapshot) -> None:
        f = self._features
        n_bids = len(snap.bids)
        n_asks = len(snap.asks)
        f["bid_levels"] = n_bids
        f["ask_levels"] = n_asks

        bid_total = sum(s for _, s in snap.bids)
        ask_total = sum(s for _, s in snap.asks)
        f["bid_level_density"] = bid_total / n_bids if n_bids > 0 else 0
        f["ask_level_density"] = ask_total / n_asks if n_asks > 0 else 0

        top3_bid = sum(s for _, s in snap.bids[:3])
        top3_ask = sum(s for _, s in snap.asks[:3])
        total = bid_total + ask_total
        f["top_heaviness"] = (top3_bid + top3_ask) / total if total > 0 else 0.5
        f["book_depth_ratio"] = bid_total / ask_total if ask_total > 0 else 1.0

    # ── NEW: Order Count features (from bid_ct/ask_ct) ───────

    def _compute_order_count_features(self, snap: RichBookSnapshot) -> None:
        """Extract features from order count data — institutional vs retail detection."""
        f = self._features

        # Orders at top of book
        if snap.bid_counts:
            f["bid_orders_top1"] = float(snap.bid_counts[0][2])  # count at best bid
        else:
            f["bid_orders_top1"] = 0.0

        if snap.ask_counts:
            f["ask_orders_top1"] = float(snap.ask_counts[0][2])
        else:
            f["ask_orders_top1"] = 0.0

        # Order count imbalance across top 5 levels
        bid_orders_5 = sum(ct for _, _, ct in snap.bid_counts[:5]) if snap.bid_counts else 0
        ask_orders_5 = sum(ct for _, _, ct in snap.ask_counts[:5]) if snap.ask_counts else 0
        total_orders = bid_orders_5 + ask_orders_5
        f["order_count_imb"] = (bid_orders_5 / total_orders - 0.5) * 2 if total_orders > 0 else 0.0

        # Average order size (total size / order count) — large = institutional
        bid_sz_5 = sum(sz for _, sz, _ in snap.bid_counts[:5]) if snap.bid_counts else 0
        ask_sz_5 = sum(sz for _, sz, _ in snap.ask_counts[:5]) if snap.ask_counts else 0
        f["avg_order_size_bid"] = bid_sz_5 / bid_orders_5 if bid_orders_5 > 0 else 0.0
        f["avg_order_size_ask"] = ask_sz_5 / ask_orders_5 if ask_orders_5 > 0 else 0.0

        # Order concentration: are there few big orders or many small?
        # Herfindahl-like: if top level has most orders, concentration is low (dispersed)
        # If one level has very few orders but huge size, concentration is high (institutional)
        if bid_sz_5 > 0 and bid_orders_5 > 0:
            avg_bid = bid_sz_5 / bid_orders_5
            # Coefficient of variation of size/order across levels
            sizes_per_order = []
            for _, sz, ct in snap.bid_counts[:5]:
                if ct > 0:
                    sizes_per_order.append(sz / ct)
            if len(sizes_per_order) >= 2:
                mean_spo = sum(sizes_per_order) / len(sizes_per_order)
                var_spo = sum((x - mean_spo) ** 2 for x in sizes_per_order) / len(sizes_per_order)
                cv = (var_spo ** 0.5) / mean_spo if mean_spo > 0 else 0
                f["order_concentration"] = min(cv / 2.0, 1.0)  # normalize to 0-1
            else:
                f["order_concentration"] = 0.0
        else:
            f["order_concentration"] = 0.0

    # ── NEW: Event Flow features (from action/side) ──────────

    def _record_event(self, snap: RichBookSnapshot, now: float) -> None:
        """Record an order book event for flow computation."""
        if snap.action and snap.side:
            self._event_history.append((now, snap.action, snap.side, snap.event_size))
            # If this is a trade event, also record it
            if snap.action == "T" and snap.event_size > 0:
                self._trade_history.append((now, snap.event_size, snap.side))

    def _compute_event_flow(self, now: float) -> None:
        """Compute add/cancel rates and trade aggressor imbalance."""
        f = self._features
        cutoff = now - 10.0
        elapsed = 10.0

        recent = [(ts, act, side, sz) for ts, act, side, sz in self._event_history if ts > cutoff]

        add_bid = sum(1 for _, a, s, _ in recent if a == "A" and s == "B")
        add_ask = sum(1 for _, a, s, _ in recent if a == "A" and s == "A")
        cancel_bid = sum(1 for _, a, s, _ in recent if a in ("C", "D") and s == "B")
        cancel_ask = sum(1 for _, a, s, _ in recent if a in ("C", "D") and s == "A")

        f["add_rate_bid"] = add_bid / elapsed
        f["add_rate_ask"] = add_ask / elapsed
        f["cancel_rate_bid"] = cancel_bid / elapsed
        f["cancel_rate_ask"] = cancel_ask / elapsed

        total_adds = add_bid + add_ask
        total_cancels = cancel_bid + cancel_ask
        f["cancel_ratio"] = total_cancels / total_adds if total_adds > 0 else 0.0

        # Trade aggressor: trades hitting ask = buy aggressor, hitting bid = sell
        trades_buy = sum(1 for _, a, s, _ in recent if a == "T" and s == "A")
        trades_sell = sum(1 for _, a, s, _ in recent if a == "T" and s == "B")
        total_trades = trades_buy + trades_sell
        f["trade_aggressor_imb"] = (trades_buy / total_trades - 0.5) * 2 if total_trades > 0 else 0.0

    def _compute_trade_flow(self, now: float) -> None:
        """Compute trade-level features: large trade ratio, arrival rate, etc."""
        f = self._features
        cutoff = now - 10.0
        elapsed = 10.0

        recent = [(ts, sz, side) for ts, sz, side in self._trade_history if ts > cutoff]

        if not recent:
            f["large_trade_ratio"] = 0.0
            f["trade_arrival_rate"] = 0.0
            f["trade_size_trend"] = 0.0
            f["trade_intensity"] = 0.0
            return

        total_vol = sum(sz for _, sz, _ in recent)
        large_vol = sum(sz for _, sz, _ in recent if sz >= 500)
        f["large_trade_ratio"] = large_vol / total_vol if total_vol > 0 else 0.0
        f["trade_arrival_rate"] = len(recent) / elapsed

        # Trade size trend: compare avg size in last 5s vs previous 5s
        cutoff_5 = now - 5.0
        recent_5 = [sz for ts, sz, _ in recent if ts > cutoff_5]
        older_5 = [sz for ts, sz, _ in recent if ts <= cutoff_5]
        avg_recent = sum(recent_5) / len(recent_5) if recent_5 else 0
        avg_older = sum(older_5) / len(older_5) if older_5 else avg_recent
        f["trade_size_trend"] = (avg_recent - avg_older) / max(avg_older, 1)

        # Trade intensity: current 10s volume vs rolling average
        cutoff_60 = now - 60.0
        trades_60 = [(ts, sz) for ts, sz, _ in self._trade_history if ts > cutoff_60]
        if len(trades_60) > len(recent):
            avg_10s_vol = sum(sz for _, sz in trades_60) / 6.0  # 60s / 6 = avg per 10s
            f["trade_intensity"] = total_vol / avg_10s_vol if avg_10s_vol > 0 else 1.0
        else:
            f["trade_intensity"] = 1.0

    # ── Helpers ──────────────────────────────────────────────

    def _prune_history(self, now: float) -> None:
        """Drop history entries older than HISTORY_MAX_AGE_S. Keeps the
        rolling windows time-bounded so features don't depend on the
        data's update rate (the live and training feeds differ in rate)."""
        cutoff = now - HISTORY_MAX_AGE_S
        for hist in (self._imb_history, self._spread_history,
                     self._depth_history, self._tick_history,
                     self._volume_window, self._event_history,
                     self._trade_history, self._trade_size_history):
            while hist and hist[0][0] < cutoff:
                hist.popleft()

    def _get_delta(self, history: deque, now: float, lookback: float) -> float:
        if len(history) < 2:
            return 0.0
        current = history[-1][1]
        target = now - lookback
        # Walk newest→oldest and take the first entry at or before
        # `target` — the sample from ~`lookback`s ago. Iterating
        # oldest→newest instead returns the buffer's OLDEST entry, which
        # makes the lookback depend on buffer size, not wall-clock time.
        for entry in reversed(history):
            if entry[0] <= target:
                return current - entry[1]
        return 0.0

    def _adaptive_wall_threshold(self) -> int:
        now = time.time()
        cutoff = now - 60
        recent_vol = sum(sz for ts, sz in self._volume_window if ts > cutoff)
        if recent_vol < 10_000:
            return 300
        elif recent_vol < 100_000:
            return 500
        elif recent_vol < 500_000:
            return 1000
        return 2000


# ── Dataset Building ─────────────────────────────────────────

@dataclass
class LabeledBookSample:
    """One training sample: features + future outcomes."""
    timestamp: float
    price: float
    features: np.ndarray
    ret_10s: Optional[float] = None
    ret_30s: Optional[float] = None
    ret_60s: Optional[float] = None
    ret_300s: Optional[float] = None
    dir_10s: Optional[int] = None
    dir_30s: Optional[int] = None
    dir_60s: Optional[int] = None


class BookDatasetBuilder:
    """Collects feature snapshots and labels with future price outcomes."""

    def __init__(self, flat_threshold_pct: float = 0.02):
        self._samples: list[dict] = []
        self._flat_threshold = flat_threshold_pct

    def add_sample(self, timestamp: float, price: float, features: np.ndarray) -> None:
        self._samples.append({"ts": timestamp, "price": price, "features": features.copy()})

    def label_all(self) -> list[LabeledBookSample]:
        labeled = []
        prices = [(s["ts"], s["price"]) for s in self._samples]
        for i, sample in enumerate(self._samples):
            ts, price = sample["ts"], sample["price"]
            ls = LabeledBookSample(timestamp=ts, price=price, features=sample["features"])
            for horizon, attr_ret, attr_dir in [
                (10, "ret_10s", "dir_10s"), (30, "ret_30s", "dir_30s"),
                (60, "ret_60s", "dir_60s"), (300, "ret_300s", None),
            ]:
                fp = self._find_price_at(prices, i, ts + horizon)
                if fp is not None:
                    ret = (fp - price) / price * 100
                    setattr(ls, attr_ret, ret)
                    if attr_dir:
                        if ret > self._flat_threshold:
                            setattr(ls, attr_dir, 1)
                        elif ret < -self._flat_threshold:
                            setattr(ls, attr_dir, -1)
                        else:
                            setattr(ls, attr_dir, 0)
            labeled.append(ls)
        return labeled

    def save(self, path: str) -> None:
        import pandas as pd
        labeled = self.label_all()
        rows = []
        for s in labeled:
            row = {"timestamp": s.timestamp, "price": s.price,
                   "ret_10s": s.ret_10s, "ret_30s": s.ret_30s,
                   "ret_60s": s.ret_60s, "ret_300s": s.ret_300s,
                   "dir_10s": s.dir_10s, "dir_30s": s.dir_30s, "dir_60s": s.dir_60s}
            for j, name in enumerate(FEATURE_NAMES):
                row[name] = float(s.features[j]) if j < len(s.features) else 0.0
            rows.append(row)
        df = pd.DataFrame(rows)
        df.to_parquet(path, index=False)
        print(f"Saved {len(df)} samples to {path}")

    def _find_price_at(self, prices, start_idx, target_ts):
        best, best_dist = None, float("inf")
        for j in range(start_idx, min(start_idx + 500, len(prices))):
            dist = abs(prices[j][0] - target_ts)
            if dist < best_dist:
                best, best_dist = prices[j][1], dist
            if prices[j][0] > target_ts + 5:
                break
        return best if best_dist < 5.0 else None

    @property
    def sample_count(self) -> int:
        return len(self._samples)
