"""Deep tests for the accounting system.

Tests:
  1. Database creation and schema
  2. Trade recording (manual + algo, paper + live)
  3. Event recording (all event types)
  4. P&L summary per department
  5. Paper capital tracking with compounding
  6. Daily P&L aggregation
  7. Trade detail retrieval with events
  8. PDT day trade counter
  9. TradeRecorder full lifecycle
  10. Concurrent writes
  11. Edge cases (empty DB, duplicate trade_id, zero P&L)
  12. API endpoint smoke test
"""
import json
import os
import sqlite3
import threading
import time
import pytest
from pathlib import Path

from project003.broker.accounting import AccountingDB, TradeRecorder, get_db


@pytest.fixture
def db(tmp_path):
    """Fresh accounting DB for each test."""
    return AccountingDB(tmp_path / "test_accounting.db")


# ═══════════════════════════════════════════════════════════════
# 1. DATABASE SCHEMA
# ═══════════════════════════════════════════════════════════════

class TestSchema:

    def test_tables_exist(self, db):
        conn = db._get_conn()
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()]
        assert "trades" in tables
        assert "trade_events" in tables

    def test_indexes_exist(self, db):
        conn = db._get_conn()
        indexes = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ).fetchall()]
        assert "idx_trades_dept" in indexes
        assert "idx_trades_time" in indexes
        assert "idx_events_trade" in indexes

    def test_wal_mode(self, db):
        conn = db._get_conn()
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal"


# ═══════════════════════════════════════════════════════════════
# 2. TRADE RECORDING
# ═══════════════════════════════════════════════════════════════

class TestTradeRecording:

    def test_record_manual_trade(self, db):
        db.record_trade(
            trade_id="manual-001", department="manual", direction="long",
            option_symbol="TSLA260405C00250000",
            entry_time="2026-04-05T10:30:00", entry_price=4.00, entry_contracts=8,
            exit_time="2026-04-05T11:00:00", exit_price=4.80, exit_reason="trailing_stop_A",
            pnl_dollar=320.0, pnl_pct=20.0, max_pnl_pct=25.0, min_pnl_pct=-3.0,
            paper_mode=False, status="closed",
        )
        trade = db.get_trade("manual-001")
        assert trade is not None
        assert trade["department"] == "manual"
        assert trade["pnl_dollar"] == 320.0
        assert trade["paper_mode"] == 0

    def test_record_algo_trade(self, db):
        db.record_trade(
            trade_id="algo-001", department="algo", direction="long",
            option_symbol="TSLA260405C00250000",
            entry_time="2026-04-05T10:30:00", entry_price=4.00, entry_contracts=5,
            exit_time="2026-04-05T11:15:00", exit_price=5.20, exit_reason="runner_trail",
            pnl_dollar=600.0, pnl_pct=30.0, max_pnl_pct=35.0, min_pnl_pct=-2.0,
            paper_mode=True, status="closed",
            day_prob=0.82, regime_at_entry="TREND", regime_score_at_entry=0.35,
        )
        trade = db.get_trade("algo-001")
        assert trade["department"] == "algo"
        assert trade["day_prob"] == 0.82
        assert trade["paper_mode"] == 1

    def test_record_paper_vs_live(self, db):
        db.record_trade(
            trade_id="paper-001", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=3.00, entry_contracts=5,
            pnl_dollar=100, paper_mode=True, status="closed",
        )
        db.record_trade(
            trade_id="live-001", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=3.00, entry_contracts=5,
            pnl_dollar=200, paper_mode=False, status="closed",
        )
        paper = db.get_trade("paper-001")
        live = db.get_trade("live-001")
        assert paper["paper_mode"] == 1
        assert live["paper_mode"] == 0

    def test_upsert_on_duplicate_trade_id(self, db):
        db.record_trade(
            trade_id="dup-001", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=3.00, entry_contracts=5, pnl_dollar=100, status="closed",
        )
        db.record_trade(
            trade_id="dup-001", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=3.00, entry_contracts=5, pnl_dollar=200, status="closed",
        )
        trade = db.get_trade("dup-001")
        assert trade["pnl_dollar"] == 200  # updated, not duplicated


# ═══════════════════════════════════════════════════════════════
# 3. EVENT RECORDING
# ═══════════════════════════════════════════════════════════════

class TestEventRecording:

    def test_record_all_event_types(self, db):
        db.record_event("t1", "market_snapshot", {"tsla_price": 255.0})
        db.record_event("t1", "entry_decision", {"try_price": 3.20})
        db.record_event("t1", "negotiation_step", {"step": 1, "phase": "fair_value"})
        db.record_event("t1", "entry_fill", {"filled_price": 3.22, "latency_ms": 85})
        db.record_event("t1", "tick_snapshot", {"pnl_pct": 5.0})
        db.record_event("t1", "exit_signal", {"tranche": "A", "reason": "trailing_stop"})
        db.record_event("t1", "exit_fill", {"filled_price": 4.10, "latency_ms": 42})

        events = db.get_trade_events("t1")
        assert len(events) == 7
        types = [e["event_type"] for e in events]
        assert "market_snapshot" in types
        assert "entry_fill" in types
        assert "exit_fill" in types

    def test_event_data_is_json(self, db):
        db.record_event("t2", "test", {"nested": {"key": [1, 2, 3]}})
        events = db.get_trade_events("t2")
        assert events[0]["data"]["nested"]["key"] == [1, 2, 3]

    def test_events_ordered_by_timestamp(self, db):
        for i in range(5):
            db.record_event("t3", f"event_{i}", {"order": i})
            time.sleep(0.01)
        events = db.get_trade_events("t3")
        orders = [e["data"]["order"] for e in events]
        assert orders == [0, 1, 2, 3, 4]


# ═══════════════════════════════════════════════════════════════
# 4. P&L SUMMARY
# ═══════════════════════════════════════════════════════════════

class TestPnLSummary:

    def _seed_trades(self, db):
        trades = [
            ("m1", "manual", 200, False),
            ("m2", "manual", -100, False),
            ("m3", "manual", 150, False),
            ("a1", "algo", 500, True),
            ("a2", "algo", -200, True),
            ("a3", "algo", 300, True),
            ("a4", "algo", 400, True),
        ]
        for tid, dept, pnl, paper in trades:
            db.record_trade(
                trade_id=tid, department=dept, direction="long",
                option_symbol="X", entry_time="2026-04-05T10:00:00",
                entry_price=4.00, entry_contracts=5,
                pnl_dollar=pnl, pnl_pct=pnl / 20,
                paper_mode=paper, status="closed",
            )

    def test_overall_summary(self, db):
        self._seed_trades(db)
        s = db.get_pnl_summary()
        assert s["total_trades"] == 7
        assert s["total_pnl"] == 1250.0
        assert s["wins"] == 5
        assert s["losses"] == 2

    def test_manual_summary(self, db):
        self._seed_trades(db)
        s = db.get_pnl_summary(department="manual")
        assert s["total_trades"] == 3
        assert s["total_pnl"] == 250.0
        assert s["wins"] == 2
        assert s["losses"] == 1

    def test_algo_summary(self, db):
        self._seed_trades(db)
        s = db.get_pnl_summary(department="algo")
        assert s["total_trades"] == 4
        assert s["total_pnl"] == 1000.0
        assert s["wins"] == 3
        assert s["losses"] == 1

    def test_profit_factor(self, db):
        self._seed_trades(db)
        s = db.get_pnl_summary(department="manual")
        # Wins: 200 + 150 = 350, Losses: 100
        assert s["profit_factor"] == 3.5

    def test_empty_summary(self, db):
        s = db.get_pnl_summary()
        assert s["total_trades"] == 0
        assert s["total_pnl"] == 0

    def test_win_rate(self, db):
        self._seed_trades(db)
        s = db.get_pnl_summary(department="algo")
        assert s["win_rate"] == 75.0  # 3/4


# ═══════════════════════════════════════════════════════════════
# 5. PAPER CAPITAL TRACKING
# ═══════════════════════════════════════════════════════════════

class TestPaperCapital:
    """Tests read PAPER_*_ALLOCATION from config so they don't break when
    the configured starting capital changes (e.g. testing-mode bumps it
    to $1M each)."""

    def _starting(self):
        from project003.config import (
            PAPER_STARTING_CAPITAL,
            PAPER_MANUAL_ALLOCATION,
            PAPER_ALGO_ALLOCATION,
        )
        return PAPER_STARTING_CAPITAL, PAPER_MANUAL_ALLOCATION, PAPER_ALGO_ALLOCATION

    def test_initial_capital(self, db):
        starting, manual_alloc, algo_alloc = self._starting()
        cap = db.get_paper_capital()
        assert cap["starting_capital"] == starting
        assert cap["paper"]["manual"]["allocation"] == manual_alloc
        assert cap["paper"]["algo"]["allocation"] == algo_alloc
        assert cap["paper"]["manual"]["vault"] == 0
        assert cap["paper"]["algo"]["vault"] == 0

    def test_full_compound_on_win(self, db):
        _, _, algo_alloc = self._starting()
        db.record_trade(
            trade_id="a1", department="algo", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=500, paper_mode=True, status="closed",
        )
        cap = db.get_paper_capital()
        assert cap["paper"]["algo"]["trading_capital"] == algo_alloc + 500
        assert cap["paper"]["algo"]["vault"] == 0  # vault disabled

    def test_loss_from_capital(self, db):
        _, manual_alloc, _ = self._starting()
        db.record_trade(
            trade_id="m1", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=3,
            pnl_dollar=-300, paper_mode=True, status="closed",
        )
        cap = db.get_paper_capital()
        assert cap["paper"]["manual"]["trading_capital"] == manual_alloc - 300

    def test_capital_cant_go_negative(self, db):
        # Use a loss massively bigger than any allocation.
        db.record_trade(
            trade_id="m1", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=10,
            pnl_dollar=-99_999_999.0, paper_mode=True, status="closed",
        )
        cap = db.get_paper_capital()
        assert cap["paper"]["manual"]["trading_capital"] == 0

    def test_live_trades_dont_affect_paper(self, db):
        _, _, algo_alloc = self._starting()
        db.record_trade(
            trade_id="live1", department="algo", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=1000, paper_mode=False, status="closed",
        )
        cap = db.get_paper_capital()
        assert cap["paper"]["algo"]["trading_capital"] == algo_alloc  # unchanged
        assert cap["real"]["algo"]["trading_capital"] == 1000.0  # all to capital (vault 0%)

    def test_compounding_accumulates(self, db):
        _, _, algo_alloc = self._starting()
        for i in range(5):
            db.record_trade(
                trade_id=f"a{i}", department="algo", direction="long",
                option_symbol="X", entry_time=f"2026-04-0{i+1}T10:00:00",
                entry_price=4.00, entry_contracts=5,
                pnl_dollar=200, paper_mode=True, status="closed",
            )
        cap = db.get_paper_capital()
        assert cap["paper"]["algo"]["vault"] == 0
        assert cap["paper"]["algo"]["trading_capital"] == algo_alloc + 5 * 200


# ═══════════════════════════════════════════════════════════════
# 6. DAILY P&L
# ═══════════════════════════════════════════════════════════════

class TestDailyPnL:

    def test_daily_aggregation(self, db):
        for i, (tid, pnl) in enumerate([("d1", 200), ("d2", -100), ("d3", 300)]):
            db.record_trade(
                trade_id=tid, department="algo", direction="long",
                option_symbol="X", entry_time=f"2026-04-0{i+1}T10:00:00",
                entry_price=4.00, entry_contracts=5,
                pnl_dollar=pnl, status="closed",
            )
        daily = db.get_daily_pnl(days=30)
        assert len(daily) == 3
        assert daily[0]["date"] == "2026-04-01"
        assert daily[0]["pnl"] == 200

    def test_daily_by_department(self, db):
        db.record_trade(
            trade_id="m1", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=100, status="closed",
        )
        db.record_trade(
            trade_id="a1", department="algo", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=500, status="closed",
        )
        manual_daily = db.get_daily_pnl(department="manual")
        algo_daily = db.get_daily_pnl(department="algo")
        assert manual_daily[0]["pnl"] == 100
        assert algo_daily[0]["pnl"] == 500


# ═══════════════════════════════════════════════════════════════
# 7. TRADE DETAIL
# ═══════════════════════════════════════════════════════════════

class TestTradeDetail:

    def test_trade_with_events(self, db):
        db.record_trade(
            trade_id="detail-001", department="algo", direction="long",
            option_symbol="TSLA260405C00250000",
            entry_time="2026-04-05T10:30:00", entry_price=4.00, entry_contracts=8,
            pnl_dollar=480, status="closed",
        )
        db.record_event("detail-001", "entry_fill", {"price": 4.00, "qty": 8})
        db.record_event("detail-001", "tick_snapshot", {"pnl_pct": 10.0})
        db.record_event("detail-001", "exit_fill", {"price": 4.60, "qty": 8})

        trade = db.get_trade("detail-001")
        assert trade is not None
        assert len(trade["events"]) == 3
        assert trade["events"][0]["event_type"] == "entry_fill"

    def test_nonexistent_trade(self, db):
        assert db.get_trade("nope") is None


# ═══════════════════════════════════════════════════════════════
# 8. PDT COUNTER
# ═══════════════════════════════════════════════════════════════

class TestPDTCounter:

    def test_today_count(self, db):
        import datetime
        from zoneinfo import ZoneInfo
        today = datetime.datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

        db.record_trade(
            trade_id="pdt-1", department="manual", direction="long",
            option_symbol="X", entry_time=f"{today}T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=100, paper_mode=False, status="closed",
        )
        db.record_trade(
            trade_id="pdt-2", department="algo", direction="long",
            option_symbol="X", entry_time=f"{today}T10:30:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=200, paper_mode=False, status="closed",
        )
        # Paper trade — should NOT count
        db.record_trade(
            trade_id="pdt-3", department="algo", direction="long",
            option_symbol="X", entry_time=f"{today}T11:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=300, paper_mode=True, status="closed",
        )

        assert db.get_today_trade_count() == 2  # only live trades
        assert db.get_today_trade_count(department="manual") == 1
        assert db.get_today_trade_count(department="algo") == 1


# ═══════════════════════════════════════════════════════════════
# 9. TRADE RECORDER LIFECYCLE
# ═══════════════════════════════════════════════════════════════

class TestTradeRecorder:

    def test_full_lifecycle(self, db):
        recorder = TradeRecorder("algo", "rec-001", "TSLA260405C00250000", "long")
        recorder._db = db  # override to use test DB

        recorder.record_market_snapshot(
            tsla_price=255.0, option_bid=3.10, option_ask=3.30,
            bsm_fair_value=3.18, regime="TREND",
        )
        recorder.record_entry_decision(
            try_price=3.20, bid=3.10, ask=3.30, contracts=8, day_prob=0.82,
        )
        recorder.record_negotiation_step({"step": 1, "phase": "fair_value", "price": 3.20})
        recorder.record_entry_fill(
            filled_price=3.22, filled_qty=8, latency_ms=85,
            slippage_vs_mid=0.02, slippage_vs_bsm=0.04,
        )
        recorder.record_tick_snapshot(option_mid=3.50, pnl_pct=8.7)
        recorder.record_exit_signal(tranche="ALL", reason="runner_trail", pnl_pct=22.0)
        recorder.record_exit_fill(
            tranche="ALL", reason="runner_trail", filled_price=4.10,
            filled_qty=8, latency_ms=42,
        )
        recorder.finalize(
            entry_time="2026-04-05T10:30:00", entry_price=3.22, entry_contracts=8,
            exit_time="2026-04-05T11:00:00", exit_price=4.10, exit_reason="runner_trail",
            pnl_dollar=704, pnl_pct=27.3, max_pnl_pct=30.0, min_pnl_pct=-1.5,
            paper_mode=True, day_prob=0.82,
        )

        trade = db.get_trade("rec-001")
        assert trade is not None
        assert trade["department"] == "algo"
        assert trade["pnl_dollar"] == 704
        assert len(trade["events"]) == 7

    def test_manual_lifecycle(self, db):
        recorder = TradeRecorder("manual", "rec-002", "TSLA260405C00250000", "long")
        recorder._db = db

        recorder.record_market_snapshot(tsla_price=255.0, option_bid=3.50, option_ask=3.70)
        recorder.record_entry_fill(filled_price=3.60, filled_qty=4, latency_ms=92)
        recorder.record_exit_signal(tranche="A", reason="trailing_stop_A", pnl_pct=15.0)
        recorder.record_exit_fill(tranche="A", filled_price=4.10, filled_qty=3, latency_ms=38)
        recorder.record_exit_signal(tranche="B", reason="trailing_stop_B", pnl_pct=12.0)
        recorder.record_exit_fill(tranche="B", filled_price=4.00, filled_qty=1, latency_ms=45)
        recorder.finalize(
            entry_time="2026-04-05T10:30:00", entry_price=3.60, entry_contracts=4,
            exit_time="2026-04-05T11:00:00", exit_price=4.08, exit_reason="trailing_stop",
            pnl_dollar=190, pnl_pct=13.3, paper_mode=False,
        )

        trade = db.get_trade("rec-002")
        assert trade["department"] == "manual"
        assert trade["paper_mode"] == 0
        assert len(trade["events"]) == 6


# ═══════════════════════════════════════════════════════════════
# 10. CONCURRENT WRITES
# ═══════════════════════════════════════════════════════════════

class TestConcurrency:

    def test_concurrent_trade_recording(self, db):
        errors = []

        def write_trades(dept, start):
            for i in range(20):
                try:
                    db.record_trade(
                        trade_id=f"{dept}-{start+i}",
                        department=dept, direction="long",
                        option_symbol="X",
                        entry_time="2026-04-05T10:00:00",
                        entry_price=4.00, entry_contracts=5,
                        pnl_dollar=100 + i, status="closed",
                    )
                except Exception as e:
                    errors.append(str(e))

        threads = [
            threading.Thread(target=write_trades, args=("manual", 0)),
            threading.Thread(target=write_trades, args=("algo", 100)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0
        trades = db.get_trades(limit=100)
        assert len(trades) == 40

    def test_concurrent_event_recording(self, db):
        errors = []

        def write_events(prefix):
            for i in range(50):
                try:
                    db.record_event(f"{prefix}-trade", f"event_{i}", {"val": i})
                except Exception as e:
                    errors.append(str(e))

        threads = [threading.Thread(target=write_events, args=(f"t{i}",)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(errors) == 0


# ═══════════════════════════════════════════════════════════════
# 11. EDGE CASES
# ═══════════════════════════════════════════════════════════════

class TestEdgeCases:

    def test_zero_pnl_trade(self, db):
        db.record_trade(
            trade_id="zero-001", department="manual", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=5,
            pnl_dollar=0, pnl_pct=0, status="closed",
        )
        s = db.get_pnl_summary()
        assert s["total_trades"] == 1
        assert s["losses"] == 1  # zero P&L counts as loss

    def test_hypothetical_trade(self, db):
        db.record_trade(
            trade_id="hypo-001", department="algo", direction="long",
            option_symbol="X", entry_time="2026-04-05T10:00:00",
            entry_price=4.00, entry_contracts=0,
            exit_reason="hypothetical_no_bp",
            pnl_dollar=0, status="hypothetical",
        )
        trade = db.get_trade("hypo-001")
        assert trade["status"] == "hypothetical"
        # Hypothetical should NOT appear in P&L summary (status != 'closed')
        s = db.get_pnl_summary()
        assert s["total_trades"] == 0

    def test_get_trades_with_offset(self, db):
        for i in range(10):
            db.record_trade(
                trade_id=f"off-{i}", department="algo", direction="long",
                option_symbol="X", entry_time=f"2026-04-{i+1:02d}T10:00:00",
                entry_price=4.00, entry_contracts=5,
                pnl_dollar=100 * (i + 1), status="closed",
            )
        page1 = db.get_trades(limit=5, offset=0)
        page2 = db.get_trades(limit=5, offset=5)
        assert len(page1) == 5
        assert len(page2) == 5
        assert page1[0]["trade_id"] != page2[0]["trade_id"]


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
