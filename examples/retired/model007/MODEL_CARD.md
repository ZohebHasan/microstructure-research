# Model Card: model007 (clean-room walk-forward XGB on TSLA 0DTE)

> **STATUS: RETIRED** — included as a research/educational reference, not for live use.

## Intent

`model007` was the *clean-room rebuild* attempted after the `model002`
leakage finding. The goal was deliberately modest: take TSLA 0DTE option
trades, score entries with a small XGBoost model on a strictly
IBKR-deployable feature set, and run an honest walk-forward backtest
across multiple exit policies. The success criterion was simply
"does any fold show a real edge after realistic spreads?" — not a
specific PnL target.

## Data

- **Underlying:** TSLA (single-name, 0DTE options only).
- **Bar / event data:** L2 reconstruction from Databento, downsampled to
  bar features that are reproducible in real time from the IBKR L1/L2
  feed.
- **Options pricing:** EODHD bid/ask quotes (real spreads) for all
  fills in the backtest — no mid-fill optimism.
- **Date range:** multi-year TSLA history, split into walk-forward folds.
- **Feature pipeline:** restricted to features computable live from
  IBKR (order-book imbalance, microprice deviation, short-window
  realized vol, trade intensity, etc.). **No forward-return features.**
  Every candidate feature passes through `leakage_guard.py` before
  being added to the training matrix.

## Methodology

- **Model class:** XGBoost gradient-boosted trees, small / regularized
  (shallow depth, modest tree count) to fit within the limited
  feature space without overfitting.
- **Validation methodology (the actual point of this model):**
  - **Leakage guard:** `leakage_guard.py` programmatically rejects any
    feature whose name, lineage, or rolling correlation with the label
    horizon suggests it could be encoding future information.
  - **Shuffle-label smoke test:** training on shuffled labels must
    produce AUC ≈ 0.50. If a "clean" run beats chance on shuffled
    labels, the pipeline is leaking — full stop.
  - **Purged k-fold + walk-forward:** chronological folds with an
    embargo around the label horizon so a single forward window cannot
    leak across the train/test boundary.
  - **5 folds × 4 exit variants** evaluated independently:
    - `fast_scalp_30_15_15m` — tight TP/SL, 15-minute cap.
    - `symmetric_30_30_15m` — symmetric TP/SL, 15-minute cap.
    - `med_swing_50_25_30m` — wider TP, tighter SL, 30-minute cap.
    - `big_swing_80_40_60m` — wide TP/SL, 60-minute cap.
  - **Fills:** EODHD bid/ask spread applied on entry and exit, no
    mid-fill assumption.

## Reported metrics (honest)

| Metric | Value | Notes |
|---|---|---|
| OOS AUC (per fold, per exit variant) | 0.51 – 0.54 | Marginally above chance, not stable across folds. |
| Shuffle-label AUC | ~0.50 | Pipeline confirmed leak-free. |
| OOS WR | ~chance after spread cost | Any apparent edge disappears under EODHD bid/ask. |
| OOS PF (realistic spreads) | < 1 in every fold and every exit variant | Negative expectancy across the board. |
| OOS drawdown | -100% (account ruin) in replay across every variant | Confirms there is no extractable edge here. |

## Why retired

Specific failure mode: **no edge survives realistic transaction costs.**

- The leakage guard and shuffle-label test both pass — the pipeline is
  clean. That is the good news.
- The bad news is that once forward-return features are removed and only
  IBKR-deployable signals remain, the AUC ceiling is roughly 0.52.
- A 0.52 AUC signal cannot pay for 0DTE option bid/ask spreads. Every
  fold, every exit variant, PF < 1 and the equity curve goes to zero.

See `LESSONS_LEARNED.md` **§2 — Edge must clear realistic transaction
costs** for the full write-up.

## What to learn from this

- **The harness itself is the IP.** `leakage_guard.py` plus the
  shuffle-label smoke test plus the purged-k-fold + walk-forward driver
  is the actual reusable artifact in this directory. It is what makes
  honest answers possible. Anyone building a quant research pipeline
  should have these three pieces from day one.
- **Negative result, honestly reported.** This is the template for how
  to retire a strategy: state the validation method, state the metric,
  state the cost model, and accept the conclusion.
- **Validation method (anti-pattern, avoided here):** the model002
  failure mode (single chronological split, no shuffle-label test) is
  the explicit thing this harness is designed to prevent.

## Do NOT use this for live trading

The model has no demonstrated edge after realistic spreads. Replaying
any of the four exit variants on out-of-sample data leads to ruin.
Do not deploy.

## Files

| File | Purpose |
|---|---|
| `leakage_guard.py` | Programmatic feature-leak filter (rejects forward-return / label-correlated features). The reusable IP of this directory. |
| `shuffle_label_test.py` | Smoke test that trains on shuffled labels; must return AUC ≈ 0.50. |
| `walkforward.py` | Walk-forward driver: 5 folds, chronological, with embargo. |
| `xgb_train.py` | Small XGBoost trainer used per-fold. |
| `exit_variants.py` | The four exit policies (fast scalp, symmetric, med swing, big swing). |
| `backtest.py` | Replay with EODHD bid/ask spreads applied. |
| `RESEARCH.md` | Research design and pre-registered success criteria. |
| `RESULTS.md` | Per-fold, per-exit-variant AUC / PF / DD table. |
| `RETIRED.md` | Retirement notice. |

> File names are illustrative; the actual filenames in this directory
> may vary, but the responsibilities are as described above.
