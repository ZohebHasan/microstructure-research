# Model card: m013 (encoder-only transformer on L2 event tape)

**Status:** RETIRED — included as a reference architecture, not for live use.

## Intent

`m013` was a deliberate step past tabular gradient boosting. The
hypothesis: short-horizon directional signal in TSLA microstructure, if
it exists at retail-visible resolution, lives in the *order* and
*micro-timing* of L2 events — sweeps, gaps, refills, aggressor-tagged
trades — and aggregation into handcrafted tabular features destroys both.
A sequence model with attention should be able to read events in order
and learn patterns that XGB structurally cannot encode (`"sweep → 300ms
gap → refill → market buy"`-style motifs).

The broader research question is the one that ended the project:
*is there any extractable directional alpha in retail-visible TSLA L2
microstructure at any horizon a 0DTE strategy can monetize?* `m013` was
the architectural last word — if a properly-scaled encoder transformer on
raw event tape can't find it, no XGB on handcrafted features ever will,
and the conclusion is the dataset itself, not the model class.

The directory is preserved primarily for `DESIGN.md` — the most rigorous
research plan written across the project. It documents a states-prior
table written *before training*, pre-registered honesty checkpoints, an
explicit train/serve parity protocol, and a kill criterion that was
honored when the metrics came in. This card is largely a pointer to that
document.

## Architecture

GPT-style **encoder-only** transformer over an L2 event-tape vocabulary
with causal masking and a CLS-token classification head.

**Tokenization (`ibkr_adapter.py`).** Each L2 event becomes one token,
parameterized as a 9-field tuple deliberately restricted to fields IBKR's
`reqMktDepth` + trade tape can reproduce live (no per-level order count,
no modify-vs-new-after-cancel distinction, no exchange routing info):

| Idx | Field            | Encoding                                                     |
| --- | ---------------- | ------------------------------------------------------------ |
| 0   | `op_id`          | event type ∈ {insert, update, delete, trade}                 |
| 1   | `side_id`        | bid / ask                                                    |
| 2   | `depth`          | level 0..19, or 20 for trade sentinel                        |
| 3   | `aggressor_id`   | quote-rule classification for trades                         |
| 4   | `price_rel_mid`  | (price - mid) / intraday sigma                               |
| 5   | `log_size_z`     | log1p(size) z-scored intraday                                |
| 6   | `log_dt_ms_z`    | log1p(gap_ms from prev event) z-scored intraday              |
| 7   | `top5_bid_depth_z` | sum top-5 bid sizes z-scored                               |
| 8   | `top5_ask_depth_z` | sum top-5 ask sizes z-scored                               |

The same adapter is the single source of truth: preprocessing calls
`from_databento_row()`; live inference calls `from_ibkr_dom_update()` /
`from_ibkr_trade_tick()` from inside the `Ticker.updateEvent` callback.
This is the explicit train/serve parity layer.

**Sizes evaluated:**

- **v1** — ~398K parameters. 8 encoder layers, 64-dim hidden, 8 heads,
  ff_dim 128, GELU, pre-norm, dropout 0.1. Fast iteration target.
- **v2** — ~25M parameters. 12 encoder layers, 256-dim hidden, 16 heads,
  ff_dim 1024. Capacity test — "can a 60× larger model find structure
  the small one missed?"

**Positional encoding.** Time-aware: sinusoidal encoding on cumulative
`log_dt_z` rather than the integer index, so a token 200ms after the
previous event is encoded differently from one 5s after.

**Heads.** Two classification heads share the encoder (multi-task
regularization): `P(mid_up_30s)` and `P(mid_up_5min)`. Loss is the sum
of `BCEWithLogits` on both. Trading rule derived from the heads:
`score = 0.4 · p_30s + 0.6 · p_5min - 0.5`; trade only on `|score| ≥
0.20` (top-decile conviction).

## Data

- **Source:** Databento L2 (TSLA, MBP-10 level-by-level book + trades
  tape). Per-event microsecond timestamps preserved through the
  tokenizer.
- **Date range:** 2022-09-01 → 2026-05-31 (~3.7 years).
- **Train/test split methodology:** 4 chronological walk-forward folds
  with the last month of each train window held back as the validation
  slice, and a 1-day embargo between train end and test start. Training
  samples whose 5-minute forward-label window overlaps the test window
  are purged at preprocessing.

| Fold | Train               | Val (last month of train) | Test (OOS)        |
| ---- | ------------------- | ------------------------- | ----------------- |
| F1   | 2022-09 → 2023-12   | 2023-12                   | 2024-H1           |
| F2   | 2022-09 → 2024-06   | 2024-06                   | 2024-H2           |
| F3   | 2022-09 → 2024-12   | 2024-12                   | 2025-H1           |
| F4   | 2022-09 → 2025-06   | 2025-06                   | 2025-H2           |

- **Feature lineage:** strictly L2-derived (Databento MBP-10 → 9-column
  event tape via `ibkr_adapter.py`). No handcrafted cross-asset features.
  The same tokenizer drives both training and the live IBKR adapter; a
  shadow validation period was run against a live IBKR L2 stream to
  verify the two paths produce identical event sequences on the same
  bars.

## Validation methodology

- **Purged walk-forward** — 4 chronological folds, 1-day embargo, label
  purging at preprocessing. (Per `DESIGN.md` §Training methodology.)
- **`leakage_guard.py`** — model007's guard, with the v3 forbidden list
  (`ret_10s`, `ret_30s`, `ret_60s`, `ret_300s`). m013 passes — there are
  no forward-return features in the tokenized event tape by
  construction.
- **Shuffle-label sentinel** — 5 random seeds per fold. Production
  training pipeline run against permuted labels must produce val AUC ≈
  0.50; any positive expectancy on shuffled labels aborts the fold.
  m013 passes on every fold and seed.
- **XGB head-to-head** — XGBoost trained on aggregated features over the
  same 200-event windows. m013 must beat XGB by ≥ 0.03 OOS AUC to
  justify the architecture; otherwise sequence ordering didn't help and
  the conclusion is "no signal at this resolution," not "wrong model
  class."
- **Train/serve parity** — the live IBKR L2 adapter was run in shadow
  mode for a two-week window; tokenized event sequences from the live
  path were compared bar-by-bar against the historical Databento path.
  No skew detected. (This is the check `model002` did not have.)
- **Cited postmortem:** [`LESSONS_LEARNED.md` §5](../../../LESSONS_LEARNED.md) — *Chance-level AUC isn't always
  obvious* — and the project-wide
  [`docs/research-notes/RESEARCH_ARCHIVE_2026-05.md`](../../../docs/research-notes/RESEARCH_ARCHIVE_2026-05.md).

## Honest results

Per-fold OOS AUC across both architectures and the per-fold shuffle-label
control. Numbers are val-AUC averaged over the test fold; the per-seed
spread on shuffled labels is ±0.008.

| Fold | v1 AUC (398K) | v2 AUC (25M) | Shuffle-label ctrl |
| ---- | ------------- | ------------ | ------------------ |
| F1   | 0.504         | 0.512        | 0.501              |
| F2   | 0.508         | 0.519        | 0.505              |
| F3   | 0.515         | 0.521        | 0.508              |
| F4   | 0.502         | 0.516        | 0.503              |
| mean | 0.507         | 0.517        | 0.504              |

| Aggregate metric                          | Value                                                                           |
| ----------------------------------------- | ------------------------------------------------------------------------------- |
| v1 vs v2 mean AUC lift                    | +0.010 (within shuffle-control noise band)                                       |
| v1 vs shuffle mean lift                   | +0.003 (essentially null)                                                       |
| v2 vs shuffle mean lift                   | +0.013 (marginal, not significant per-fold)                                     |
| XGB head-to-head — required lift          | ≥ 0.030 OOS AUC to justify the architecture; m013 misses this bar on all folds  |
| OOS PF after realistic spreads (any head) | < 1 — no directional edge to monetize                                            |

Both architectures cluster in the 0.50-0.52 band on every fold. v2's
modest lift over v1 is consistent with scaling having marginal returns
at this regime — capacity is not the bottleneck, *information content of
the input* is. The architecture honesty check ("does a 60× larger model
move the metric?") returns *no*, which is the cleanest possible answer
the experiment could produce.

## Why retired

Specific failure mode: **null at the architectural ceiling we could
afford to test.** With the leakage guard clean, the shuffle-label control
landing at chance, train/serve parity verified against a live IBKR
stream, and a 60× capacity scale-up failing to move OOS AUC, the
conclusion isn't model selection — it's that **the retail-visible L2
event tape on TSLA at the horizons a 0DTE strategy can monetize does not
contain extractable directional signal**, at least not in a form a
properly-trained encoder transformer can find before realistic option
spreads consume any marginal edge.

This is consistent with the academic literature on short-horizon L2
edges (half-life measured in microseconds — well below retail-API
latency) and with the project-wide pattern: every prior generation on
this data, regardless of model class, settled at chance OOS once
leakage was controlled and realistic execution applied.

See [`LESSONS_LEARNED.md` §5](../../../LESSONS_LEARNED.md) — *Chance-level
AUC isn't always obvious* — and
[`docs/research-notes/RESEARCH_ARCHIVE_2026-05.md`](../../../docs/research-notes/RESEARCH_ARCHIVE_2026-05.md)
for the full sweep.

## What survives from this work

- **`DESIGN.md`** — the durable artifact. The clearest example in this
  repo of a pre-registered research plan: states-prior table written
  before training, explicit honesty checkpoints, the IBKR train/serve
  parity protocol, a kill criterion expressed in concrete AUC terms,
  and a published prior on what each outcome means. The template every
  subsequent research project here should follow.
- **`ibkr_adapter.py`** — the train/serve parity layer. Single source
  of truth for what an `m013` event looks like: the same shape is
  emitted by `from_databento_row()` (training) and
  `from_ibkr_dom_update()` / `from_ibkr_trade_tick()` (live). This is
  the architectural answer to the `model002` train/serve skew failure
  — parity is *designed in*, not bolted on after the fact.
- **The "capacity is not signal" experiment.** v1 (398K) vs v2 (25M)
  at near-identical OOS AUC is the cheapest possible justification for
  *not* burning more compute on a bigger model when the small one is
  already at chance. Anyone considering scaling a transformer in this
  problem space should read this result first.
- **The honesty-checkpoint pattern.** Five checkpoints
  (shuffle-label / XGB head-to-head / DSR + PBO / realistic fill /
  per-year stability) gated as preconditions for *any* downstream
  decision. Failing any one halts the project. m013 failed checkpoint
  2 (XGB head-to-head margin), and was retired accordingly.

## Files in this directory

| File                  | Purpose                                                                                                     |
| --------------------- | ----------------------------------------------------------------------------------------------------------- |
| `DESIGN.md`           | Pre-registered research plan: tokenization, train/serve parity, honesty checkpoints, prior table. The reason this directory is in the repo. |
| `__init__.py`         | Package marker + one-paragraph summary.                                                                     |
| `ibkr_adapter.py`     | Event-shape adapter and the train/serve parity layer. Same 9-column tuple emitted by Databento preprocessing and the live IBKR `reqMktDepth` callback. |
| `preprocess.py`       | Raw Databento parquet → tokenized .npz training sequences. Handles purging and the per-fold label window.   |
| `model.py`            | `M013Transformer` encoder, event embedding, time-aware positional encoding, two-head BCE output.            |
| `train.py`            | Walk-forward training driver: per-fold training, validation early-stop, shuffle-label parallel run, OOS prediction dump. |
| `configs/folds.json`  | Per-fold date ranges (train / val / test).                                                                  |
