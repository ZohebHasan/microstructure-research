"""Cascade exit tracker for model002 (`cascade_30_80` config).

Fed option-premium % returns each tick (post-cost), emits an exit
reason when a rule fires. Mirrors `tools/m002v2_backtest.exit_cascade`
line-for-line so live behaviour matches the OOS backtest within the
cost-model's accuracy.

Cascade rules (in priority order):
  1. `time_out` — `CASCADE_TIME_OUT_MIN` elapsed
  2. `stop` — `opt_pct <= CASCADE_STOP_PCT`
  3. `target2` — `opt_pct >= CASCADE_TARGET2_PCT` → close
  4. `target1` — `opt_pct >= CASCADE_TARGET1_PCT` → arms trail
  5. `trail` — armed AND `opt_pct <= peak - CASCADE_TRAIL_PCT`

The caller (scheduler) does the actual broker SELL; this class only
decides "should we exit now and why?".
"""
from __future__ import annotations

from typing import Optional

from project003.models.series_00.model002.constants import (
    CASCADE_STOP_PCT,
    CASCADE_TARGET1_PCT,
    CASCADE_TARGET2_PCT,
    CASCADE_TIME_OUT_MIN,
    CASCADE_TRAIL_PCT,
)


class Model002CascadeExit:
    """Stateful per-trade cascade tracker."""

    def __init__(self, entry_premium: float, entry_epoch: float,
                 direction: str):
        self._entry_premium = float(entry_premium)
        self._entry_epoch = float(entry_epoch)
        self._direction = direction
        self._target1_armed = False
        self._peak_opt_pct = 0.0
        self._closed = False
        self._last_reason: Optional[str] = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_reason(self) -> Optional[str]:
        return self._last_reason

    def on_tick(self, option_mid: float,
                now_epoch: float) -> Optional[dict]:
        """Returns a dict with `exit_reason` if cascade triggers, else
        None. The dict includes the current `opt_pct` so the caller can
        record it."""
        if self._closed:
            return None
        if self._entry_premium <= 0 or option_mid <= 0:
            return None
        elapsed_min = (now_epoch - self._entry_epoch) / 60.0
        opt_pct = (option_mid - self._entry_premium) / self._entry_premium * 100.0
        # Time-out hard floor — regardless of any other state.
        if elapsed_min >= CASCADE_TIME_OUT_MIN:
            return self._fire("time_out", opt_pct, option_mid)
        # Catastrophic stop.
        if opt_pct <= CASCADE_STOP_PCT:
            return self._fire("stop", opt_pct, option_mid)
        # Target #2 — close completely.
        if opt_pct >= CASCADE_TARGET2_PCT:
            return self._fire("target2", opt_pct, option_mid)
        # Target #1 — arm trail.
        if opt_pct >= CASCADE_TARGET1_PCT:
            self._target1_armed = True
        # Track peak for trail computation.
        if opt_pct > self._peak_opt_pct:
            self._peak_opt_pct = opt_pct
        # Trail (only active post-target1).
        if (self._target1_armed
                and opt_pct <= self._peak_opt_pct - CASCADE_TRAIL_PCT):
            return self._fire("trail", opt_pct, option_mid)
        return None

    def _fire(self, reason: str, opt_pct: float, mid: float) -> dict:
        """Emit an exit-trigger dict. Does NOT mark the cascade closed —
        only `mark_actually_closed()` does that, and it should only be
        called once the broker exit has been verified against IBKR.

        The 2026-05-13 incident: `_fire` used to set `_closed = True`
        immediately, so when the broker SELL was silently rejected
        (Error 202 from missing openClose), the cascade went silent
        on subsequent ticks even though the position was still open.
        Now the cascade keeps firing until the exit is verified."""
        self._last_reason = reason
        return {
            "exit_reason": reason,
            "opt_pct": float(opt_pct),
            "exit_mid": float(mid),
            "peak_opt_pct": float(self._peak_opt_pct),
            "target1_armed": self._target1_armed,
        }

    def mark_actually_closed(self) -> None:
        """Called by the scheduler ONLY after the broker exit has been
        verified via `services.reconcile.verify_exit_closed.ok == True`.
        Until this is called, `on_tick` continues to fire exit triggers
        on every tick so a failed exit gets retried."""
        self._closed = True

    def force_close(self, reason: str,
                    option_mid: float) -> Optional[dict]:
        """External force-close (e.g. EOD wall-clock trigger). Marks
        the cascade closed and returns the same shape as `on_tick`'s
        triggers so `_handle_exit` can consume it identically."""
        if self._closed:
            return None
        if option_mid <= 0 or self._entry_premium <= 0:
            return None
        opt_pct = (option_mid - self._entry_premium) / self._entry_premium * 100.0
        return self._fire(reason, opt_pct, option_mid)
