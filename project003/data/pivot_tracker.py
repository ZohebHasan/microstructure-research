"""Floor-trader pivot point tracker.

Classical pivot points (Person 1986 / Camarilla 1989):

  Pivot = (H + L + C) / 3
  R1 = 2*Pivot - L     S1 = 2*Pivot - H
  R2 = Pivot + (H - L) S2 = Pivot - (H - L)
  R3 = H + 2*(Pivot-L) S3 = L - 2*(H-Pivot)

Inputs are *previous-session* H/L/C. Outputs are intraday levels. Price
reverting from R2/R3 or bouncing off S2/S3 is a classic floor-trader
setup (m011-116).
"""
from __future__ import annotations

from typing import Optional


class PivotTracker:
    def __init__(self):
        self._pivot: Optional[float] = None
        self._r1: Optional[float] = None
        self._r2: Optional[float] = None
        self._r3: Optional[float] = None
        self._s1: Optional[float] = None
        self._s2: Optional[float] = None
        self._s3: Optional[float] = None
        self._prev_h: Optional[float] = None
        self._prev_l: Optional[float] = None
        self._prev_c: Optional[float] = None

    def set_previous_session(self, prev_high: float, prev_low: float,
                             prev_close: float) -> None:
        if prev_high <= 0 or prev_low <= 0 or prev_close <= 0:
            return
        if prev_high < prev_low:
            return
        h, l, c = prev_high, prev_low, prev_close
        p = (h + l + c) / 3.0
        self._pivot = p
        self._r1 = 2 * p - l
        self._s1 = 2 * p - h
        self._r2 = p + (h - l)
        self._s2 = p - (h - l)
        self._r3 = h + 2 * (p - l)
        self._s3 = l - 2 * (h - p)
        self._prev_h, self._prev_l, self._prev_c = h, l, c

    def features(self) -> dict:
        if self._pivot is None:
            return {"pivot": 0.0, "r1": 0.0, "r2": 0.0, "r3": 0.0,
                    "s1": 0.0, "s2": 0.0, "s3": 0.0}
        return {"pivot": self._pivot,
                "r1": self._r1, "r2": self._r2, "r3": self._r3,
                "s1": self._s1, "s2": self._s2, "s3": self._s3}
