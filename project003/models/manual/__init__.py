"""Manual trading desk — operator-only StrategyModel subclass.

No auto-signals, no cascade exits. The operator opens positions via
`force_entry` from the manual UI and closes them via `force_exit` or
the EOD watchdog. All other infrastructure (allocator, position
registry, trade_logger, paper/cash gateway swap, EOD watchdog) is
inherited from StrategyModel.
"""
from __future__ import annotations

from typing import Optional

from project003.models.base import StrategyModel


class ManualModel(StrategyModel):
    """Operator-driven manual desk. No auto-trading ever."""

    owner = "manual"
    owner_short = "mn"
    max_daily_entries = 0          # 0 = unlimited (operator-driven)
    force_exit_min = 390.0         # EOD force close at 16:00 ET

    def __init__(self):
        super().__init__()
        # Manual desk is ALWAYS in test_mode — auto-signals would be a
        # contradiction. The operator drives every entry via force_entry.
        self._test_mode = True

    # ── Required abstract methods ───────────────────────────────────

    def _load_weights(self) -> bool:
        # No weights — operator-only.
        return True

    def _register_owner(self) -> None:
        from project003.allocator import get_capital_allocator
        allocator = get_capital_allocator()
        allocator.initialize(paper_mode=self._paper_mode)
        allocator.register_owner(
            self.owner,
            want_pct=1.0,
            min_pct=0.0,
            expected_daily_entries=1,
            contracts_cap=999,        # high cap — operator decides per-trade
            min_contracts_floor=1,
            force=True,
        )

    def _arm_strategy(self, signal, direction, result, ctx):
        return None

    def _strategy_on_stock_tick(self, price, bid, ask, ts_epoch):
        return None

    def _strategy_on_book_update(self, bid_levels, ask_levels, ts_epoch):
        return None

    def _strategy_on_trade(self, size, signed, ts_epoch):
        return None

    def _strategy_on_option_tick(self, osi, bid, ask) -> Optional[dict]:
        # No cascade — operator force-closes manually.
        return None

    def _strategy_force_close(self, option_mid) -> Optional[dict]:
        # EOD watchdog uses this to force-close at end of day.
        return {
            "exit_reason": "eod_force_close",
            "exit_price": float(option_mid),
        }

    def _rearm_strategy_on_recovery(self, row):
        return None

    def _mark_closed(self):
        return None

    def _on_exit_confirmed(self, exit_result, result, bid, ask, exit_pct):
        return None

    def _start_main_loop(self):
        # No background loop — operator drives entries.
        return None

    def _stop_main_loop(self):
        return None

    def _on_started(self):
        print(f"[MANUAL] scheduler ready (operator-only, "
              f"paper={self._paper_mode})")

    def _status_extra(self) -> dict:
        """Add live option quote + computed P&L to the status snapshot."""
        if not self.position_active or not self._active_osi:
            return {}
        try:
            from project003.data import market_stream
            with market_stream._option_quotes_lock:
                q = market_stream._option_quotes.get(self._active_osi, {}) or {}
        except Exception:
            q = {}
        bid = float(q.get("bid", 0) or 0)
        ask = float(q.get("ask", 0) or 0)
        mid = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
        entry = float(self._entry_price)
        pnl_pct = ((mid - entry) / entry * 100.0) if entry > 0 else 0.0
        return {
            "current_bid": bid,
            "current_ask": ask,
            "current_mid": mid,
            "current_price": mid,
            "pnl_pct": pnl_pct,
        }


_scheduler_instance: Optional[ManualModel] = None


def get_scheduler() -> ManualModel:
    """Singleton accessor."""
    global _scheduler_instance
    if _scheduler_instance is None:
        _scheduler_instance = ManualModel()
    return _scheduler_instance
