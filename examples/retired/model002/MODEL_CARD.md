# Model Card: model002 (XGB ensemble + cascade exit)

> **STATUS: RETIRED** — included as a research/educational reference, not for live use.

## Intent

`model002` was an XGBoost ensemble built to score TSLA 0DTE option entry signals
using Level 2 order-book microstructure features. The full production stack
combined an entry scorer with a multi-stage *cascade exit* (multiple take-profit
ladders, trailing logic, and a hard time stop). It was intended to run as a
fully automated intraday strategy on a single underlying (TSLA), targeting
high win rate on short-duration options trades.

## Data

- **Underlying:** TSLA (single-name, single-DTE — 0DTE options only).
- **Bar / event data:** Databento L2 historical (MBP-10) used to reconstruct
  the order book; resampled to fixed-interval bars and microstructure events.
- **Options pricing:** Polygon.io aggregates for historical option mid /
  trade prints; later cross-checked against EODHD bid/ask quotes for
  realistic spread modelling.
- **Date range:** rolling multi-year TSLA history; training and "OOS"
  windows split chronologically.
- **Feature pipeline:** book-imbalance, queue dynamics, microprice drift,
  realized volatility windows, and a family of forward-return features
  (`ret_60s`, `ret_120s`, `ret_300s`, ...).
  **`ret_300s` was included as an input feature.** This is the leak.

## Methodology

- **Model class:** XGBoost gradient-boosted trees, ensembled across several
  horizons and direction-conditioned heads, with a cascade-exit overlay
  (`cascade_exit.py`) for trade management.
- **Hyperparameters:** standard XGB grid (depth ~6, learning rate ~0.05,
  several hundred trees per head), tuned on the in-sample window.
- **Validation methodology used at the time:** simple chronological train /
  OOS split with backtest replay using the cascade exit.
- **Validation methodology NOT used (the gap):** no purged k-fold, no
  embargo around the label horizon, no shuffle-label smoke test, and
  no leakage guard checking that features did not encode the label
  horizon. This omission is exactly what allowed `ret_300s` to be used
  as an input while the label was also derived from forward returns
  in the same horizon.

## Reported metrics (honest)

| Metric | Value | Notes |
|---|---|---|
| OOS WR (originally reported) | ~~93.8%~~ | **Tainted by lookahead leak via `ret_300s`.** Do not cite. |
| OOS WR (clean re-run) | ~51% | Indistinguishable from chance once `ret_300s` and other forward-return features are removed and IBKR-deployable features only are kept. |
| OOS PF (clean, with realistic spreads) | < 1 | Negative expectancy under EODHD bid/ask fills. |
| OOS AUC (clean) | ~0.50 | No measurable discriminative power. |
| Live result | n/a — retired before sustained live deployment | Briefly paper-traded; never validated as a real edge. |

## Why retired

Specific failure mode: **train/serve skew + lookahead leakage.**

- `ret_300s` (forward 5-minute return) was present in the training feature
  set. The label was also tied to forward returns over a similar horizon.
  The model effectively learned the label.
- When the feature set was restricted to features that can actually be
  computed in real time from the IBKR feed (no forward returns, no
  Databento-only fields), the clean OOS win rate collapsed to ~51% and
  PF dropped below 1.
- Realistic option spreads (EODHD bid/ask) confirmed negative expectancy.

See `LESSONS_LEARNED.md` **§1 — Lookahead leakage via forward-return
features** for the full write-up.

## What to learn from this

- **Architecture pattern:** the engine integration is still a useful
  reference — an entry scorer feeding a state-machine exit (cascade) with
  per-trade lifecycle hooks is a clean separation worth studying.
- **Validation method (anti-pattern):** this model is the canonical
  example in this repo of why a single chronological OOS split is not
  enough. Without a leakage guard and a shuffle-label sanity check, a
  model can post a 93.8% win rate that is pure leak.
- **Failure-mode example:** "the feature set silently contains the
  label." Once you have seen this once, you build `leakage_guard.py`
  (see `model007/`) and never trust raw forward-return features again.

## Do NOT use this for live trading

This model has no demonstrated edge. The reported win rate was an
artifact of lookahead leakage. The trained weights have been **deleted**
from this repository because they encode the leaked signal and could
mislead a reader who naively loaded them. Do not attempt to reconstruct
or run them against live data.

## Files

| File | Purpose |
|---|---|
| `__init__.py` | Package marker. |
| `scheduler.py` | Time-of-day scheduler that armed/disarmed the entry scorer around the RTH session. |
| `cascade_exit.py` | Multi-stage exit state machine (TP ladders, trail, hard time stop). |
| `xgb_scorer.py` | XGBoost ensemble loader + per-bar scoring interface. |
| `constants.py` | Thresholds, horizons, and exit parameters. |
| `RESEARCH.md` | Original research notes (kept for honesty — predates the leak discovery). |
| `RESULTS.md` | Original reported results (kept for honesty — contains the tainted 93.8% number). |
| `RETIRED.md` | Retirement notice with pointer to the leak finding. |

**Note:** the XGBoost weight files (`xgb_*.json`) have been **deleted**
because they were trained with the leaked feature set. Do not use any
cached or pre-deletion copies — they will not generalize and will
mislead anyone reading their backtest output.
