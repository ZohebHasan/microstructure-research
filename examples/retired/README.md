# Retired Research Examples

Each model in this directory was **retired with a documented failure
mode**. None of them is a profitable trading strategy. They are
preserved as reference material for:

- **Engine integration patterns** — how a model plugs into the
  `project003/` engine (`StrategyModel` subclass, allocator
  registration, lifecycle hooks, exit state machine).
- **Validation harness design** — what an honest research pipeline
  looks like (leakage guard, shuffle-label smoke test, purged
  walk-forward, realistic-spread backtests).
- **Failure modes to avoid** — the specific traps (lookahead leak,
  spread cost, capacity-not-signal) that killed each one.

Read each `MODEL_CARD.md` for the honest write-up. Cross-reference
`LESSONS_LEARNED.md` at the repository root for the generalized
lessons.

> **None of these models has demonstrated edge. Do not deploy them.**
> Where weights existed and were known to be leakage-tainted
> (`model002`), they have been deleted from this repository.

## Index

| Model | Class | Honest verdict | Card |
|---|---|---|---|
| **model002** | XGBoost ensemble + cascade exit | Original "93.8% OOS WR" was driven by `ret_300s` lookahead leakage. Clean OOS ≈ 51% WR (chance). Weights deleted. | [`model002/MODEL_CARD.md`](./model002/MODEL_CARD.md) |
| **model007** | Clean-room walk-forward XGB on TSLA 0DTE | Methodologically clean (leakage guard + shuffle-label test + purged walk-forward). 5 folds × 4 exit variants, AUC 0.51–0.54. Every fold PF < 1 under realistic EODHD bid/ask spreads. The harness is the reusable IP. | [`model007/MODEL_CARD.md`](./model007/MODEL_CARD.md) |
| **m013** | Encoder-only transformer on L2 event tape (v1 ≈ 398K params, v2 ≈ 25M params) | Per-fold AUC 0.50–0.52 at both sizes (chance). Capacity is not signal. `DESIGN.md` is included as a worked example of honest research planning. | [`m013/MODEL_CARD.md`](./m013/MODEL_CARD.md) |

## How to read these

Recommended order:

1. **`m013/DESIGN.md`** — what an honest research plan looks like
   *before* training (states prior, honesty checkpoints, train/serve
   parity, kill criteria).
2. **`model007/`** — the clean validation harness
   (`leakage_guard.py`, shuffle-label test, purged walk-forward).
3. **`model002/`** — the cautionary tale: what happens when you skip
   the steps in (1) and (2).
