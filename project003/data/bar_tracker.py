"""Bar tracker — assembles tick-by-tick mid prices into OHLC bars.

Many m011 voters need OHLCV bars (Bollinger, Donchian, ATR, pivots, MACD,
RSI, etc.) — this tracker is the single source. Subscribes to tick events
via ``on_quote(ts, mid)`` and ``on_trade(ts, price, size)``, emits bars
of configurable period (default 60s).

Bars are accessible as a deque of dataclass entries; voters read the last
N. Reset at session boundaries via ``reset_session()``.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Bar:
    """One OHLCV bar."""
    ts_start: float
    ts_end: float
    open: float
    high: float
    low: float
    close: float
    volume: int = 0
    n_trades: int = 0


class BarTracker:
    """Period-bar assembly from streaming ticks.

    Parameters
    ----------
    period_seconds : bar length in seconds (default 60 = 1-min bars)
    max_bars : how many history bars to keep (default 600 = 10 hours of 1-min)
    """

    def __init__(self, period_seconds: int = 60, max_bars: int = 600):
        if period_seconds <= 0:
            raise ValueError("period_seconds must be positive")
        self.period_seconds = period_seconds
        self.bars: deque[Bar] = deque(maxlen=max_bars)
        self._current: Optional[Bar] = None
        self._last_mid: Optional[float] = None

    def reset_session(self) -> None:
        self.bars.clear()
        self._current = None
        self._last_mid = None

    def _start_bar(self, ts: float, mid: float) -> Bar:
        # snap ts to the bar grid
        bar_start = math.floor(ts / self.period_seconds) * self.period_seconds
        bar_end = bar_start + self.period_seconds
        return Bar(ts_start=bar_start, ts_end=bar_end,
                   open=mid, high=mid, low=mid, close=mid)

    def on_quote(self, ts: float, mid: float) -> None:
        """Feed a mid-price tick. Updates current bar's H/L/C."""
        if mid <= 0 or ts <= 0:
            return
        self._last_mid = mid
        if self._current is None:
            self._current = self._start_bar(ts, mid)
            return
        if ts >= self._current.ts_end:
            # close current, possibly open new
            self.bars.append(self._current)
            self._current = self._start_bar(ts, mid)
        else:
            self._current.high = max(self._current.high, mid)
            self._current.low = min(self._current.low, mid)
            self._current.close = mid

    def on_trade(self, ts: float, price: float, size: int) -> None:
        """Feed a trade print. Updates volume + trade count."""
        if price <= 0 or size <= 0 or ts <= 0:
            return
        if self._current is None:
            self._current = self._start_bar(ts, price)
        elif ts >= self._current.ts_end:
            self.bars.append(self._current)
            self._current = self._start_bar(ts, price)
        self._current.volume += size
        self._current.n_trades += 1
        # trade prices also update H/L/C
        self._current.high = max(self._current.high, price)
        self._current.low = min(self._current.low, price)
        self._current.close = price

    # ─────────────────────────────────────────────────────────────────
    def get_bars(self, n: int) -> list[Bar]:
        """Return the most recent n closed bars (excluding the current incomplete one)."""
        out = list(self.bars)[-n:] if n > 0 else []
        return out

    def get_latest_complete_bar(self) -> Optional[Bar]:
        return self.bars[-1] if self.bars else None

    def features(self) -> dict:
        """Return summary stats useful to voters."""
        if not self.bars:
            return {"n_bars": 0, "last_close": self._last_mid or 0.0,
                    "last_volume": 0, "last_high": 0.0, "last_low": 0.0}
        last = self.bars[-1]
        return {"n_bars": len(self.bars),
                "last_close": last.close,
                "last_volume": last.volume,
                "last_high": last.high,
                "last_low": last.low,
                "last_open": last.open}
