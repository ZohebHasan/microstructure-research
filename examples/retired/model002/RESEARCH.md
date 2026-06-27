# Model 002 — Continuation Research Plan

**Status:** Active research, started 2026-05-11. No production code yet.

## Thesis

If TSLA's L2 microstructure makes the price move in one direction over a short
window, can we predict that the move *continues* in the same direction over the
next 15–60 minutes? If yes, buying 0DTE calls (after up-move) or puts (after
down-move) at the moment continuation is signaled should be EV-positive.

This is structurally different from model 001 (which scores a one-shot "trade
today / which side" decision in the 9:45–10:04 window). Model 002 trades the
*ongoing* trend, can fire any minute it sees the signal, and may fire multiple
times per day.

## Independence from model 001 (validation gate)

Same data pipe, completely separate decision system. Independence will be
enforced not by carving out time windows but by an empirical correlation gate:

**Gate:** the rolling 30-day Pearson correlation between model 002's
daily PnL and model 001's daily PnL must be **< 0.30** on the validation
period. If correlation is higher than that, the model is just a re-skin of
model 001 and doesn't count as an independent strategy.

## Available data (inventoried 2026-05-11)

| Source | Span | Size | Purpose |
|---|---|---|---|
| `s3://.../data/book_features_labeled/` | 2020-01-02 → 2026-04-09 (1,559 days) | ~524 MB | Per-day L2 event-level features + forward labels |
| `s3://.../data/book_features_v2/` | same span | ~11 GB | Same features, raw (more events per day) |
| `s3://.../data/daily_direction_dataset.parquet` | same span | 470 KB | Day-level aggregates + `y_bull` / `y_total_ret` |
| `s3://.../data/l2_minute_features.parquet` (on server) | recent | 94 MB | Minute-resampled L2 features |
| `s3://.../data/mega_labels_v1.pkl` | 2020–2026 | 264 MB | Option-move labels (computed before option data was lost) |
| `s3://.../data/labels_1pct_30min.pkl` | same span | 11 MB | Binary "option moved +1% in 30 min" labels |
| Trading server `runtime/datasets/{stk,l2}/` | 2026-05-04 → today | <1 MB | Live capture, growing daily |

### Feature schema (`book_features_labeled`)

58 columns per L2 event:

- **Time/price (2)**: `timestamp` (10ms units), `price`
- **Imbalance (8)**: `imb_{1,3,5,10}`, `imb_weighted_{5,10}`, `imb_delta_{5,10}s`
- **Walls (6)**: `bid_wall_{size,dist}`, `ask_wall_{size,dist}`, `wall_imbalance`, `wall_count_ratio`
- **Spread (4)**: `spread_bps`, `spread_vs_avg`, `spread_trend`, `spread_percentile`
- **Depth dynamics (4)**: `bid/ask_depth_velocity`, `depth_accel`, `tick_pressure`
- **Absorption (4)**: `bid/ask/net_absorption`, `absorption_intensity`
- **Book structure (6)**: `bid/ask_levels`, `bid/ask_level_density`, `top_heaviness`, `book_depth_ratio`
- **Order flow (15)**: top-1 orders, count imbalance, avg order sizes, concentration, add/cancel rates, aggressor imbalance, large-trade ratio, arrival rate, size trend, intensity
- **Returns (4)**: `ret_{10,30,60,300}s` (trailing)
- **Forward (4)**: `fwd_max_up_pct`, `fwd_max_down_pct`, `fwd_close_pct`, `momentum_label`

The `momentum_label` is model 001's existing target. **Model 002 will NOT reuse
it** — we define our own continuation labels (see below).

### Raw option data

**Not available.** Polygon subscription is gone; previous Claude wrote option
backfill to a gitignored path that has since been wiped. This is fine because:

- All ML inputs are L2/stock features (no model trains on option ticks today)
- Backtests will approximate option P&L from underlying move × delta - theta decay
- Live trading picks 0DTE ATM via IBKR at inference, same as model 001

## Continuation label (model 002 target)

Continuation = "after a triggering move in direction D, does TSLA continue at
least X% in direction D over horizon H without first retracing more than Y%?"

We will try **three horizon variants** in parallel and pick by validation AUC:

| Variant | Trigger (looking back) | Target (looking forward) | Stop (invalidator) |
|---|---|---|---|
| **15-min continuation** | ≥0.20% move in last 5 min | ≥0.30% additional in next 15 min, same dir | First adverse 0.20% from trigger price |
| **30-min continuation** | ≥0.30% move in last 10 min | ≥0.50% additional in next 30 min, same dir | First adverse 0.30% from trigger price |
| **60-min continuation** | ≥0.50% move in last 20 min | ≥0.80% additional in next 60 min, same dir | First adverse 0.40% from trigger price |

Labels are computed from the `price` series in `book_features_labeled` — no
option data needed.

## Strategies to test (matrix mode)

Six first-pass strategy classes. Each is a pluggable function in
`tools/model002_strategies.py` that takes `(features, current_index)` and
returns `("long" / "short" / None, confidence)`.

| ID | Class | How it signals |
|---|---|---|
| S1 | Pure momentum | Trailing return above threshold |
| S2 | Momentum + volume confirmation | S1 + `trade_intensity` > session median |
| S3 | Order-flow imbalance | `imb_weighted_10` × `book_tick_pressure` above threshold |
| S4 | Breakout | Price breaks N-min high/low, no wall against |
| S5 | Absorption-fade-then-go | `net_absorption` exhausts, then trade direction of exhaustion |
| S6 | ML-trained XGBoost | New XGBoost on full L2 feature set, target = continuation label |

S6 is the "ML" arm. S1–S5 are rule-based and give us a sanity floor — if S6
doesn't significantly beat S1–S5 on walk-forward, the ML add isn't worth the
complexity.

## Exit logic (matrix mode)

Each strategy is paired with all three exits:

| ID | Exit |
|---|---|
| E1 | Fixed time (entry + H minutes, where H matches the label horizon) |
| E2 | Trailing stop (% pullback from MFE) |
| E3 | Signal-still-on (exit when the entry signal goes flat or flips) |

So 6 strategies × 3 exits × 3 label horizons = **54 strategy variants** in the
first sweep. The matrix runs in one job; we keep the top-by-Sharpe to expand on.

## Validation methodology

Strict walk-forward, no peeking:

| Slice | Span | Use |
|---|---|---|
| Train | 2020-01-02 → 2023-12-31 | Fit strategy parameters + ML |
| Validation | 2024-01-01 → 2025-06-30 | Pick winning variants |
| Hold-out | 2025-07-01 → 2026-04-09 | Single final score, no further tuning |

For each surviving variant, run a Monte Carlo with path permutation (NOT
bootstrap-with-replacement — the latter inflates the right tail) over the
hold-out slice. Report MC median, p5, p95, % losing paths.

### Pass gates (all must clear)

1. **Hold-out Sharpe** ≥ 0.8
2. **MC % losing paths** ≤ 5%
3. **Max drawdown** ≤ 30% over hold-out
4. **Correlation with model 001 daily PnL** ≤ 0.30
5. **WR ≥ 50%** OR (WR ≥ 45% AND avg-win / avg-loss ≥ 1.4)
6. **Trades per day** between 0.3 and 10 (sanity — must trigger enough to be useful, but not so much that execution drag kills it)

## Execution model in backtest

Identical assumptions to model 001's audited stack so PnL is directly
comparable:

- Slippage per leg: 0.10% + 0.05% × (n/100) of mid
- Commission: $0.65 per contract
- Option P&L approximation: `(delta_at_entry × stock_move) - (theta_at_entry × minutes_held / 390)`
- Delta/theta estimated from a constant-vol BSM with σ = 30-day TSLA HV at entry
- Realistic but **NOT exact** — final paper-trading stage replaces this with real fills

## Open questions

1. Does the L2 signal that powers model 001 (imb_weighted_10, walls, pressure)
   work outside the 9:45–10:04 window, or is that window special?
2. Are there time-of-day windows where continuation is meaningfully stronger
   (e.g. power hour 15:00–15:55)? Build an intraday WR heat-map.
3. Is the 30-min horizon better than 15-min or 60-min? Each has different
   theta-drag profile in option pricing.
4. Does the cascade-style exit from model 001 transplant to continuation, or
   does continuation need a different exit?

## Phased plan

| Phase | Work | Output | Compute |
|---|---|---|---|
| **P0** | Schema + research plan | this doc | done |
| **P1** | Local sample (10 days) + backtest engine + 6 rule-based strategies | First WR numbers across S1–S5 × E1–E3 | local, 30 min |
| **P2** | Full data pull (1,559 days) + label computation | Local cache + labeled events | S3 download, 30 min |
| **P3** | Train XGBoost (S6) on continuation labels | Validation AUC | local CPU, ~30 min |
| **P4** | Full backtest sweep (54 variants × 6 years) | Ranked variants | local, ~1 hour |
| **P5** | Walk-forward + MC on top 5 | Final numbers | local, ~1 hour |
| **P6** | Productionize winner | `project003/models/model002/{entry_scanner,exit_tracker,scheduler}.py` | code, ~half day |
| **P7** | Paper trade 30 days | Live fill data vs backtest | live |
| **P8** | Live with kill switches | Real PnL | live |

## What we explicitly will NOT do

- Reuse model 001's v1/mega weights (would couple us; correlation gate would fail)
- Use the 9:45–10:04 window as a hard filter (orthogonality comes from signal, not timing)
- Buy a Polygon subscription before P5 (no data spend until a candidate clears walk-forward)
- Touch live trading until paper has 30+ days of fills

## Files (planned layout)

```
project003/models/model002/
  RESEARCH.md                  (this file)
  IDEA.md                      (legacy, will keep as origin doc)
  __init__.py                  (empty until P6)

tools/
  model002_backtest_engine.py  (P1) replay engine + plugin interface
  model002_strategies.py       (P1) the 6 strategy classes
  model002_labels.py           (P2) continuation label computer
  model002_train_xgb.py        (P3) XGBoost trainer
  model002_walkforward.py      (P5) WF + MC harness
  model002_results.md          (P5) ranked variants + final picks
```
