"""Tests for order book feature extraction."""
import time
import numpy as np
import pytest
from project003.shared.book_features import (
    BookFeatureExtractor, BookSnapshot, BookDatasetBuilder,
    FEATURE_NAMES, NUM_FEATURES,
)


def make_snap(
    bids: list[tuple[float, int]],
    asks: list[tuple[float, int]],
    ts: float = None,
) -> BookSnapshot:
    ts = ts or time.time()
    mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else 0
    spread = asks[0][0] - bids[0][0] if bids and asks else 0
    return BookSnapshot(bids=bids, asks=asks, mid=mid, spread=spread, timestamp=ts)


class TestFeatureCount:
    def test_32_features(self):
        assert NUM_FEATURES == 48
        assert len(FEATURE_NAMES) == 48

    def test_feature_vector_shape(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        vec = ext.feature_vector()
        assert vec.shape == (48,)
        assert vec.dtype == np.float32

    def test_features_dict_keys(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        for name in FEATURE_NAMES:
            assert name in f, f"Missing feature: {name}"


class TestImbalance:
    def test_balanced_near_zero(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 100), (369.5, 100)],
            [(370.1, 100), (370.6, 100)],
        )
        ext.update(snap)
        f = ext.features()
        assert abs(f["imb_5"]) < 0.15

    def test_bid_heavy_positive(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 1000), (369.5, 500)],
            [(370.1, 50), (370.6, 50)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["imb_5"] > 0.5
        assert f["imb_weighted_5"] > 0.5

    def test_ask_heavy_negative(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 50)],
            [(370.1, 1000)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["imb_1"] < -0.5

    def test_distance_weighting(self):
        ext = BookFeatureExtractor()
        # 200 shares close vs 2000 far — weighted should favor close
        snap = make_snap(
            [(370, 200), (362, 2000)],
            [(370.1, 200)],
        )
        ext.update(snap)
        f = ext.features()
        # Weighted imbalance should be less extreme than raw
        assert f["imb_weighted_5"] < f["imb_5"]

    def test_delta_requires_history(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["imb_delta_5s"] == 0.0  # no history yet


class TestWalls:
    def test_bid_wall_detected(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 100), (369.8, 2000)],
            [(370.1, 100)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["bid_wall_size"] > 0
        assert f["wall_imbalance"] > 0  # net bullish walls

    def test_ask_wall_detected(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 100)],
            [(370.1, 100), (370.3, 2000)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["ask_wall_size"] > 0
        assert f["wall_imbalance"] < 0  # net bearish walls

    def test_far_wall_ignored(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 50), (360, 5000)],  # 5000 at 2.7% below — beyond 0.5% cutoff
            [(370.1, 50)],
        )
        ext.update(snap)
        f = ext.features()
        # The 5000 at $360 is beyond 0.5% — only the 50-share at $370 counts
        # 50 < threshold (300) so wall_size = 0
        assert f["bid_wall_size"] < 0.5  # small or zero, not the 5000


class TestSpread:
    def test_tight_spread(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.01, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["spread_bps"] < 5

    def test_wide_spread(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(371, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["spread_bps"] > 20

    def test_spread_vs_avg_starts_at_one(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert abs(f["spread_vs_avg"] - 1.0) < 0.01


class TestVelocity:
    def test_no_history_zero(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["bid_depth_velocity"] == 0.0

    def test_tick_pressure_balanced(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["tick_pressure"] == 0.0  # no trades yet

    def test_tick_pressure_bullish(self):
        ext = BookFeatureExtractor()
        now = time.time()
        for _ in range(10):
            ext.add_trade(100, 100)  # all buys
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["tick_pressure"] > 0.5


class TestAbsorption:
    def test_no_absorption_initially(self):
        ext = BookFeatureExtractor()
        snap = make_snap([(370, 100)], [(370.1, 100)])
        ext.update(snap)
        f = ext.features()
        assert f["net_absorption"] == 0.0

    def test_bid_absorption_builds(self):
        ext = BookFeatureExtractor()
        for i in range(15):
            snap = make_snap([(370, 200)], [(370.1 + i * 0.01, 200)])
            ext.update(snap)
        f = ext.features()
        assert f["bid_absorption"] > 0


class TestMicrostructure:
    def test_level_counts(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 100), (369.5, 200), (369, 300)],
            [(370.1, 100), (370.5, 200)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["bid_levels"] == 3
        assert f["ask_levels"] == 2

    def test_depth_ratio(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 1000)],
            [(370.1, 500)],
        )
        ext.update(snap)
        f = ext.features()
        assert abs(f["book_depth_ratio"] - 2.0) < 0.01

    def test_top_heaviness(self):
        ext = BookFeatureExtractor()
        # All depth in top level = 100% top-heavy
        snap = make_snap([(370, 1000)], [(370.1, 1000)])
        ext.update(snap)
        f = ext.features()
        assert f["top_heaviness"] == 1.0


class TestDatasetBuilder:
    def test_add_and_count(self):
        builder = BookDatasetBuilder()
        builder.add_sample(1.0, 370.0, np.zeros(32))
        builder.add_sample(2.0, 370.5, np.ones(32))
        assert builder.sample_count == 2

    def test_label_with_future_prices(self):
        builder = BookDatasetBuilder()
        # Create samples 1 second apart with rising prices
        for i in range(100):
            builder.add_sample(float(i), 370.0 + i * 0.01, np.zeros(32))
        labeled = builder.label_all()
        # First sample should have return labels
        assert labeled[0].ret_10s is not None
        assert labeled[0].ret_30s is not None

    def test_direction_labels(self):
        builder = BookDatasetBuilder(flat_threshold_pct=0.01)
        # Big price jump at t=10
        for i in range(20):
            price = 370.0 if i < 10 else 371.0
            builder.add_sample(float(i), price, np.zeros(32))
        labeled = builder.label_all()
        # Sample at t=0 should see upward movement at t=10
        assert labeled[0].dir_10s == 1  # up


class TestScenarios:
    def test_bullish_breakout_features(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 500), (369.9, 800), (369.8, 1200)],
            [(370.1, 100), (370.2, 50)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["imb_5"] > 0.5
        assert f["book_depth_ratio"] > 2.0

    def test_bearish_features(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 50)],
            [(370.1, 100), (370.2, 2000), (370.3, 500)],
        )
        ext.update(snap)
        f = ext.features()
        assert f["imb_5"] < -0.3
        assert f["book_depth_ratio"] < 0.5

    def test_feature_vector_no_nans(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370, 100), (369.5, 200)],
            [(370.1, 150), (370.5, 250)],
        )
        ext.update(snap)
        vec = ext.feature_vector()
        assert not np.any(np.isnan(vec))
        assert not np.any(np.isinf(vec))


class TestPerformance:
    def test_extraction_speed(self):
        ext = BookFeatureExtractor()
        snap = make_snap(
            [(370 - i * 0.1, 100 + i * 10) for i in range(20)],
            [(370.1 + i * 0.1, 100 + i * 10) for i in range(20)],
        )

        start = time.perf_counter()
        for _ in range(1000):
            ext.update(snap)
        elapsed_us = (time.perf_counter() - start) / 1000 * 1_000_000

        assert elapsed_us < 500, f"Feature extraction took {elapsed_us:.0f}μs, should be < 500μs"
        print(f"  Feature extraction: {elapsed_us:.0f}μs per call")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
