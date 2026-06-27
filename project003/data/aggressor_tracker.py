"""Lee-Ready trade aggressor classifier + signed-flow tracker.

Classifies each trade print as buy-initiated, sell-initiated, or
indeterminate using the Lee-Ready (1991) algorithm:

  - If trade price >  midpoint: BUY (lifted the ask)
  - If trade price <  midpoint: SELL (hit the bid)
  - If trade price == midpoint: use TICK rule (uptick=BUY, downtick=SELL)

Then aggregates signed volume over rolling windows to produce the
**aggressor imbalance** — the canonical microstructure feature behind
m011-13.

Citation: Lee/Ready 1991; refined in Hasbrouck 1996.

Usage::

    tracker = AggressorTracker(windows_seconds=(15, 60, 300))
    # on every quote update:
    tracker.on_quote(ts, bid, ask)
    # on every trade print:
    tracker.on_trade(ts, price, size)
    feats = tracker.features(now_epoch)
    # → {"aggressor_imb_15s": ..., "aggressor_imb_60s": ..., ...}
"""
from __future__ import annotations

from collections import deque
from typing import Optional


class AggressorTracker:
    def __init__(self, windows_seconds: tuple[int, ...] = (15, 60, 300)):
        self.windows = tuple(sorted(windows_seconds))
        self.max_window = self.windows[-1]
        # (ts, signed_volume) — positive = buy, negative = sell
        self._signed_trades: deque[tuple[float, int]] = deque()
        # cached mid for next trade classification
        self._last_mid: Optional[float] = None
        self._last_bid: Optional[float] = None
        self._last_ask: Optional[float] = None
        # last trade price for tick-rule fallback
        self._last_trade_price: Optional[float] = None
        self._last_trade_sign: int = 0

    def reset_session(self) -> None:
        self._signed_trades.clear()
        self._last_mid = None
        self._last_bid = None
        self._last_ask = None
        self._last_trade_price = None
        self._last_trade_sign = 0

    def on_quote(self, ts: float, bid: float, ask: float) -> None:
        if bid > 0 and ask > 0 and ask >= bid:
            self._last_bid = bid
            self._last_ask = ask
            self._last_mid = (bid + ask) / 2.0

    def on_trade(self, ts: float, price: float, size: int) -> None:
        if price <= 0 or size <= 0 or ts <= 0 or self._last_mid is None:
            return
        # Lee-Ready classification
        if price > self._last_mid:
            sign = +1
        elif price < self._last_mid:
            sign = -1
        else:
            # quote midpoint — fall back to tick rule
            if self._last_trade_price is not None:
                if price > self._last_trade_price:
                    sign = +1
                elif price < self._last_trade_price:
                    sign = -1
                else:
                    sign = self._last_trade_sign   # inherit prior sign
            else:
                sign = 0

        signed_vol = sign * size
        self._signed_trades.append((ts, signed_vol))
        # trim
        cutoff = ts - self.max_window
        while self._signed_trades and self._signed_trades[0][0] < cutoff:
            self._signed_trades.popleft()

        self._last_trade_price = price
        if sign != 0:
            self._last_trade_sign = sign

    def features(self, now_epoch: Optional[float] = None) -> dict:
        if not self._signed_trades:
            return {f"aggressor_imb_{w}s": 0.0 for w in self.windows} | {
                "aggressor_event_count": 0
            }
        now = now_epoch if now_epoch is not None else self._signed_trades[-1][0]
        out: dict = {}
        for w in self.windows:
            cutoff = now - w
            total = 0.0
            count = 0
            for ts, sv in reversed(self._signed_trades):
                if ts < cutoff:
                    break
                total += sv
                count += 1
            out[f"aggressor_imb_{w}s"] = total
            out[f"aggressor_count_{w}s"] = count
        out["aggressor_event_count"] = len(self._signed_trades)
        return out
