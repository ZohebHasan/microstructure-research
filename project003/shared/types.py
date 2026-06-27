"""Shared types for the algo engine. All frozen, all __slots__, zero allocations."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, Enum
from typing import Optional


# ═══════════════════════════════════════════════════════════════
# Regime
# ═══════════════════════════════════════════════════════════════

class Regime(IntEnum):
    STRONG_TREND = 4
    TREND = 3
    WEAKENING = 2
    CHOPPY = 1
    ADVERSE = 0


@dataclass(frozen=True, slots=True)
class RegimeState:
    regime: Regime
    score: float
    ema_fast: float
    ema_slow: float
    ema_signal: float
    roc_10s: float
    roc_30s: float
    acceleration: float
    higher_highs: bool
    higher_lows: bool
    avg_spread: float
    spread_expanding: bool


# ═══════════════════════════════════════════════════════════════
# Exit tracker
# ═══════════════════════════════════════════════════════════════

class ExitState(IntEnum):
    WATCHING = 0
    BE_LOCKED = 1
    PROFIT_LOCKED = 2
    RUNNER_TRAILING = 3
    CLOSED = 4


@dataclass(frozen=True, slots=True)
class ExitConfig:
    # Lock 75% @ +15%: best in both raw P&L ($5,793) and MC compound ($2.03M)
    # WR 67% (vs 51% with PL+20@60, vs 82% original PL+12@75)
    stop_loss_pct: float = -0.30
    be_lock_pct: float = 0.12
    profit_lock_pct: float = 0.15
    profit_lock_frac: float = 0.75
    trail_retain: float = 0.50
    hard_exit_minute: float = 385.0


@dataclass(frozen=True, slots=True)
class ExitEvent:
    reason: str
    price: float
    pnl_pct: float
    contracts_exited: int
    remaining_contracts: int
    state: ExitState


# ═══════════════════════════════════════════════════════════════
# Entry scanner
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class EntrySignal:
    date: str
    time: str
    price: float
    day_prob: float
    confidence: float
    vol_proxy: float
    flow_pct_2m: float
    trend_slope_10m: float
    regime_score: float
    direction_from_open_pct: float
    minutes_since_open: float
    reason: str
    direction: str = "long"


@dataclass(frozen=True, slots=True)
class ChopGateConfig:
    min_trend_strength_30m: float = 0.15
    max_chop_ratio: float = 8.0


@dataclass(frozen=True, slots=True)
class EntryCriteria:
    long_min_flow_pct_2m: float = 50.0
    long_min_trend_slope_10m: float = 0.005
    long_min_direction_from_open: float = 0.08
    long_min_regime_score: float = -0.20
    min_day_prob: float = 0.50
    min_book_prob: float = 0.55  # L2 book confirmation threshold
    window_open_min: float = 50.0
    window_close_min: float = 80.0


# ═══════════════════════════════════════════════════════════════
# Classifier
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class DayClassification:
    day_prob: float
    is_good_day: bool
    feature_count: int


# ═══════════════════════════════════════════════════════════════
# V2 exit types (inlined from exit_engine_v2.py for production)
# ═══════════════════════════════════════════════════════════════

class TradeStateV2(Enum):
    UNPROVEN = "UNPROVEN"
    IMPULSE = "IMPULSE"
    DIGESTION = "DIGESTION"
    CHOP = "CHOP"
    FAILURE = "FAILURE"
    PANIC = "PANIC"


class ExitIntent(Enum):
    HOLD = "HOLD"
    EXIT_A = "EXIT_A"
    EXIT_B = "EXIT_B"
    EXIT_C = "EXIT_C"
    EXIT_ALL = "EXIT_ALL"


@dataclass(frozen=True, slots=True)
class ExitFeatures:
    direction: str
    regime: Regime
    regime_score: float
    minutes_since_930: float
    time_in_trade_s: float
    pnl_pct: float
    realizable_pnl_pct: float
    max_pnl_pct: float
    retain_ratio: float
    since_peak_min: float
    trough_since_peak_pnl_pct: float
    pullback_reclaim_ratio: float
    minutes_since_trough: float
    five_min_bars: int
    five_min_structure_ready: bool
    five_min_structure_intact: bool
    five_min_structure_break: bool
    five_min_reclaim_strength: float
    five_min_structure_level: float
    opening_drive_pct: float
    opening_reclaim_ratio: float
    opening_structure_break: bool
    opening_thesis_intact: bool
    opening_bad_streak: int
    roc_10s: float
    roc_30s: float
    acceleration: float
    gap_pct: float
    flow_pct_2m: float
    flow_pct_today: float
    flow_volume_ratio: float
    session_volume_ratio: float
    option_flow_pct: float
    option_flow_pct_today: float
    atm_iv: Optional[float]
    atm_gamma: Optional[float]
    atm_iv_change_5m_pct: float
    spread_pct: float
    bid: float
    tape_live: bool
    option_flow_live: bool
    hard_floor_pct: float
    trade_proven: bool


@dataclass(frozen=True, slots=True)
class PolicyScores:
    support: float
    failure: float
    liquidity: float


@dataclass(frozen=True, slots=True)
class ExitDecision:
    state: TradeStateV2
    scores: PolicyScores
    a: ExitIntent
    b: ExitIntent
    c: ExitIntent
    reason_a: str = ""
    reason_b: str = ""
    reason_c: str = ""


# ═══════════════════════════════════════════════════════════════
# Market data snapshot (typed replacement for dict state)
# ═══════════════════════════════════════════════════════════════

@dataclass(slots=True)
class MarketSnapshot:
    """Mutable market state snapshot. Updated in-place, no dict overhead."""
    tsla_bid: float = 0.0
    tsla_ask: float = 0.0
    tsla_mid: float = 0.0
    tsla_last: float = 0.0
    tsla_open: float = 0.0
    flow_pct_2m: float = 50.0
    flow_pct_today: float = 50.0
    option_flow_pct: float = 50.0
    option_flow_pct_today: float = 50.0
    session_volume_ratio: float = 1.0
    atm_iv: float = 0.0
    atm_gamma: float = 0.0
    minutes_since_open: float = 0.0
    regime: Regime = Regime.CHOPPY
    regime_score: float = 0.0
    book_prob: float = 0.0  # L2 book model: P(price goes up in 60s)
