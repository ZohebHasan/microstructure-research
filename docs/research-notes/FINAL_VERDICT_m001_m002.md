# Final Verdict — Model 001 & Model 002

**Date:** 2026-05-22
**Conclusion: both models retired. No deployable edge. Do not deploy either.**

## What was done

Both models were halted for train/serve feature skew. This investigation
retrained and walk-forward OOS-validated each on the v3 Databento dataset
(2022-09 → 2026-05, 931 trading days, leakage-fixed), on every feature
set that matters — including the IBKR-deployable set, after a live probe
established exactly what IBKR can supply.

## Model 002 — XGB order-book continuation

| Run | Features | Result |
|---|---|---|
| 40-feat, cascade_30_80 | 40 (IBKR-deployable, old exit) | 3 OOS yrs all negative; ~52% WR, −3.6%/trade |
| 40-feat, cascade_prod | 40 (production-correct exit) | 50.9% WR, **−1.88%/trade**, Sharpe −6.8 |
| 46-feat, cascade_prod | 46 (+ 6 IBKR-recoverable order-flow) | Fold 1 51.2% WR, −1.87% — **no change**; cancelled |

The original **95% win rate was lookahead leakage** — `ret_300s` (the
forward 5-minute return) was used as an input feature; the model was
trained on the answer. Remove the leakage + test strict OOS → 51% WR,
a coin flip.

## Model 001 — v1 + mega ensemble

OOS AUC of the entry models (threshold-free; 0.50 = no skill):

| Run | Features | v1 AUC (4 folds) | Trades |
|---|---|---|---|
| 36-feat | 36 (IBKR-deployable) | 0.503 / 0.502 / 0.500 / 0.496 | 0 |
| 42-feat | 42 (+ 6 IBKR-recoverable order-flow) | 0.497 / 0.500 / 0.503 / 0.494 | 0 |

v1 (the direction gate) is **dead-flat random across all 4 folds, both
feature sets.** 0 trades because a 0.50-AUC model never gets confident
enough to fire its own gate. Adding the 6 recoverable features changed
the AUC by noise only (mega_long Fold 3 = 0.6019 to 4 decimals in both).

## IBKR data probe (2026-05-22)

Live probe of the IBKR gateway established what IBKR can deliver vs the
12 features that were 0.0 live:
- **6 recoverable** — `add_rate_bid/ask`, `cancel_rate_bid/ask`,
  `cancel_ratio`, `trade_aggressor_imb`. IBKR's depth operation stream
  (~42 msg/s) + tick-by-tick (~37 trades/s); probe values match the
  mbp-10 training distribution (no skew).
- **6 unrecoverable** — the order-count family. IBKR's depth API has no
  per-level order-count field. Hard wall.

**The 6 recoverable features add zero edge to either model** (m002 46-feat
and m001 42-feat both confirm). Whether the edge lives in the 6
order-count features is untested and moot — IBKR cannot supply them.

## Verdict

- **m001 and m002 are retired.** No edge on any deployable feature set.
  The trained weights are worthless; the 95% WR was leakage.
- The thesis — predicting short-horizon (5–60 min) TSLA direction from
  order-book microstructure with an ML model — has now failed across
  m002, m001, and the 2026-05-19 strategy sweep (7 candidates archived).
  Treat that approach as a closed dead end.
- **Not wasted:** the v3 dataset (clean, leakage-free), the walk-forward
  harness, the IBKR order-flow reconstruction knowledge, and the
  execution/safety infrastructure are all model-agnostic and reusable.

Artifacts: `audit/m001_v3_walkforward/`, `audit/m002_v3_walkforward/`.
