import datetime as dt
import unittest

from tools.option_research_utils import candidate_strikes, find_best_option_symbol


class OptionResearchUtilsTests(unittest.TestCase):
    def test_candidate_strikes_prioritizes_directional_offsets(self):
        long_strikes = candidate_strikes(
            underlying="TSLA",
            reference_price=251.0,
            direction="long",
            max_offsets=2,
        )
        short_strikes = candidate_strikes(
            underlying="TSLA",
            reference_price=251.0,
            direction="short",
            max_offsets=2,
        )
        self.assertGreaterEqual(long_strikes[1], long_strikes[0])
        self.assertLessEqual(short_strikes[1], short_strikes[0])

    def test_find_best_option_symbol_probes_until_coverage(self):
        class Bar:
            def __init__(self, ts):
                self.timestamp = ts

        trade_date = dt.date(2026, 1, 5)
        ts0 = dt.datetime(2026, 1, 5, 9, 30)
        ts1 = dt.datetime(2026, 1, 5, 9, 31)
        ts2 = dt.datetime(2026, 1, 5, 9, 32)
        ts3 = dt.datetime(2026, 1, 5, 9, 33)
        ts4 = dt.datetime(2026, 1, 5, 9, 34)
        stock_bars = [Bar(ts0), Bar(ts1), Bar(ts2), Bar(ts3), Bar(ts4)]
        wanted = {"SPY260105C00590000": [Bar(ts0), Bar(ts1), Bar(ts2), Bar(ts3), Bar(ts4)]}

        def fake_fetch(symbol: str, date_value: dt.date):
            return wanted.get(symbol, [])

        symbol, bars, exp = find_best_option_symbol(
            underlying="SPY",
            underlying_price=590.0,
            trade_date=trade_date,
            direction="long",
            stock_bars=stock_bars,
            fetch_option_bars=fake_fetch,
            entry_bar_idx=1,
            max_expiry_day_offset=0,
        )
        self.assertEqual(symbol, "SPY260105C00590000")
        self.assertEqual(len(bars), 5)
        self.assertEqual(exp, trade_date)


if __name__ == "__main__":
    unittest.main()
