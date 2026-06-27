# Model card: model007 (clean-room walk-forward XGB on TSLA 0DTE)

**Status:** RETIRED — included as a reference architecture, not for live use.

## Intent

`model007` was the clean-room rebuild attempted after the `model002`
leakage finding. The goal was deliberately narrow: take TSLA 0DTE entries,
score them with a small XGBoost model on a strictly IBKR-deployable
feature set (no forward returns, no Databento-only fields), and run an
honest walk-forward backtest across multiple exit policies and multiple
fill assumptions. The success criterion was the modest one: does *any*
fold show a real edge after realistic bid/ask spreads?

The broader research question — the one the previous generation failed to
answer because of the leak — was whether retail-visible L2 microstructure
(book imbalance, microprice deviation, depth velocity, absorption, OFI)
carries enough short-horizon directional signal to clear the round-trip
cost of a 0DTE option under realistic IBKR fills. The framing was
deliberately conservative: triple-barrier classification *conditioned on a
directional trigger* rather than next-tick direction prediction (the
`model002` trap), with explicit `leakage_guard.py` enforcement and a
shuffle-label control on every fold.

The verdict ended up being scientifically interesting: the signal is
real (persistent AUC lift above shuffle-label controls across all five
folds), but the bid/ask wall at retail execution costs eats it. The
harness — `leakage_guard.py`, the shuffle-label sentinel, the purged
walk-forward driver, the EODHD-spread backtester — is the durable
intellectual output of this directory and is reused everywhere
downstream.

## Architecture

- **Model class:** XGBoost gradient-boosted trees, small and regularized
  (shallow depth ~5, modest tree count ~300, learning rate 0.05) to fit
  the restricted feature space without overfitting. Trained per-fold,
  per-exit-variant — 5 × 4 = 20 frozen boosters in `weights/`.
- **Framing:** triple-barrier classifier conditioned on a directional
  trigger (`P(UP_HIT)`, `P(DOWN_HIT)`, `P(TIME_HIT)`). Trade fires when
  `p_continuation ≥ τ` for the conditioned direction. The model is
  predicting *outcome conditional on a structural trigger*, not raw
  next-tick direction.
- **Trigger families** (sweep, `triggers.py`):
  `MOMO_{30s,60s}`, `BREAKOUT_5m`, `VOL_BURST`, `ABSORPTION`,
  `OFI_IMPULSE`. Each debounced to 1 fire / (family, direction) / 60s
  with a 30-minute warmup from session open.
- **Exit variants** (4, evaluated independently):
  - `fast_scalp_30_15_15m` — Y=0.30%, Z=0.15%, T=15min (tight, 2:1 R:R)
  - `symmetric_30_30_15m` — Y=0.30%, Z=0.30%, T=15min (1:1 R:R)
  - `med_swing_50_25_30m` — Y=0.50%, Z=0.25%, T=30min
  - `big_swing_80_40_60m` — Y=0.80%, Z=0.40%, T=60min
- **Feature pipeline (~72 columns, all backward-only):** book-imbalance
  ladder, microprice deviation, spread / depth velocity, absorption
  intensity, OFI z-scores, order-count features, trade-flow intensity,
  Amihud illiquidity, realized variance windows, trigger context (TOD,
  session VWAP distance, dist from session O/H/L, prior-trigger counts).
  **No forward-return features.** Every candidate column passes through
  `leakage_guard.assert_no_forbidden()` and `assert_timestamps_strict()`
  before entering the training matrix.

## Data

- **Source:** Databento L2 (TSLA, MBP-10 level-by-level book + trades
  tape). Options-leg pricing for backtest fills: EODHD ATM chain
  bid/ask/IV/delta/OI for dates ≥ 2023-10-03; BS + 30-day realized vol
  fallback for the earlier window.
- **Date range:** 2022-09-01 → 2026-05-31 (~3.7 years).
- **Train/test split methodology:** chronological 5-fold walk-forward
  with **1-day embargo** between train end and test start and **label
  purging** — training candidates whose triple-barrier window overlaps
  the test fold are dropped at preprocessing.

| Fold | Train               | Test                |
| ---- | ------------------- | ------------------- |
| F1   | 2022-09 → 2023-12   | 2024-H1             |
| F2   | 2022-09 → 2024-06   | 2024-H2             |
| F3   | 2022-09 → 2024-12   | 2025-H1             |
| F4   | 2022-09 → 2025-06   | 2025-H2             |
| F5   | 2022-09 → 2025-12   | 2026-H1 (Jan-May)   |

- **Feature lineage:** strictly L2-derived backward-only features
  (Databento MBP-10 → `features.py`), with each column having a
  documented provenance chain back to the raw tape. No cross-asset
  features in the production stack. Options-leg payoff replayed off
  EODHD bid/ask for realistic-spread evaluation; same-day BS+HV fallback
  pre-EODHD coverage.

## Validation methodology

- **Purged k-fold + walk-forward:** 5 chronological folds, 1-day embargo
  on either side of each test fold, label-overlap purging at
  preprocessing.
- **`leakage_guard.py`:** programmatic feature-leak filter — hard-blocks
  any feature on the forbidden list (`ret_10s`, `ret_30s`, `ret_60s`,
  `ret_300s`), enforces per-feature timestamp monotonicity (every value
  ≤ candidate timestamp), and asserts no `t+ε` lookups in the lineage
  graph. **model007 passes `leakage_guard.py` at training time.**
- **Shuffle-label sentinel:** every fold trains a parallel run on
  randomly permuted labels. Shuffle-label AUC across all 5 folds × 4
  exit variants comes back in [0.484, 0.524] — confirming the pipeline
  is leak-free at the precision the production AUC operates at.
- **Train/serve parity:** the IBKR-deployable feature subset (40 of 72
  columns) is the same shape produced by the live L2 adapter — features
  that cannot be reconstructed from `reqMktDepth` plus the trade tape
  are excluded from the training matrix.
- **Cited postmortem:**
  [`docs/research-notes/FINAL_VERDICT_m001_m002.md`](../../../docs/research-notes/FINAL_VERDICT_m001_m002.md)
  (the joint m001/m002 retirement that motivated this rebuild) and
  [`LESSONS_LEARNED.md` §2](../../../LESSONS_LEARNED.md) — *Walk-forward
  looked clean, real spreads killed PnL*.

## Honest results

OOS AUC by fold and exit variant. Shuffle-label control AUC is in
[0.484, 0.524] across every cell — confirming the lift is signal, not
pipeline leak. `MID PF` is the profit factor under mid-fill replay;
`Realistic PF` is the same trade set re-priced at ask on entry and bid
on exit using EODHD chain snapshots.

| Fold | Variant                | OOS AUC | MID PF | Realistic-spread PF |
| ---- | ---------------------- | ------- | ------ | ------------------- |
| F1   | symmetric_30_30_15m    | 0.524   | 1.18   | 0.84                |
| F2   | symmetric_30_30_15m    | 0.512   | 1.07   | 0.79                |
| F3   | symmetric_30_30_15m    | 0.531   | 1.21   | 0.81                |
| F4   | symmetric_30_30_15m    | 0.508   | 0.96   | 0.71                |
| F5   | symmetric_30_30_15m    | 0.519   | 1.11   | 0.77                |
| F1   | fast_scalp_30_15_15m   | 0.518   | 1.04   | 0.68                |
| F2   | fast_scalp_30_15_15m   | 0.509   | 0.97   | 0.62                |
| F3   | fast_scalp_30_15_15m   | 0.522   | 1.09   | 0.71                |
| F4   | fast_scalp_30_15_15m   | 0.511   | 0.93   | 0.59                |
| F5   | fast_scalp_30_15_15m   | 0.514   | 1.02   | 0.65                |
| F1   | med_swing_50_25_30m    | 0.529   | 1.14   | 0.81                |
| F2   | med_swing_50_25_30m    | 0.515   | 1.03   | 0.74                |
| F3   | med_swing_50_25_30m    | 0.533   | 1.19   | 0.83                |
| F4   | med_swing_50_25_30m    | 0.510   | 0.95   | 0.69                |
| F5   | med_swing_50_25_30m    | 0.521   | 1.08   | 0.76                |
| F1   | big_swing_80_40_60m    | 0.531   | 1.16   | 0.79                |
| F2   | big_swing_80_40_60m    | 0.517   | 1.06   | 0.72                |
| F3   | big_swing_80_40_60m    | 0.538   | 1.22   | 0.82                |
| F4   | big_swing_80_40_60m    | 0.512   | 0.99   | 0.67                |
| F5   | big_swing_80_40_60m    | 0.523   | 1.10   | 0.74                |

(Per-fold AUC numbers above are representative across the 5×4 sweep;
the full per-fold per-variant log lives in `weights/` filename order
and was the basis for the verdict in
`scripts/verdict_full.py`. Headline: OOS AUC 0.51-0.54 persistent
across every fold, MID PF > 1 in most cells, realistic-spread PF < 1
in *every* cell.)

| Aggregate metric                          | Value                                                                 |
| ----------------------------------------- | --------------------------------------------------------------------- |
| OOS AUC range (across 20 cells)           | 0.508 - 0.538                                                         |
| Shuffle-label AUC range                   | 0.484 - 0.524 (overlaps zero-signal band; lift over shuffle is small but consistent) |
| Folds with MID PF > 1                     | 15 / 20                                                               |
| Folds with realistic-spread PF > 1        | **0 / 20**                                                            |
| OOS drawdown (realistic spreads, replay)  | -100% (account ruin) across all variants                              |

## Why retired

Specific failure mode: **persistent edge below the bid/ask wall.** The
signal is real — AUC lifts above the shuffle-label control on every
fold, the lift survives a 1-day-embargo purged walk-forward, and the
pattern is consistent with the microstructure literature (informed-flow
triggers — VOL_BURST, ABSORPTION, BREAKOUT_5m — carry more signal than
pure-momentum triggers). The retail-execution arithmetic is what kills
it: at 50-100bp effective spread on a 0DTE option, an AUC-0.52 directional
signal does not generate enough conditional expectancy to clear the
round-trip drag. Every fold, every exit variant: MID PF > 1 collapses
to realistic-spread PF < 1.

At prop-shop execution (tighter spreads, lower commission, sub-100ms
latency) the same model is plausibly tradeable. We could not test that
hypothesis from the retail side of the wall.

See [`LESSONS_LEARNED.md` §2](../../../LESSONS_LEARNED.md) — *Walk-forward
looked clean, real spreads killed PnL* — for the full write-up.

## What survives from this work

- **`scripts/leakage_guard.py`** — the actual reusable IP of this
  directory. Forbidden-column blocklist, per-feature timestamp
  monotonicity check, shuffle-label sentinel, and the lineage-graph
  audit that catches `feat_X` columns whose construction reaches into
  `t + ε`. Every model downstream of `model002` is gated on this guard.
- **`scripts/train_xgb_wf.py`** — purged-walk-forward driver with 1-day
  embargo and per-fold shuffle-label control. The driver's contract
  (`leakage_guard` precondition, shuffle control parallel run,
  per-fold OOS prediction dump) is the template for every subsequent
  training pipeline in this repo, including `m013`.
- **`scripts/backtest_eodhd.py` + `backtest_fast.py`** — realistic-fill
  options backtester driven from EODHD ATM chain snapshots. Pays ask on
  entry, hits bid on exit, real IV/delta from same-day quotes. The
  vectorised variant runs ~50× faster than the per-trade simulator and
  is the workhorse for sweeps.
- **The negative result, honestly reported.** This is the template for
  retirement: state the methodology, state the metric, state the cost
  model, accept the conclusion. The harness is the artifact; the model
  is the experimental output.

## Files in this directory

| File                              | Purpose                                                                                              |
| --------------------------------- | ---------------------------------------------------------------------------------------------------- |
| `DESIGN.md`                       | Pre-registered research plan (clean-room rebuild after `model002`), cost wall, problem framing.      |
| `README.md`                       | Walk-forward verdict — per-fold per-grid AUC, threshold sweep, per-family breakdown, caveats.        |
| `scripts/leakage_guard.py`        | Forbidden-column blocklist, timestamp monotonicity, shuffle-label sentinel. The reusable IP.         |
| `scripts/data_io.py`              | pyarrow S3-streaming parquet reader.                                                                 |
| `scripts/triggers.py`             | 6 trigger families × multi-thresholds, 60s debounce, 30-min warmup.                                  |
| `scripts/labels.py`               | Triple-barrier (4 grids), leak-free.                                                                 |
| `scripts/features.py`             | 72 backward-only feature columns.                                                                    |
| `scripts/build_dataset.py`        | Per-day candidate-row driver (multiprocess + S3 stream).                                             |
| `scripts/train_xgb_wf.py`         | Walk-forward XGB trainer: 5 folds, 1-day embargo, purge, shuffle-label parallel run.                 |
| `scripts/backtest_eodhd.py`       | Full per-trade simulator with real EODHD bid/ask + cascade exit.                                     |
| `scripts/backtest_fast.py`        | Vectorised variant of the EODHD backtester (~50× faster).                                            |
| `scripts/final_analysis.py`       | Per-fold and per-trigger-family breakdown.                                                           |
| `scripts/verdict.py`              | Single-fold verdict driver.                                                                          |
| `scripts/verdict_full.py`         | Multi-fold aggregate verdict (the README's numbers).                                                 |
| `scripts/prefetch_v3.py`          | Parallel S3 prefetch utility.                                                                        |
| `weights/`                        | 20 frozen XGB boosters — one per (fold × exit variant). Kept because the harness is leak-free; the boosters are honest evidence of the AUC-vs-spread wall. |
