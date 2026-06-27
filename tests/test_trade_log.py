import unittest

from project003.lifecycle.trade_sessions import (
    _build_trade_session_detail,
    _build_trade_session_summary,
)


class TradeLogTests(unittest.TestCase):
    def _record(self):
        return {
            "trade_id": "trade_123",
            "status": "closed",
            "created_at": "2026-03-29T13:30:00Z",
            "closed_at": "2026-03-29T13:45:00Z",
            "direction": "long",
            "option_symbol": "TSLA260330C00362500",
            "entry": {
                "started_at": "2026-03-29T13:30:00Z",
                "fills": [
                    {
                        "timestamp": "2026-03-29T13:30:05Z",
                        "broker": "alpaca",
                        "qty": 4,
                        "price": 4.0,
                        "phase": "filled",
                    }
                ],
            },
            "engine": {
                "tranches": [
                    {"name": "A", "contracts": 2, "pct_of_position": 65.0},
                    {"name": "B", "contracts": 1, "pct_of_position": 20.0},
                    {"name": "C", "contracts": 1, "pct_of_position": 15.0},
                ]
            },
            "signals": [
                {
                    "type": "tranche_signal",
                    "timestamp": "2026-03-29T13:34:00Z",
                    "tranche": "A",
                    "reason": "sell_strength_fade",
                    "snapshot": {
                        "pnl_pct": 24.0,
                        "max_pnl_pct": 31.0,
                        "regime": "TREND",
                        "trade_state": "IMPULSE",
                        "flow_pct": 61.0,
                        "flow_pct_today": 58.0,
                        "session_volume_ratio": 1.22,
                    },
                },
                {
                    "type": "shadow_v2_decision",
                    "timestamp": "2026-03-29T13:35:00Z",
                    "payload": {
                        "pnl_pct": 29.0,
                        "max_pnl_pct": 34.0,
                        "regime": "TREND",
                        "trade_state": "DIGESTION",
                    },
                },
                {
                    "type": "shadow_v2_decision",
                    "timestamp": "2026-03-29T13:36:00Z",
                    "payload": {
                        "pnl_pct": 16.0,
                        "max_pnl_pct": 34.0,
                        "regime": "WEAKENING",
                        "trade_state": "FAILURE",
                    },
                },
            ],
            "exits": {
                "fills": [
                    {
                        "timestamp": "2026-03-29T13:34:15Z",
                        "tranche": "A",
                        "reason": "sell_strength_fade",
                        "broker": "alpaca",
                        "success": True,
                        "qty": 2,
                        "price": 4.88,
                        "phase": "filled",
                    }
                ],
                "by_tranche": {
                    "A": {
                        "reason": "sell_strength_fade",
                        "completed_at": "2026-03-29T13:34:15Z",
                        "remaining_contracts": {"alpaca": 2},
                        "signals": [
                            {
                                "timestamp": "2026-03-29T13:34:00Z",
                                "reason": "sell_strength_fade",
                                "snapshot": {
                                    "pnl_pct": 24.0,
                                    "max_pnl_pct": 31.0,
                                    "regime": "TREND",
                                    "trade_state": "IMPULSE",
                                    "flow_pct": 61.0,
                                    "flow_pct_today": 58.0,
                                    "session_volume_ratio": 1.22,
                                },
                            }
                        ],
                        "fills": [
                            {
                                "timestamp": "2026-03-29T13:34:15Z",
                                "broker": "alpaca",
                                "success": True,
                                "qty": 2,
                                "price": 4.88,
                                "phase": "filled",
                            }
                        ],
                    }
                },
            },
            "summary": {
                "entry_contracts": 4,
                "exit_contracts": 2,
                "avg_entry_price": 4.0,
                "avg_exit_price": 4.88,
                "realized_pnl_dollar": 176.0,
                "realized_pnl_pct": 22.0,
                "close_type": "partial",
                "close_reason": "sell_strength_fade",
            },
        }

    def test_session_summary_basics(self):
        summary = _build_trade_session_summary(self._record(), active=False)
        self.assertEqual(summary["trade_id"], "trade_123")
        self.assertEqual(summary["entry_contracts"], 4)
        self.assertEqual(summary["exit_contracts"], 2)
        self.assertAlmostEqual(summary["realized_pnl_dollar"], 176.0)
        self.assertAlmostEqual(summary["duration_s"], 900.0)

    def test_tranche_follow_through_is_derived(self):
        detail = _build_trade_session_detail(self._record(), active=False)
        tranche_a = next(item for item in detail["tranches"] if item["name"] == "A")
        self.assertEqual(tranche_a["trigger_reason"], "sell_strength_fade")
        self.assertEqual(tranche_a["filled_qty"], 2)
        self.assertAlmostEqual(tranche_a["avg_exit_price"], 4.88)
        self.assertEqual(tranche_a["post_trigger_move"]["best_pnl_pct"], 29.0)
        self.assertEqual(tranche_a["post_trigger_move"]["worst_pnl_pct"], 16.0)
        self.assertEqual(tranche_a["post_trigger_move"]["upside_after_pct"], 5.0)
        self.assertEqual(tranche_a["post_trigger_move"]["drawdown_after_pct"], -8.0)
        timeline_kinds = [item["kind"] for item in detail["timeline"]]
        self.assertIn("entry_fill", timeline_kinds)
        self.assertIn("tranche_signal", timeline_kinds)
        self.assertIn("exit_fill", timeline_kinds)
        self.assertIn("session_closed", timeline_kinds)
        self.assertNotIn("shadow_v2_decision", timeline_kinds)


if __name__ == "__main__":
    unittest.main()
