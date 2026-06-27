# Model card: model002 (XGB ensemble + cascade exit)

**Status:** RETIRED — included as a reference architecture, not for live use.

## Intent

`model002` was an XGBoost ensemble built to score TSLA 0DTE option entry
signals from Level-2 order-book microstructure. It extended the long-only
`model001` baseline into a long/short stack with three horizon heads
(15m / 30m / 60m forward windows), each direction-conditioned, and routed
the resulting score through a cascade-style exit state machine
(`cascade_exit.py`) for take-profit, trailing, and time-stop management.
The intent was a low-frequency, high-conviction intraday strategy — roughly
3 trades/day at the production threshold — running on a single underlying
through the IBKR Gateway.

The broader research question was straightforward: do handcrafted L2 book
features (OFI, microprice deviation, depth-weighted imbalance, trade-sign
autocorrelation, VPIN, Kyle's lambda) carry enough short-horizon
directional signal on TSLA to clear the round-trip cost of 0DTE options
under realistic retail execution? Combined with `model001`, the in-sample
joint deployment reported a $3K → ~$43M equity curve over 2.5 years on a
linear-sizing replay, with a paper-mode deployment briefly running in the
internal-paper gateway pending live cutover.

The model is now retired. The headline backtest numbers were tainted by a
lookahead leak. Once the leak was patched, no real edge remained on the
IBKR-deployable feature set. This card documents both the architecture and
the specific failure that ended the line.

## Architecture

- **Model class:** XGBoost gradient-boosted trees. Six entry heads
  (`long` × {15m, 30m, 60m} and `short` × {15m, 30m, 60m}) plus a meta
  scorer (`xgb_meta.json`) that combined head outputs into a single
  per-event conviction score.
- **Hyperparameters:** standard production grid — depth 6, learning rate
  0.05, ~400 trees per head, `binary:logistic` objective, class weights
  tuned per fold. Threshold sweep covered conviction `t ∈ [0.50, 0.75]`;
  the production pick was `t = 0.55` on the 60m heads with
  `cascade_30_80` exit policy.
- **Feature pipeline:** book-imbalance ladder (10 levels), microprice
  deviation from mid, queue dynamics (top-of-book churn, cancel ratios),
  trade-sign autocorrelation, VPIN bucketing, a Kyle's-lambda proxy from
  signed-volume regression, short-window realized variance, and a family
  of return features keyed by window (`ret_60s`, `ret_120s`, `ret_300s`,
  ...). `ret_300s` was included as an input — this is the leak (see
  *Why retired*).
- **Cascade exit:** state machine over `OPEN → TARGET_1 → TARGET_2 →
  TRAIL → CLOSED`, parameterized as `cascade_T1_T2_stop_trail` — the
  production pick was `cascade_30_80` (T1 = 30% premium, T2 = 80%
  premium) with an asymmetric stop and a hard time cap at 15:00 ET. The
  state machine is the cleanest piece of this directory and is retained
  as a reference implementation for future entry models.
- **Scheduler:** time-of-day arming window plus an L2-event-driven scoring
  loop; one position open per direction; force-flat watchdog at 15:55 ET.

## Data

- **Source:** Databento L2 (TSLA, MBP-10 level-by-level book + trades
  tape), supplemented by EODHD options chain bid/ask snapshots for fill
  modelling and Polygon historical aggregates for cross-checks.
- **Date range:** 2022-09-01 → 2026-05-31 (~3.7 years of clean L2).
- **Train/test split methodology used:** rolling chronological train/OOS
  split — the in-sample sweep covered 286 days (2025-02-18 → 2026-04-09)
  and the "strict OOS" window was 67 days (2026-01-02 → 2026-04-09). No
  purged k-fold; no embargo around the label horizon.
- **Feature lineage:** L2-derived (Databento MBP-10 event tape →
  `book_features_v3.py`); no cross-asset features in the production
  stack; options-leg payoff replayed off EODHD ATM chain quotes for
  realistic-spread evaluation.

## Validation methodology

- **What was used at the time:** a single chronological train / OOS
  split with cascade-exit replay. 144 strategy variants were swept (2
  directions × 3 horizons × 6 thresholds × 4 exit policies) and ranked
  on OOS Sharpe.
- **What was missing (the gap):** no purged k-fold, no embargo around
  the label horizon, no shuffle-label control, and no `leakage_guard.py`
  audit. Forward-return features (`ret_300s`) were allowed into the
  training matrix at the same horizon as the label.
- **Leakage status:** model002 **did not** pass `leakage_guard.py` —
  the guard did not yet exist when the model was trained. The
  shuffle-label sentinel was retro-fitted after the failure and now
  ships in `model007`'s harness.

## Honest results

| Metric              | Reported (LEAKED) | Clean OOS    | Notes                                                                                                 |
| ------------------- | ----------------- | ------------ | ----------------------------------------------------------------------------------------------------- |
| OOS WR              | ~93.8%            | ~51%         | "long h=60 t=0.55 cascade_30_80" — flagship variant from the original sweep                          |
| OOS Sharpe          | +8.99             | ~0           | OOS Sharpe of the same variant on the leak-patched feature set                                        |
| OOS AUC             | 0.5605            | ~0.503       | Per-event score AUC across the 4-fold walk-forward rebuild                                            |
| Shuffled-label ctrl | 0.5598            | 0.501        | The shuffled-label run on the original (leaked) pipeline lands within noise of the production AUC — the signal was the leak |
| MID-fill PF         | > 4.0             | < 1.0        | Cascade replay under EODHD bid/ask spreads (50-100bp effective on 0DTE)                              |
| Live result         | n/a               | n/a          | Retired before live cutover; brief internal-paper run only                                            |

The "Shuffled-label control" row is the diagnostic that should have been
run before the original numbers were ever reported. A shuffled-label
AUC of 0.5598 against a "production" AUC of 0.5605 is conclusive: the
model is reading the label out of the feature matrix, not predicting it.

## Why retired

Specific failure mode: **lookahead leakage via `ret_300s`.** The
`ret_300s` feature was defined as the forward 5-minute return at the
prediction timestamp, and was carried into the feature matrix alongside
the label, which was itself derived from forward returns at the same
horizon. The model learned the label.

Three reasons the bug survived initial review:

1. The leaked feature and the label shared a name (`ret_300s`),
   differing only in which dataframe column they were drawn from in the
   feature-engineering DAG.
2. The pipeline had grown organically across three model generations;
   `ret_300s` was inherited from `book_features_v3.py` and never
   re-audited when later models adopted it.
3. The resulting AUC (~0.95 on the leaked training run, ~0.56 OOS) was
   suspicious but not the AUC = 1.0 that would have screamed "leak."

See [`LESSONS_LEARNED.md` §1](../../../LESSONS_LEARNED.md) — *Lookahead
leakage via `ret_300s`* — for the full technical write-up, and
[`docs/research-notes/FINAL_VERDICT_m001_m002.md`](../../../docs/research-notes/FINAL_VERDICT_m001_m002.md)
for the joint retirement verdict.

**Cited postmortem:**
[`docs/research-notes/FINAL_VERDICT_m001_m002.md`](../../../docs/research-notes/FINAL_VERDICT_m001_m002.md)

## What survives from this work

- **`cascade_exit.py`** — the entry-agnostic, multi-stage exit state
  machine. Targets / trail / floor / time-stop transitions are isolated
  from the scoring layer and trivially adaptable to a new entry model.
  Reused later in `model007` and `m011`.
- **XGB scorer integration pattern** — `xgb_scorer.py` is a working
  reference for how a tree-ensemble entry model plugs into the
  `StrategyModel` lifecycle: per-event score, threshold gate, intent
  fire, allocator round-trip, OMS hand-off. The shape is correct; the
  signal underneath it was not.
- **The shuffle-label sentinel** — the diagnostic that would have caught
  this leak in ~30 seconds of compute is now wired into
  `leakage_guard.py` and runs on every training driver downstream. The
  cost of one extra training pass on shuffled labels is the cheapest
  high-value validation step we know of.
- **An anti-pattern, documented.** A 93.8% OOS WR on a liquid 0DTE
  market on TSLA is not a discovery — it is a bug. The reader who
  internalizes this from `model002` will avoid it in their own pipeline.

## Files in this directory

| File                     | Purpose                                                                                                |
| ------------------------ | ------------------------------------------------------------------------------------------------------ |
| `__init__.py`            | Package marker.                                                                                        |
| `scheduler.py`           | Time-of-day arming and L2-event-driven scoring loop; one position per direction; 15:55 ET watchdog.    |
| `cascade_exit.py`        | Multi-stage exit state machine (TP ladders, trail, hard time stop). Reusable across entry models.      |
| `xgb_scorer.py`          | XGBoost ensemble loader + per-event scoring interface.                                                 |
| `constants.py`           | Production thresholds, horizons, and exit parameters.                                                  |
| `full_sweep_results.csv` | 144-variant in-sample sweep (kept for honesty — the original ranking that produced the leaked picks).  |
| `oos_results.csv`        | "Strict OOS" 67-day window results — same leak, same numbers.                                          |
| `RESEARCH.md`            | Original research plan (predates the leak finding).                                                    |
| `RESULTS.md`             | Original reported results (contains the tainted 93.8% / +8.99 Sharpe numbers, kept verbatim).         |
| `RESULTS_LONG.md`        | Long-side sub-table from the original sweep.                                                           |
| `RETIRED.md`             | One-page retirement notice with a pointer to the leak finding.                                         |
| `weights/`               | **Empty.** Trained XGBoost weight files were deleted because they encode the leaked signal — loading them against a clean feature pipeline would produce misleading backtest output. |
