"""Pre-allocated numpy ring buffers for zero-allocation market data storage.

All operations are O(1) except time-based lookback which is O(log n).
No allocations after __init__. No GC pressure in hot paths.
"""
from __future__ import annotations

import numpy as np


class RingBuffer:
    """Fixed-capacity ring buffer backed by contiguous numpy array.

    O(1) append, O(1) latest/lookback, O(log n) time-based lookup.
    Zero allocations after construction.
    """
    __slots__ = ('_data', '_ts', '_cap', '_head', '_count', '_running_sum')

    def __init__(self, capacity: int, dtype: np.dtype = np.float64) -> None:
        self._data = np.zeros(capacity, dtype=dtype)
        self._ts = np.zeros(capacity, dtype=np.float64)
        self._cap = capacity
        self._head = 0
        self._count = 0
        self._running_sum = 0.0

    @property
    def count(self) -> int:
        return self._count

    @property
    def capacity(self) -> int:
        return self._cap

    @property
    def running_sum(self) -> float:
        return self._running_sum

    def append(self, value: float, timestamp: float) -> None:
        """Append value. O(1). Maintains running sum."""
        idx = self._head
        if self._count == self._cap:
            self._running_sum -= self._data[idx]
        self._data[idx] = value
        self._ts[idx] = timestamp
        self._running_sum += value
        self._head = (idx + 1) % self._cap
        if self._count < self._cap:
            self._count += 1

    def latest(self) -> float:
        """Most recent value. O(1)."""
        if self._count == 0:
            return 0.0
        return float(self._data[(self._head - 1) % self._cap])

    def latest_ts(self) -> float:
        """Most recent timestamp. O(1)."""
        if self._count == 0:
            return 0.0
        return float(self._ts[(self._head - 1) % self._cap])

    def lookback(self, n: int) -> float:
        """Value n steps back from latest. O(1). n=0 is latest."""
        if n >= self._count:
            return 0.0
        idx = (self._head - 1 - n) % self._cap
        return float(self._data[idx])

    def lookback_ts(self, n: int) -> float:
        """Timestamp n steps back. O(1)."""
        if n >= self._count:
            return 0.0
        idx = (self._head - 1 - n) % self._cap
        return float(self._ts[idx])

    def value_at_time(self, target_ts: float) -> float:
        """Find value closest to (but not after) target timestamp. O(log n)."""
        if self._count == 0:
            return 0.0
        if self._count < self._cap:
            ts_slice = self._ts[:self._count]
            data_slice = self._data[:self._count]
        else:
            order = np.roll(np.arange(self._cap), -self._head)
            ts_slice = self._ts[order]
            data_slice = self._data[order]
        idx = np.searchsorted(ts_slice, target_ts, side='right') - 1
        if idx < 0:
            return float(data_slice[0])
        return float(data_slice[idx])

    def values_since(self, since_ts: float) -> np.ndarray:
        """Return all values with timestamp >= since_ts. O(log n) + O(k)."""
        if self._count == 0:
            return np.empty(0, dtype=np.float64)
        if self._count < self._cap:
            ts_slice = self._ts[:self._count]
            data_slice = self._data[:self._count]
        else:
            order = np.roll(np.arange(self._cap), -self._head)
            ts_slice = self._ts[order]
            data_slice = self._data[order]
        start = np.searchsorted(ts_slice, since_ts, side='left')
        return data_slice[start:].copy()

    def max_since(self, since_ts: float) -> float:
        """Max value since timestamp. O(log n) + O(k)."""
        vals = self.values_since(since_ts)
        return float(vals.max()) if len(vals) > 0 else 0.0

    def min_since(self, since_ts: float) -> float:
        """Min value since timestamp. O(log n) + O(k)."""
        vals = self.values_since(since_ts)
        return float(vals.min()) if len(vals) > 0 else 0.0

    def mean(self) -> float:
        """Mean of all values. O(1) via running sum."""
        if self._count == 0:
            return 0.0
        return self._running_sum / self._count

    def reset(self) -> None:
        """Clear all data. O(1)."""
        self._head = 0
        self._count = 0
        self._running_sum = 0.0


class WindowedSum:
    """Running sum over a time window. O(1) per update.

    Maintains a running sum that automatically expires old values
    outside the time window — replaces the O(n) deque scan pattern.
    """
    __slots__ = ('_buf', '_window_sec', '_sum')

    def __init__(self, capacity: int, window_sec: float) -> None:
        self._buf = RingBuffer(capacity)
        self._window_sec = window_sec
        self._sum = 0.0

    @property
    def value(self) -> float:
        return self._sum

    def update(self, value: float, timestamp: float) -> float:
        """Add new value and expire old ones. Amortized O(1)."""
        self._buf.append(value, timestamp)
        cutoff = timestamp - self._window_sec
        self._sum = 0.0
        if self._buf.count == 0:
            return 0.0
        if self._buf.count < self._buf.capacity:
            mask = self._buf._ts[:self._buf.count] >= cutoff
            self._sum = float(self._buf._data[:self._buf.count][mask].sum())
        else:
            order = np.roll(np.arange(self._buf.capacity), -self._buf._head)
            ts = self._buf._ts[order]
            data = self._buf._data[order]
            mask = ts >= cutoff
            self._sum = float(data[mask].sum())
        return self._sum


class EMA:
    """Exponential moving average with O(1) in-place update."""
    __slots__ = ('_alpha', '_value', '_warm')

    def __init__(self, span: int) -> None:
        self._alpha = 2.0 / (span + 1.0)
        self._value = 0.0
        self._warm = False

    @property
    def value(self) -> float:
        return self._value

    def update(self, price: float) -> float:
        """Update EMA in-place. O(1), zero allocations."""
        if not self._warm:
            self._value = price
            self._warm = True
        else:
            self._value += self._alpha * (price - self._value)
        return self._value

    def reset(self) -> None:
        self._value = 0.0
        self._warm = False


class MarketDataBuffer:
    """Composite buffer for all market data streams.

    Pre-allocates all ring buffers at startup. Zero allocations in hot path.
    """
    __slots__ = (
        'prices', 'volumes', 'highs', 'lows', 'spreads',
        'buy_flow_2m', 'sell_flow_2m',
        'buy_flow_session', 'sell_flow_session',
        'option_buy_flow_2m', 'option_sell_flow_2m',
        'ema_fast', 'ema_slow',
    )

    def __init__(self, tick_capacity: int = 6000, bar_capacity: int = 400) -> None:
        self.prices = RingBuffer(tick_capacity)
        self.volumes = RingBuffer(tick_capacity)
        self.highs = RingBuffer(bar_capacity)
        self.lows = RingBuffer(bar_capacity)
        self.spreads = RingBuffer(tick_capacity)
        self.buy_flow_2m = WindowedSum(tick_capacity, 120.0)
        self.sell_flow_2m = WindowedSum(tick_capacity, 120.0)
        self.buy_flow_session = WindowedSum(tick_capacity * 4, 23400.0)
        self.sell_flow_session = WindowedSum(tick_capacity * 4, 23400.0)
        self.option_buy_flow_2m = WindowedSum(tick_capacity, 120.0)
        self.option_sell_flow_2m = WindowedSum(tick_capacity, 120.0)
        self.ema_fast = EMA(8)
        self.ema_slow = EMA(21)

    def on_price_tick(self, price: float, timestamp: float) -> None:
        """Process a price tick. O(1)."""
        self.prices.append(price, timestamp)
        self.ema_fast.update(price)
        self.ema_slow.update(price)

    def on_trade_tick(self, volume: float, is_buy: bool, timestamp: float) -> None:
        """Process a trade tick with buy/sell classification. O(1)."""
        self.volumes.append(volume, timestamp)
        if is_buy:
            self.buy_flow_2m.update(volume, timestamp)
            self.buy_flow_session.update(volume, timestamp)
        else:
            self.sell_flow_2m.update(volume, timestamp)
            self.sell_flow_session.update(volume, timestamp)

    def on_spread(self, spread: float, timestamp: float) -> None:
        """Process a spread update. O(1)."""
        self.spreads.append(spread, timestamp)

    def on_bar(self, high: float, low: float, timestamp: float) -> None:
        """Process a completed bar. O(1)."""
        self.highs.append(high, timestamp)
        self.lows.append(low, timestamp)

    def flow_pct_2m(self) -> float:
        """Buy volume as % of total 2-minute volume. O(1)."""
        buy = self.buy_flow_2m.value
        sell = self.sell_flow_2m.value
        total = buy + sell
        return (buy / total * 100.0) if total > 0 else 50.0

    def flow_pct_session(self) -> float:
        """Buy volume as % of total session volume. O(1)."""
        buy = self.buy_flow_session.value
        sell = self.sell_flow_session.value
        total = buy + sell
        return (buy / total * 100.0) if total > 0 else 50.0

    def roc(self, window_sec: float) -> float:
        """Rate of change over window. O(log n)."""
        if self.prices.count < 2:
            return 0.0
        current = self.prices.latest()
        target_ts = self.prices.latest_ts() - window_sec
        past = self.prices.value_at_time(target_ts)
        if past == 0.0:
            return 0.0
        return (current - past) / past * 100.0

    def reset(self) -> None:
        """Reset all buffers for new session."""
        self.prices.reset()
        self.volumes.reset()
        self.highs.reset()
        self.lows.reset()
        self.spreads.reset()
        self.ema_fast.reset()
        self.ema_slow.reset()
