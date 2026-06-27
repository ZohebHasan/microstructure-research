"""Order Flow Imbalance (OFI) calculator — Cont/Kukanov/Stoikov 2014.

OFI quantifies *net buying vs selling pressure* at the top of book from
L1 quote updates. It is one of the most predictive microstructure features
in the literature; consistently shown to forecast 5-60s price moves with
non-trivial R² on liquid US equities.

Formal definition (per quote update at time t):

  e_t^bid =
       Q_b(t)             if P_b(t) >  P_b(t-1)   # bid stepped up → bullish
       Q_b(t) - Q_b(t-1)  if P_b(t) == P_b(t-1)   # depth at bid changed
      -Q_b(t-1)           if P_b(t) <  P_b(t-1)   # bid stepped down → bearish

  e_t^ask =
      -Q_a(t-1)             if P_a(t) >  P_a(t-1)   # ask lifted/cancelled → bullish
      -(Q_a(t) - Q_a(t-1))  if P_a(t) == P_a(t-1)   # depth at ask changed
      -Q_a(t)               if P_a(t) <  P_a(t-1)   # ask hit → bearish

  OFI_event_t = e_t^bid + e_t^ask     # signed, in shares

Positive OFI = net bullish pressure; negative = net bearish.

Usage:
    calc = OFICalculator(windows_seconds=(5, 15, 30, 60))
    # in L2 callback:
    calc.on_snapshot(snap)
    # at decision time:
    features = calc.features(now_epoch_seconds)
    # → {'ofi_5s': ..., 'ofi_15s': ..., 'ofi_30s': ..., 'ofi_60s': ...,
    #    'ofi_zscore_30s': ..., 'event_count': ..., 'last_update': ...}

The calculator is thread-safe for single-producer / single-consumer use
(one L2 stream writes via `on_snapshot`, the decision loop reads via
`features`). No locks needed because writes only append and reads are
snapshot-style (worst case is a stale-by-one-event read; harmless).
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Optional


@dataclass
class _QuoteState:
    """Last-known top-of-book; used to compute the next OFI event."""
    bid_price: float = 0.0
    bid_size: int = 0
    ask_price: float = 0.0
    ask_size: int = 0
    timestamp: float = 0.0
    initialized: bool = False


class OFICalculator:
    """Rolling Cont/Kukanov OFI over multiple windows.

    Parameters
    ----------
    windows_seconds
        Rolling window sizes (in seconds) over which to sum the per-event
        OFI deltas. The longest window also bounds the internal deque size.
    zscore_history_seconds
        How far back to keep individual OFI samples for computing the
        z-score of the configured *reference* window (default 30s).
        300s ≈ 5 min of history → reasonable trailing baseline.
    zscore_reference_window
        Which window's z-score to report (must be present in
        ``windows_seconds``). Defaults to 30s.
    """

    def __init__(
        self,
        windows_seconds: tuple[int, ...] = (5, 15, 30, 60),
        zscore_history_seconds: int = 300,
        zscore_reference_window: int = 30,
    ):
        if not windows_seconds:
            raise ValueError("windows_seconds must be non-empty")
        if zscore_reference_window not in windows_seconds:
            raise ValueError(
                f"zscore_reference_window={zscore_reference_window} not in "
                f"windows_seconds={windows_seconds}"
            )

        self.windows = tuple(sorted(windows_seconds))
        self.max_window = self.windows[-1]
        self.zscore_history_seconds = zscore_history_seconds
        self.zscore_reference_window = zscore_reference_window

        # per-event log: (timestamp, ofi_event). Bounded by max_window
        # plus a safety margin so we never drop events that are still
        # within the longest window.
        self._events: deque[tuple[float, float]] = deque()

        # last quote state — for computing the NEXT event
        self._last = _QuoteState()

        # rolling history of (timestamp, ofi_at_reference_window) for z-score
        # sampled at each `features()` call. Bounded by zscore_history_seconds.
        self._zscore_samples: deque[tuple[float, float]] = deque()

    # ─────────────────────────────────────────────────────────────────
    def on_snapshot(self, snap: dict) -> None:
        """Ingest one L2 book snapshot. Expects the dict shape emitted by
        ``L2Stream._l2_callbacks`` (see ``OrderBook.snapshot()`` in
        ``project003/data/book.py``).

        Required keys: ``best_bid``, ``best_bid_size``, ``best_ask``,
        ``best_ask_size``, ``last_update`` (epoch-seconds float).
        Missing/zero quotes are skipped silently (one-sided book or stale).
        """
        bp = float(snap.get("best_bid") or 0.0)
        bs = int(snap.get("best_bid_size") or 0)
        ap = float(snap.get("best_ask") or 0.0)
        asz = int(snap.get("best_ask_size") or 0)
        ts = float(snap.get("last_update") or 0.0)

        if bp <= 0 or ap <= 0 or bs <= 0 or asz <= 0 or ts <= 0:
            return  # one-sided or zero book — skip

        if not self._last.initialized:
            self._last = _QuoteState(
                bid_price=bp, bid_size=bs, ask_price=ap, ask_size=asz,
                timestamp=ts, initialized=True,
            )
            return

        # ── Compute the OFI event from change in top-of-book ──
        e_bid = self._bid_event(bp, bs, self._last.bid_price, self._last.bid_size)
        e_ask = self._ask_event(ap, asz, self._last.ask_price, self._last.ask_size)
        ofi_event = e_bid + e_ask

        if ofi_event != 0:
            self._events.append((ts, float(ofi_event)))
            # trim anything older than the longest window
            cutoff = ts - self.max_window
            while self._events and self._events[0][0] < cutoff:
                self._events.popleft()

        # update last state
        self._last.bid_price = bp
        self._last.bid_size = bs
        self._last.ask_price = ap
        self._last.ask_size = asz
        self._last.timestamp = ts

    # ─────────────────────────────────────────────────────────────────
    @staticmethod
    def _bid_event(p_new: float, q_new: int, p_old: float, q_old: int) -> float:
        if p_new > p_old:
            return float(q_new)
        if p_new < p_old:
            return float(-q_old)
        # price unchanged: depth change
        return float(q_new - q_old)

    @staticmethod
    def _ask_event(p_new: float, q_new: int, p_old: float, q_old: int) -> float:
        if p_new > p_old:
            return float(-q_old)
        if p_new < p_old:
            return float(-q_new)
        return float(-(q_new - q_old))

    # ─────────────────────────────────────────────────────────────────
    def features(self, now_epoch_seconds: Optional[float] = None) -> dict:
        """Return the current rolling-window OFI features.

        Parameters
        ----------
        now_epoch_seconds
            "Now" timestamp for windowing. If None, uses the last event's
            timestamp (live mode). Pass an explicit value in backtests.
        """
        if not self._events:
            return self._empty_features(now_epoch_seconds)

        now = now_epoch_seconds if now_epoch_seconds is not None else self._events[-1][0]

        out: dict = {}
        for w in self.windows:
            cutoff = now - w
            total = 0.0
            for ts, ev in reversed(self._events):
                if ts < cutoff:
                    break
                total += ev
            out[f"ofi_{w}s"] = total

        # ── z-score against trailing history of the reference window ──
        ref_key = f"ofi_{self.zscore_reference_window}s"
        ref_val = out[ref_key]
        self._zscore_samples.append((now, ref_val))
        cutoff_z = now - self.zscore_history_seconds
        while self._zscore_samples and self._zscore_samples[0][0] < cutoff_z:
            self._zscore_samples.popleft()

        if len(self._zscore_samples) >= 10:
            vals = [v for _, v in self._zscore_samples]
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            std = math.sqrt(var) if var > 0 else 0.0
            out[f"ofi_zscore_{self.zscore_reference_window}s"] = (
                (ref_val - mean) / std if std > 0 else 0.0
            )
        else:
            out[f"ofi_zscore_{self.zscore_reference_window}s"] = 0.0

        out["event_count"] = len(self._events)
        out["last_update"] = self._events[-1][0]
        return out

    def _empty_features(self, now: Optional[float]) -> dict:
        out: dict = {f"ofi_{w}s": 0.0 for w in self.windows}
        out[f"ofi_zscore_{self.zscore_reference_window}s"] = 0.0
        out["event_count"] = 0
        out["last_update"] = now or 0.0
        return out

    # ─────────────────────────────────────────────────────────────────
    def reset(self) -> None:
        """Clear all state. Use between trading sessions."""
        self._events.clear()
        self._zscore_samples.clear()
        self._last = _QuoteState()
