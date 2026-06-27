# Model001 — Intraday Swing Break with L2 Regime Filter

## Core Idea
Detect intraday swing break patterns on TSLA minute bars, filter with a
day-level volatility regime classifier and a 5-day trend direction+strength
gate, then execute via a distributed basket order across 9 slightly-OTM
option strikes. Exit via a tuned profit-lock state machine borrowed from
model001 but with parameters calibrated to this signal.

## Architecture (end-to-end)

```
 Stock bars ──► IntradaySwingScanner ──► SwingBreakSignal
                                             │
            ┌────────────────────────────────┤
            ▼                                 ▼
   DayRegimeClassifier               5-day Trend Gate
    (z-score >= 0)             (direction + abs >= $5)
            │                                 │
            └─────────┬───────────────────────┘
                      ▼
             [all gates passed]
                      │
                      ▼
         construct_basket (9 strikes)
                      │
                      ▼
         Model001Engine ──► broker.submit
                      │
                      ▼
    profit_lock_exit_v2 (per-leg state machine)
                      │
                      ▼
         TradeResult + skim to SPY savings
```

## Components

| File | Role |
|---|---|
| `config.py` | All parameters as a frozen dataclass |
| `classifier.py` | DayRegimeClassifier — rule-based z-score on 4 features |
| `entry_scanner.py` | IntradaySwingScanner — stateful swing break detector |
| `trend_gate.py` | 5-day trend direction + strength gate |
| `basket.py` | construct_basket — 9-strike distribution + slippage model |
| `exit_tracker.py` | profit_lock_exit_v2 — tuned profit-lock state machine |
| `savings.py` | TIERED_LIGHT profit skim + SPY auto-compound |
| `algo_engine.py` | Model001Engine — central orchestrator |
| `scheduler.py` | Model001Scheduler — runs engine in backtest or live mode |

## Key differences from model001

| | Model001 | Model001 |
|---|---|---|
| Signal | AM window day classifier | Intraday swing breaks |
| Direction | Long only | Long + short (trend-gated) |
| Entry window | 10:20-10:50 ET (tight) | 10 min – 4 hours after open |
| Trades per day | 1 | up to 10 (5/side) |
| Order structure | Single strike | 9-strike distributed basket |
| Exit engine | profit_lock, model001 params | profit_lock_v2, retuned params |
| Day filter | XGBoost on 27 features | rule-based z-score on 4 features |
| Annual compound (backtest) | ~17× typical year | ~$307K median per 6-mo fold |

## Current performance (4-fold walk-forward, 2024-01 → 2026-04)

```
fold           test window            final
────────────────────────────────────────────
fold_1         2024 H2               $366,010
fold_2         2025 H1 (bull)        $593,743
fold_3         2025 H2               $248,766
fold_4         2026 Q1 (bear)        $18,018
────────────────────────────────────────────
mean                                  $306,634
median                                $307,388
sum                                 $1,226,537
```

All folds positive. Worst fold is a 6× return during a -21% TSLA bear. Best
fold is an outlier lucky-draw in a bull rally.

## Known gaps

1. **Pre-2024 regimes untested** — no option data before 2024-01. Need Polygon
   Options Advanced ($199 for one month) to validate against 2022 bear.
2. **Single ticker** — not yet tested on NVDA / AAPL / SPY.
3. **Real execution slippage** — modeled at 0.2% stealth basket, unverified in
   live trading.
4. **Full stop-out cluster** — 18% of trades hit stop_loss on all 3 legs. Hard
   to predict without more data.

## Status

Research complete on 2024-2026 data, fully wired end-to-end through
`Model001Engine` + `Model001Scheduler`. Ready to:
- Run backtests via `Model001Scheduler.run_backtest()`
- Extend to live trading by implementing `run_live()` wiring to broker + market_stream

Live integration into `app.py` is the next step. The engine itself is
complete and deterministic — all I/O is abstracted behind callbacks.
