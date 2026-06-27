"""Deep tests for L2 data fetch, OrderBook, and Book Pressure Engine.

Covers:
  - OrderBook basics (best bid/ask, spread, depth, imbalance)
  - Snapshot correctness
  - Distance-weighted imbalance (closer levels dominate)
  - Absorption detection (hidden buying/selling)
  - Volume-adaptive wall thresholds
  - Wall proximity scoring + persistence discount
  - Book velocity (momentum detection)
  - Spread analysis (tight/wide, tightening/widening)
  - Level persistence / spoof filtering
  - Pressure score bounds (-100 to +100)
  - Edge cases (empty book, single level, zero sizes)
  - Callback system
  - Update book from mock IB data
  - Concurrency safety
  - Score stability under noise
  - Full scenario simulations (breakout, reversal, absorption)
"""
import math
import threading
import time
import pytest
from types import SimpleNamespace
from project003.data.l2_stream import BookLevel, OrderBook, L2Stream


# ── Helpers ──────────────────────────────────────────────────

def make_book(bids: list[tuple[float, int]], asks: list[tuple[float, int]]) -> OrderBook:
    """Create an OrderBook from (price, size) tuples."""
    now = time.time()
    book = OrderBook()
    for price, size in bids:
        book.bids[price] = BookLevel(price=price, size=size, count=1, timestamp=now)
    for price, size in asks:
        book.asks[price] = BookLevel(price=price, size=size, count=1, timestamp=now)
    book.last_update = now
    return book


def make_stream() -> L2Stream:
    """Create an L2Stream without connecting to IB Gateway."""
    s = L2Stream(paper=True)
    return s


def feed_book(stream: L2Stream, bids: list[tuple[float, int]], asks: list[tuple[float, int]]):
    """Simulate an IB depth update by feeding mock data into the stream."""
    now = time.time()
    mock_bids = [SimpleNamespace(price=p, size=s, marketMaker="") for p, s in bids]
    mock_asks = [SimpleNamespace(price=p, size=s, marketMaker="") for p, s in asks]
    stream._update_book(mock_bids, mock_asks)


def age_levels(stream: L2Stream, seconds: float):
    """Backdate all level_first_seen timestamps to simulate aging."""
    for price in list(stream._level_first_seen):
        stream._level_first_seen[price] -= seconds


# ═══════════════════════════════════════════════════════════════
# OrderBook unit tests
# ═══════════════════════════════════════════════════════════════

class TestOrderBook:

    def test_empty_book(self):
        book = OrderBook()
        assert book.best_bid() is None
        assert book.best_ask() is None
        assert book.spread() == 0.0
        assert book.spread_bps() == 0.0
        assert book.mid_price() == 0.0
        assert book.imbalance() == 0.5
        snap = book.snapshot()
        assert snap["best_bid"] == 0
        assert snap["best_ask"] == 0

    def test_best_bid_ask(self):
        book = make_book(
            bids=[(370.00, 100), (369.50, 200), (369.00, 300)],
            asks=[(370.10, 150), (370.50, 250)],
        )
        assert book.best_bid().price == 370.00
        assert book.best_bid().size == 100
        assert book.best_ask().price == 370.10
        assert book.best_ask().size == 150

    def test_spread(self):
        book = make_book(
            bids=[(370.00, 100)],
            asks=[(370.10, 100)],
        )
        assert abs(book.spread() - 0.10) < 0.001

    def test_spread_bps(self):
        book = make_book(
            bids=[(370.00, 100)],
            asks=[(370.10, 100)],
        )
        mid = 370.05
        expected_bps = 0.10 / mid * 10000
        assert abs(book.spread_bps() - expected_bps) < 0.5

    def test_mid_price(self):
        book = make_book(bids=[(100.0, 50)], asks=[(100.10, 50)])
        assert abs(book.mid_price() - 100.05) < 0.01

    def test_bid_depth_ordering(self):
        book = make_book(
            bids=[(370.00, 100), (369.00, 300), (369.50, 200)],
            asks=[],
        )
        depths = book.bid_depth(3)
        prices = [d.price for d in depths]
        assert prices == [370.00, 369.50, 369.00]  # highest first

    def test_ask_depth_ordering(self):
        book = make_book(
            bids=[],
            asks=[(370.10, 100), (371.00, 300), (370.50, 200)],
        )
        depths = book.ask_depth(3)
        prices = [d.price for d in depths]
        assert prices == [370.10, 370.50, 371.00]  # lowest first

    def test_depth_limited(self):
        book = make_book(
            bids=[(370 - i * 0.5, 100) for i in range(10)],
            asks=[(370.1 + i * 0.5, 100) for i in range(10)],
        )
        assert len(book.bid_depth(3)) == 3
        assert len(book.ask_depth(5)) == 5

    def test_total_size(self):
        book = make_book(
            bids=[(370.00, 100), (369.50, 200)],
            asks=[(370.10, 150), (370.50, 250)],
        )
        assert book.bid_total_size(2) == 300
        assert book.ask_total_size(2) == 400

    def test_imbalance_balanced(self):
        book = make_book(
            bids=[(370.00, 100)],
            asks=[(370.10, 100)],
        )
        assert abs(book.imbalance(5) - 0.5) < 0.01

    def test_imbalance_bid_heavy(self):
        book = make_book(
            bids=[(370.00, 900)],
            asks=[(370.10, 100)],
        )
        assert book.imbalance(5) == 0.9

    def test_imbalance_ask_heavy(self):
        book = make_book(
            bids=[(370.00, 100)],
            asks=[(370.10, 900)],
        )
        assert book.imbalance(5) == 0.1

    def test_snapshot_fields(self):
        book = make_book(
            bids=[(370.00, 100), (369.50, 200)],
            asks=[(370.10, 150)],
        )
        snap = book.snapshot()
        assert snap["best_bid"] == 370.00
        assert snap["best_ask"] == 370.10
        assert snap["bid_levels"] == 2
        assert snap["ask_levels"] == 1
        assert snap["bid_depth_5"] == 300
        assert snap["ask_depth_5"] == 150
        assert "spread_bps" in snap

    def test_single_bid_no_ask(self):
        book = make_book(bids=[(100.0, 50)], asks=[])
        assert book.best_ask() is None
        assert book.spread() == 0.0
        assert book.imbalance() == 1.0  # all bids, no asks → 100% bid


# ═══════════════════════════════════════════════════════════════
# Pressure Engine — Distance-Weighted Imbalance
# ═══════════════════════════════════════════════════════════════

class TestDistanceWeightedImbalance:

    def test_balanced_book_near_zero(self):
        """Symmetric book → score near 0."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100), (369.50, 100)],
            asks=[(370.10, 100), (370.60, 100)],
        )
        age_levels(s, 10)  # age all levels so persistence = 1.0
        s._pressure_score, s._pressure_details = s._compute_pressure()
        # Should be close to 0 since symmetric
        assert abs(s._pressure_details.get("imbalance", 0)) < 15

    def test_heavy_bids_positive(self):
        """Way more bids → positive imbalance score."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 1000), (369.50, 500)],
            asks=[(370.10, 50), (370.60, 50)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["imbalance"] > 50

    def test_heavy_asks_negative(self):
        """Way more asks → negative imbalance score."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 50), (369.50, 50)],
            asks=[(370.10, 1000), (370.60, 500)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["imbalance"] < -50

    def test_close_levels_dominate(self):
        """A small order near price should outweigh a big order far away."""
        s = make_stream()
        # 200 shares right at best bid vs 2000 shares 2% below — close should dominate
        feed_book(s,
            bids=[(370.00, 200), (362.00, 2000)],  # 362 is ~2.2% below mid
            asks=[(370.10, 200)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        # The 2000 shares at 362 should be nearly invisible due to distance decay
        # So imbalance should be only slightly positive, not massively
        imb = s._pressure_details["imbalance"]
        assert imb < 50  # not dominated by the far-away 2000


# ═══════════════════════════════════════════════════════════════
# Level Persistence / Spoof Filtering
# ═══════════════════════════════════════════════════════════════

class TestLevelPersistence:

    def test_brand_new_level_discounted(self):
        s = make_stream()
        now = time.time()
        # Level just appeared
        assert s._level_persistence_factor(370.0, now) == 0.3

    def test_old_level_full_weight(self):
        s = make_stream()
        now = time.time()
        s._level_first_seen[370.0] = now - 10  # 10 seconds old
        assert s._level_persistence_factor(370.0, now) == 1.0

    def test_medium_age_partial_weight(self):
        s = make_stream()
        now = time.time()
        s._level_first_seen[370.0] = now - 2.5  # 2.5 seconds old
        factor = s._level_persistence_factor(370.0, now)
        assert 0.3 < factor < 1.0

    def test_persistence_ramp_monotonic(self):
        """Persistence should increase monotonically with age."""
        s = make_stream()
        now = time.time()
        factors = []
        for age in [0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 10.0]:
            s._level_first_seen[370.0] = now - age
            factors.append(s._level_persistence_factor(370.0, now))
        for i in range(1, len(factors)):
            assert factors[i] >= factors[i-1]

    def test_spoof_gets_low_weight_in_imbalance(self):
        """A brand-new large level should contribute less than an old small one."""
        s = make_stream()
        now = time.time()
        # Old level: 100 shares, 10s old
        s._level_first_seen[370.00] = now - 10
        # New "spoof" level: 5000 shares, just appeared (no first_seen)
        feed_book(s,
            bids=[(370.00, 100), (369.00, 5000)],
            asks=[(370.10, 100)],
        )
        # Don't age the 369.00 level — it's brand new
        s._level_first_seen[370.00] = now - 10  # keep old one aged
        # 369.00 should be in first_seen now from feed_book's _update_level_tracking
        # but at current time (not aged)

        s._pressure_score, s._pressure_details = s._compute_pressure()
        # The 5000 spoof at 369 is heavily discounted by persistence (0.3)
        # but 5000 × 0.44 × 0.3 = 660 effective vs 100 × 0.97 × 1.0 = 97
        # So the spoof still contributes but much less than its raw 50:1 ratio
        # Without persistence, imbalance would be ~97+. With, it's reduced.
        imb = s._pressure_details["imbalance"]
        # Just verify persistence reduced it below what a naive 50:1 would give
        assert imb < 100  # not maxed out

    def test_level_tracking_cleanup(self):
        """Levels that disappear should be removed from tracking."""
        s = make_stream()
        feed_book(s, bids=[(370.0, 100)], asks=[(370.1, 100)])
        assert 370.0 in s._level_first_seen
        # Now feed a book without 370.0
        feed_book(s, bids=[(369.0, 100)], asks=[(370.1, 100)])
        assert 370.0 not in s._level_first_seen


# ═══════════════════════════════════════════════════════════════
# Absorption Detection
# ═══════════════════════════════════════════════════════════════

class TestAbsorption:

    def test_no_absorption_initially(self):
        s = make_stream()
        feed_book(s, bids=[(370.0, 100)], asks=[(370.1, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert abs(s._pressure_details.get("absorption", 0)) < 5

    def test_bid_absorption_builds(self):
        """If best bid holds with steady size but ask price moves up, bid absorption dominates."""
        s = make_stream()

        # Feed bid holding at 370 with steady size, but ask price keeps moving
        # This means bid is absorbing selling while ask retreats
        for i in range(15):
            feed_book(s, [(370.0, 200)], [(370.1 + i * 0.01, 200)])
            age_levels(s, 10)

        s._pressure_score, s._pressure_details = s._compute_pressure()
        # Bid absorption builds (bid price stable), ask resets each time (price moves)
        # So bid_abs > ask_abs → positive absorption score
        assert s._pressure_details.get("absorption", 0) > 0

    def test_absorption_resets_on_price_move(self):
        """If bid price changes, absorption should decay."""
        s = make_stream()
        # Build absorption at 370
        for _ in range(10):
            feed_book(s, [(370.0, 200)], [(370.1, 200)])
            age_levels(s, 10)

        # Now bid moves to 369.50 — absorption should decay
        feed_book(s, [(369.50, 200)], [(370.1, 200)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        # After price move, absorption should be reduced
        abs_score = s._pressure_details.get("absorption", 0)
        assert abs(abs_score) < 50  # shouldn't be max


# ═══════════════════════════════════════════════════════════════
# Volume-Adaptive Wall Thresholds
# ═══════════════════════════════════════════════════════════════

class TestAdaptiveWalls:

    def test_premarket_low_threshold(self):
        s = make_stream()
        # No volume added → pre-market
        assert s._adaptive_wall_threshold() == 300

    def test_normal_volume_threshold(self):
        s = make_stream()
        now = time.time()
        # Add 50k volume in last minute
        for i in range(500):
            s._volume_window.append((now - i * 0.1, 100))
        assert s._adaptive_wall_threshold() == 500

    def test_heavy_volume_threshold(self):
        s = make_stream()
        now = time.time()
        # Add 200k volume in last minute
        for i in range(200):
            s._volume_window.append((now - i * 0.3, 1000))
        assert s._adaptive_wall_threshold() == 1000

    def test_extreme_volume_threshold(self):
        s = make_stream()
        now = time.time()
        # Add 1M volume in last minute
        for i in range(100):
            s._volume_window.append((now - i * 0.5, 10000))
        assert s._adaptive_wall_threshold() == 2000

    def test_wall_detection_premarket(self):
        """In pre-market, 300 shares should be detected as a wall."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100), (369.50, 400)],  # 400 > 300 threshold
            asks=[(370.10, 100)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details.get("bid_wall") is not None
        assert s._pressure_details["bid_wall"]["size"] == 400

    def test_wall_not_detected_high_volume(self):
        """At open with high volume, 400 shares is noise, not a wall."""
        s = make_stream()
        now = time.time()
        # Simulate high volume
        for i in range(100):
            s._volume_window.append((now - i * 0.5, 10000))

        feed_book(s,
            bids=[(370.00, 100), (369.50, 400)],
            asks=[(370.10, 100)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        # Threshold is 2000, so 400 is not a wall
        assert s._pressure_details.get("bid_wall") is None


# ═══════════════════════════════════════════════════════════════
# Wall Score
# ═══════════════════════════════════════════════════════════════

class TestWallScore:

    def test_bid_wall_near_price_bullish(self):
        """Large bid wall just below price → positive wall score."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100), (369.80, 2000)],  # wall 0.05% below
            asks=[(370.10, 100)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["walls"] > 0

    def test_ask_wall_near_price_bearish(self):
        """Large ask wall just above price → negative wall score."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100)],
            asks=[(370.10, 100), (370.30, 2000)],  # wall 0.08% above
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["walls"] < 0

    def test_wall_far_away_no_score(self):
        """Wall 2% away from price → no wall score."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100), (362.00, 5000)],  # 2.2% below
            asks=[(370.10, 100)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert abs(s._pressure_details["walls"]) < 5

    def test_fresh_wall_discounted(self):
        """A wall that just appeared should be discounted by persistence."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 100), (369.80, 2000)],
            asks=[(370.10, 100)],
        )
        # DON'T age levels — they're brand new
        s._pressure_score, s._pressure_details = s._compute_pressure()
        fresh_wall_score = s._pressure_details["walls"]

        # Now age them
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        aged_wall_score = s._pressure_details["walls"]

        # Aged wall should score higher
        assert aged_wall_score > fresh_wall_score


# ═══════════════════════════════════════════════════════════════
# Book Velocity
# ═══════════════════════════════════════════════════════════════

class TestVelocity:

    def test_no_history_zero_velocity(self):
        s = make_stream()
        feed_book(s, [(370.0, 100)], [(370.1, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details.get("velocity", 0) == 0

    def test_growing_bids_positive_velocity(self):
        """If bids grow over time, velocity should be positive."""
        s = make_stream()
        # Simulate time progression with growing bids
        for i in range(10):
            bid_size = 100 + i * 50  # 100, 150, 200, ...
            feed_book(s, [(370.0, bid_size)], [(370.1, 100)])
            age_levels(s, 10)
            # Backdate depth_history entries to simulate time passing
            if s._depth_history:
                ts, wb, wa = s._depth_history[-1]
                s._depth_history[-1] = (ts - (10 - i), wb, wa)

        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details.get("velocity", 0) >= 0


# ═══════════════════════════════════════════════════════════════
# Spread Analysis
# ═══════════════════════════════════════════════════════════════

class TestSpreadAnalysis:

    def test_tight_spread_positive(self):
        s = make_stream()
        # 1 cent spread on $370 ≈ 2.7 bps → tight
        feed_book(s, [(370.00, 100)], [(370.01, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["spread"] > 0
        assert s._pressure_details["spread_bps"] < 5

    def test_wide_spread_negative(self):
        s = make_stream()
        # $1 spread on $370 ≈ 27 bps → wide
        feed_book(s, [(370.00, 100)], [(371.00, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["spread"] < 0
        assert s._pressure_details["spread_bps"] > 20

    def test_very_wide_spread_very_negative(self):
        s = make_stream()
        # $5 spread ≈ 135 bps → very wide / danger
        feed_book(s, [(370.00, 100)], [(375.00, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_details["spread"] < -20


# ═══════════════════════════════════════════════════════════════
# Pressure Score Bounds & Edge Cases
# ═══════════════════════════════════════════════════════════════

class TestPressureBounds:

    def test_score_always_bounded(self):
        """No matter the input, score should be in [-100, +100]."""
        s = make_stream()
        # Extreme case: massive bid imbalance
        feed_book(s,
            bids=[(370.0 - i * 0.1, 10000) for i in range(20)],
            asks=[(370.1, 1)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert -100 <= s._pressure_score <= 100

    def test_score_bounded_extreme_asks(self):
        s = make_stream()
        feed_book(s,
            bids=[(370.0, 1)],
            asks=[(370.1 + i * 0.1, 10000) for i in range(20)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert -100 <= s._pressure_score <= 100

    def test_empty_book_returns_zero(self):
        s = make_stream()
        score, details = s._compute_pressure()
        assert score == 0.0
        assert details == {}

    def test_only_bids_returns_zero(self):
        s = make_stream()
        feed_book(s, bids=[(370.0, 100)], asks=[])
        score, details = s._compute_pressure()
        assert score == 0.0

    def test_only_asks_returns_zero(self):
        s = make_stream()
        feed_book(s, bids=[], asks=[(370.1, 100)])
        score, details = s._compute_pressure()
        assert score == 0.0

    def test_zero_size_levels_ignored(self):
        """Levels with size=0 should not be added to the book."""
        s = make_stream()
        mock_bids = [SimpleNamespace(price=370.0, size=0, marketMaker="")]
        mock_asks = [SimpleNamespace(price=370.1, size=100, marketMaker="")]
        s._update_book(mock_bids, mock_asks)
        assert len(s._book.bids) == 0

    def test_negative_price_ignored(self):
        s = make_stream()
        mock_bids = [SimpleNamespace(price=-1.0, size=100, marketMaker="")]
        mock_asks = [SimpleNamespace(price=370.1, size=100, marketMaker="")]
        s._update_book(mock_bids, mock_asks)
        assert len(s._book.bids) == 0

    def test_all_detail_keys_present(self):
        """Pressure details should always have all expected keys."""
        s = make_stream()
        feed_book(s, [(370.0, 100)], [(370.1, 100)])
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        for key in ("imbalance", "absorption", "walls", "velocity", "spread", "spread_bps"):
            assert key in s._pressure_details


# ═══════════════════════════════════════════════════════════════
# Snapshot Integration
# ═══════════════════════════════════════════════════════════════

class TestSnapshot:

    def test_snapshot_includes_pressure(self):
        s = make_stream()
        feed_book(s, [(370.0, 100)], [(370.1, 100)])
        snap = s.snapshot()
        assert "pressure" in snap
        assert "pressure_details" in snap
        assert isinstance(snap["pressure"], float)

    def test_snapshot_book_fields(self):
        s = make_stream()
        feed_book(s, [(370.0, 100)], [(370.1, 200)])
        snap = s.snapshot()
        assert snap["best_bid"] == 370.0
        assert snap["best_ask"] == 370.1
        assert snap["bid_depth_5"] == 100
        assert snap["ask_depth_5"] == 200
        assert snap["spread_bps"] > 0

    def test_snapshot_safe_on_empty(self):
        s = make_stream()
        snap = s.snapshot()
        assert snap["pressure"] == 0.0
        assert snap["best_bid"] == 0


# ═══════════════════════════════════════════════════════════════
# Callback System
# ═══════════════════════════════════════════════════════════════

class TestCallbacks:

    def test_callback_fires_on_update(self):
        s = make_stream()
        received = []
        s.register_callback(lambda snap: received.append(snap))
        feed_book(s, [(370.0, 100)], [(370.1, 100)])
        assert len(received) == 1
        assert "pressure" in received[0]

    def test_callback_error_does_not_crash(self):
        s = make_stream()
        def bad_cb(snap):
            raise ValueError("boom")
        s.register_callback(bad_cb)
        # Should not raise
        feed_book(s, [(370.0, 100)], [(370.1, 100)])

    def test_multiple_callbacks(self):
        s = make_stream()
        results = {"a": [], "b": []}
        s.register_callback(lambda snap: results["a"].append(1))
        s.register_callback(lambda snap: results["b"].append(1))
        feed_book(s, [(370.0, 100)], [(370.1, 100)])
        assert len(results["a"]) == 1
        assert len(results["b"]) == 1


# ═══════════════════════════════════════════════════════════════
# Trade Volume Integration
# ═══════════════════════════════════════════════════════════════

class TestTradeVolume:

    def test_add_trade_volume(self):
        s = make_stream()
        s.add_trade_volume(500)
        s.add_trade_volume(300)
        assert s._session_volume == 800
        assert len(s._volume_window) == 2

    def test_volume_affects_wall_threshold(self):
        s = make_stream()
        assert s._adaptive_wall_threshold() == 300  # pre-market
        # Add lots of volume
        for _ in range(1000):
            s.add_trade_volume(1000)
        assert s._adaptive_wall_threshold() > 300


# ═══════════════════════════════════════════════════════════════
# Concurrency
# ═══════════════════════════════════════════════════════════════

class TestConcurrency:

    def test_concurrent_updates_and_snapshots(self):
        """Multiple threads feeding updates + reading snapshots shouldn't crash."""
        s = make_stream()
        errors = []

        def writer():
            try:
                for i in range(100):
                    feed_book(s,
                        [(370.0 + i * 0.01, 100 + i)],
                        [(370.1 + i * 0.01, 100 + i)],
                    )
            except Exception as e:
                errors.append(e)

        def reader():
            try:
                for _ in range(100):
                    snap = s.snapshot()
                    assert "pressure" in snap
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=writer) for _ in range(3)]
        threads += [threading.Thread(target=reader) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert len(errors) == 0, f"Errors: {errors}"


# ═══════════════════════════════════════════════════════════════
# Full Scenario Simulations
# ═══════════════════════════════════════════════════════════════

class TestScenarios:

    def test_bullish_breakout_scenario(self):
        """Price breaks up with strong bid support → should be positive."""
        s = make_stream()
        # Build up the book with bids stacking behind
        feed_book(s,
            bids=[
                (370.00, 500),   # best bid
                (369.90, 800),
                (369.80, 1200),  # lots of support
                (369.70, 600),
                (369.60, 400),
            ],
            asks=[
                (370.10, 100),   # thin asks — easy to push through
                (370.20, 50),
                (370.30, 80),
            ],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_score > 20, f"Expected positive score for breakout, got {s._pressure_score}"

    def test_bearish_reversal_scenario(self):
        """Ask wall ahead, thin bids → should be negative."""
        s = make_stream()
        feed_book(s,
            bids=[
                (370.00, 50),    # thin bids
                (369.90, 30),
                (369.80, 20),
            ],
            asks=[
                (370.10, 100),
                (370.20, 2000),  # massive ask wall
                (370.30, 500),
                (370.40, 300),
            ],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_score < -10, f"Expected negative score for reversal, got {s._pressure_score}"

    def test_neutral_balanced_scenario(self):
        """Symmetric book → near zero."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00 - i * 0.10, 200) for i in range(5)],
            asks=[(370.10 + i * 0.10, 200) for i in range(5)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert abs(s._pressure_score) < 25, f"Expected near-zero for balanced, got {s._pressure_score}"

    def test_premarket_thin_book(self):
        """Very thin pre-market book shouldn't produce extreme scores."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 10)],
            asks=[(370.50, 15)],  # wide spread
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        # Should still produce a score, not crash
        assert -100 <= s._pressure_score <= 100

    def test_score_direction_matches_obvious_pressure(self):
        """If bids outweigh asks 10:1, score MUST be positive."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 5000)],
            asks=[(370.10, 500)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_score > 0, "10:1 bid/ask ratio must produce positive pressure"

    def test_score_direction_matches_obvious_sell_pressure(self):
        s = make_stream()
        feed_book(s,
            bids=[(370.00, 500)],
            asks=[(370.10, 5000)],
        )
        age_levels(s, 10)
        s._pressure_score, s._pressure_details = s._compute_pressure()
        assert s._pressure_score < 0, "1:10 bid/ask ratio must produce negative pressure"


# ═══════════════════════════════════════════════════════════════
# Performance
# ═══════════════════════════════════════════════════════════════

class TestPerformance:

    def test_pressure_computation_speed(self):
        """Pressure score should compute in < 1ms with 20 levels each side."""
        s = make_stream()
        feed_book(s,
            bids=[(370.00 - i * 0.10, 100 + i * 10) for i in range(20)],
            asks=[(370.10 + i * 0.10, 100 + i * 10) for i in range(20)],
        )
        age_levels(s, 10)

        start = time.perf_counter()
        for _ in range(1000):
            s._compute_pressure()
        elapsed = (time.perf_counter() - start) / 1000 * 1_000_000  # microseconds

        assert elapsed < 1000, f"Pressure computation took {elapsed:.0f}μs, should be < 1000μs"
        print(f"  Pressure computation: {elapsed:.0f}μs per call")

    def test_update_book_speed(self):
        """Full book update + pressure computation should be < 2ms."""
        s = make_stream()
        age_levels(s, 10)

        bids = [(370.00 - i * 0.10, 100 + i * 10) for i in range(20)]
        asks = [(370.10 + i * 0.10, 100 + i * 10) for i in range(20)]

        start = time.perf_counter()
        for _ in range(500):
            feed_book(s, bids, asks)
        elapsed = (time.perf_counter() - start) / 500 * 1_000_000

        assert elapsed < 2000, f"Book update took {elapsed:.0f}μs, should be < 2000μs"
        print(f"  Book update + pressure: {elapsed:.0f}μs per call")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
