"""Strategy constants for model002 (TSLA 0DTE XGB).

The walk-forward winning config (locked 2026-05-12 by 4-fold
walk-forward, 3,163 OOS trades, WR 85.8%, Sharpe 4.69 — see
RESULTS_LONG.md) lives here.

Edit with care: each value here corresponds to a column in the OOS
sweep CSV. Re-tune via tools/m002v2_backtest before changing.
"""
from __future__ import annotations

from pathlib import Path

# ── Strategy constants (walk-forward winning config) ──────────────────
WEIGHTS_DIR = Path(__file__).parent / "weights"
ENTRY_THRESHOLD = 0.55
ENTRY_HORIZON_MIN = 60   # which xgb_*_60m.json to load

# ── Time-of-day gates (mirrors backtest's ALLOWED_WINDOW_*) ────────────
SESSION_OPEN_MIN_FROM_OPEN = 5    # don't trade first 5 min

# ── Per-trade cool-down (live-only safety) ─────────────────────────────
# Backtest had no explicit cool-down (the cascade_30_80 exit's 120min
# time-out provides a soft cap), but at 6.6 trades/day a 60s spacing
# guard prevents accidental order spam from a single XGB score crossing
# the threshold on consecutive ticks.
MIN_TRIGGER_SPACING_S = 60.0

# ── Sizing ─────────────────────────────────────────────────────────────
POSITION_SIZE_FRAC = 0.30   # matches model001's MANUAL_HARD_CAP_FRACTION
# 2026-05-15: dropped 2000 → 500. TSLA 0DTE ATM bid typically shows
# <500ct in size; a 2000-ct order would walk the book and pay slippage
# meaningfully worse than the displayed quote. 500 is a realistic
# single-fill ceiling. If the bankroll grows large enough to want more,
# distribute across strikes (see STRIKE_DISTRIBUTION_REMINDER_USD below)
# rather than raising this knob.
CONTRACTS_HARD_CAP = 500

# ── Scale reminder ─────────────────────────────────────────────────────
# When bankroll grows past this threshold, surface a UI banner reminding
# the operator to consider strike-distribution (split into 2-3 strikes
# per entry instead of always buying single ATM strike). At scale, a
# single-strike order leaks intent and absorbs half the visible book;
# spreading hides the size and matches what a participant of that scale
# would do. The actual distribution LOGIC is not implemented yet —
# validate against backtest before enabling.
STRIKE_DISTRIBUTION_REMINDER_USD = 1_000_000.0

# ── Cascade exit (re-tuned for REALISTIC TSLA 0DTE premiums) ──────────
# 2026-05-12 evening retune: original cascade_30_80 (t1=30, t2=80,
# stop=40, trail=20) was tuned on a backtest that assumed ATM premium
# = 0.5% of stock (~$100/contract). User flagged that real TSLA 0DTE
# ATM is ~1.5% of stock = $300-650/contract. With realistic premiums,
# the original thresholds were unreachable on most trades. Re-sweep at
# realistic premiums showed strategy was NEGATIVE EV at old thresholds.
#
# Retuned config below: $3k → $171M with -34% drawdown, WR 84%. Tighter
# everywhere because real premiums move slower per-second.
CASCADE_TARGET1_PCT = 10.0     # arm trail at +10% premium (was 30)
CASCADE_TARGET2_PCT = 80.0     # close at +80% premium (was 120; revert)
CASCADE_STOP_PCT = -15.0       # close at -15% premium (was -40)
CASCADE_TRAIL_PCT = 5.0        # close if pnl < peak - 5pp after target1 (was 20)
CASCADE_TIME_OUT_MIN = 120.0   # close at +120 min in-trade

# ── End-of-session safety — DTE-AWARE (2026-05-20) ──────────────────────
# The entry cutoff + force-close depend on whether the option being
# traded expires TODAY (0DTE) or on a later session (1DTE+):
#
#   0DTE — the option expires at today's 4 PM close. The position MUST
#          be flat before then or it expires (worthless if OTM, or
#          auto-exercised if ITM). Stop new entries at 15:25, force-flat
#          at 15:45 — comfortably before the 16:00 expiration.
#
#   1DTE+ — the option survives to a future session, so end-of-day
#           EXPIRATION risk doesn't apply. Trade until 15:55; force-flat
#           at 15:59 (m002 is intraday-only, never holds overnight, but
#           there's no expiration cliff so we can run right to the bell).
#
# Background: the old flat 13:30 cutoff assumed trades HOLD for the full
# 120-min cascade — but m002 trades resolve in seconds (0DTE gamma hits
# target1-trail / stop almost immediately, avg hold ~0.1-0.5 min). The
# backtest showed the 13:30-15:30 window is 537 trades / ~93% WR /
# +12,133% cumulative — 39% of total m002 PnL the old cutoff discarded.
ENTRY_CUTOFF_0DTE_MIN = 355.0      # 15:25 ET — no new 0DTE entries
ENTRY_CUTOFF_1DTE_MIN = 385.0      # 15:55 ET — no new 1DTE+ entries
FORCE_EXIT_0DTE_MIN   = 375.0      # 15:45 ET — flat before 0DTE expiration
FORCE_EXIT_1DTE_MIN   = 389.0      # 15:59 ET — flat by the close

# Back-compat aliases (legacy code / tests referenced these names).
# Default to the 0DTE values — the conservative case.
FORCE_EXIT_MIN_FROM_OPEN = FORCE_EXIT_0DTE_MIN
NO_NEW_ENTRIES_AFTER_MIN = ENTRY_CUTOFF_0DTE_MIN

# ── Lunch-lull no-entry block (2026-05-20) ─────────────────────────────
# The walk-forward backtest (3,163 trades) broken out by time-of-day
# shows the 11:30-12:30 ET hour is the one structural dead zone: 63.1%
# WR vs 86.6% for the rest of the day. The continuation edge needs a
# trending tape; midday volume dries up and TSLA goes choppy/mean-
# reverting, so the XGB continuation score has nothing real to ride.
# Blocking 11:30-12:30 drops ~2% of trades and ~0.6% of backtest PnL —
# a near-free WR uplift. Note: 12:30-13:30 recovers to 80% and the
# 13:30-15:30 afternoon runs 85-87%, so the block is this hour ONLY.
LUNCH_BLOCK_START_MIN = 120.0   # 11:30 ET — no new entries
LUNCH_BLOCK_END_MIN   = 180.0   # 12:30 ET — entries resume

# ── Live return-feature lookbacks (match m002v2_lib columns) ───────────
# The XGB models expect 4 trailing-return features in addition to the
# 48 book-features: ret_10s, ret_30s, ret_60s, ret_300s. We maintain a
# bounded price history and compute these on demand.
RETURN_LOOKBACKS_S = [10, 30, 60, 300]
PRICE_HISTORY_MAX_AGE_S = max(RETURN_LOOKBACKS_S) + 30  # +30s slack

# Feature column order — MUST match m002v2_lib.FEATURE_COLS exactly
# because the XGB models were trained with named features and predict
# validates them. First 48 come from shared/book_features.FEATURE_NAMES
# (same order), last 4 are the trailing-return features we compute from
# the price history.
FEATURE_COLS = [
    "imb_1", "imb_3", "imb_5", "imb_10", "imb_weighted_5", "imb_weighted_10",
    "imb_delta_5s", "imb_delta_10s",
    "bid_wall_size", "bid_wall_dist", "ask_wall_size", "ask_wall_dist",
    "wall_imbalance", "wall_count_ratio",
    "spread_bps", "spread_vs_avg", "spread_trend", "spread_percentile",
    "bid_depth_velocity", "ask_depth_velocity", "depth_accel", "tick_pressure",
    "bid_absorption", "ask_absorption", "net_absorption", "absorption_intensity",
    "bid_levels", "ask_levels", "bid_level_density", "ask_level_density",
    "top_heaviness", "book_depth_ratio",
    "bid_orders_top1", "ask_orders_top1", "order_count_imb",
    "avg_order_size_bid", "avg_order_size_ask", "order_concentration",
    "add_rate_bid", "add_rate_ask", "cancel_rate_bid", "cancel_rate_ask",
    "cancel_ratio",
    "trade_aggressor_imb", "large_trade_ratio", "trade_arrival_rate",
    "trade_size_trend", "trade_intensity",
    "ret_10s", "ret_30s", "ret_60s", "ret_300s",
]
