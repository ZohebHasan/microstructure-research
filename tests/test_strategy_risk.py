import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from project003.broker import strategy


class StrategyRiskTests(unittest.TestCase):
    def setUp(self):
        from project003 import state_paths
        self._state_paths = state_paths
        self._orig_resolver = state_paths.strategy_state
        self._orig_cache = strategy._state_cache
        self._orig_cache_mode = strategy._state_cache_mode
        self._orig_cache_time = strategy._state_cache_time
        self.tmpdir = tempfile.TemporaryDirectory()
        self._state_path = Path(self.tmpdir.name) / "strategy_state.json"
        state_paths.strategy_state = lambda: self._state_path
        strategy._state_cache = None
        strategy._state_cache_mode = None
        strategy._state_cache_time = 0.0

    def tearDown(self):
        self._state_paths.strategy_state = self._orig_resolver
        strategy._state_cache = self._orig_cache
        strategy._state_cache_mode = self._orig_cache_mode
        strategy._state_cache_time = self._orig_cache_time
        self.tmpdir.cleanup()

    def test_trading_window_closes_at_1115(self):
        after_close = datetime.datetime(2026, 3, 31, 11, 16, tzinfo=strategy.ET)
        with patch("project003.broker.strategy.now_et", return_value=after_close):
            self.assertFalse(strategy.in_trading_window())

    def test_daily_loss_lock_blocks_new_trade(self):
        strategy.record_trade_result(-450.0)
        status = strategy.get_risk_status()

        self.assertTrue(status["daily_locked"])
        self.assertIn("Daily loss limit hit", status["daily_lock_reason"])
        self.assertFalse(strategy.can_trade_today())

        broker = strategy.get_broker_availability(use_broker=True)
        self.assertFalse(broker["can_trade"])
        self.assertTrue(broker["daily_locked"])
        self.assertIn("Daily loss limit hit", broker["reason"])

    def test_new_day_resets_window_override_and_daily_lock(self):
        yesterday = (datetime.datetime.now(strategy.ET) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        stale_state = {
            "state_date": yesterday,
            "trades_today": 1,
            "last_trade_date": yesterday,
            "alpaca_day_trades": [],
            "window_override": True,
            "daily_realized_pnl": -800.0,
            "losing_trades_today": 2,
            "daily_locked": True,
            "daily_lock_reason": "stale lock",
        }
        self._state_path.write_text(json.dumps(stale_state), encoding="utf-8")
        strategy._state_cache = None
        strategy._state_cache_mode = None
        strategy._state_cache_time = 0.0

        loaded = strategy._load_state()
        self.assertFalse(loaded["window_override"])
        self.assertFalse(loaded["daily_locked"])
        self.assertEqual(loaded["daily_realized_pnl"], 0.0)
        self.assertTrue(strategy.can_trade_today())


if __name__ == "__main__":
    unittest.main()
