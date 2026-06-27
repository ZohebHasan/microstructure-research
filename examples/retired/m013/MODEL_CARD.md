# Model Card: m013 (encoder-only transformer on L2 event tape)

> **STATUS: RETIRED** — included as a research/educational reference, not for live use.

## Intent

`m013` was a deliberate attempt to move past tabular gradient boosting
and let a sequence model learn directly from the raw L2 event tape.
The hypothesis: order-book events (adds, cancels, executions, queue
shifts) carry sequential structure that a transformer should be able
to compress into a useful short-horizon directional signal for
TSLA 0DTE options.

The directory is included in this repository primarily for its
`DESIGN.md` — which is the most rigorous research plan written across
the project — and as a worked example of "the model is honestly
chance, and we accept that."

## Data

- **Underlying:** TSLA (single-name, 0DTE options only).
- **Event data:** Databento L2 events — adds, cancels, modifies,
  executions at each price level, with timestamps in microseconds.
- **Tokenization:** L2 events tokenized into a fixed vocabulary
  (event type x relative price level x size bucket), forming an
  event-tape sequence consumable by an encoder transformer.
- **Date range:** multi-year TSLA L2 history, walk-forward folds.
- **Train/serve parity:** the tokenizer was built so the same event
  tape can be reproduced live from the IBKR L2 stream — this is the
  parity check called out explicitly in `DESIGN.md`.

## Methodology

- **Model class:** GPT-style **encoder-only** transformer over the
  L2 event-tape vocabulary. Causal attention, fixed context window
  of recent events, classification head on the final token for a
  short-horizon directional label.
- **Sizes evaluated:**
  - **v1:** ~398K parameters (small reference model, fast to iterate).
  - **v2:** ~25M parameters (capacity test — can a larger model find
    structure the small one missed?).
- **Validation methodology:**
  - States-prior table in `DESIGN.md`: pre-registered priors on what
    each fold should look like if there is or isn't an edge.
  - Honesty checkpoints at fixed milestones (after tokenizer build,
    after first fold, after capacity scaling) where the project would
    be killed if metrics did not exceed pre-registered thresholds.
  - Shuffle-label smoke test (carried over from `model007`'s harness):
    training on shuffled labels must produce AUC ≈ 0.50.
  - Purged walk-forward folds with embargo around the label horizon.
  - Train/serve parity check: features at inference time must match
    features at training time when fed equivalent IBKR L2 input.

## Reported metrics (honest)

| Metric | Value | Notes |
|---|---|---|
| Per-fold OOS AUC (v1, 398K params) | 0.50 – 0.52 | Chance. |
| Per-fold OOS AUC (v2, 25M params) | 0.50 – 0.52 | Chance. Scaling did not help. |
| Shuffle-label AUC | ~0.50 | Pipeline confirmed leak-free. |
| OOS PF after realistic spreads | < 1 | No directional edge to monetize. |

## Why retired

Specific failure mode: **no learnable short-horizon signal at this
horizon and feature granularity.**

- Both model sizes (398K and 25M params) produced essentially identical
  per-fold AUC in the 0.50–0.52 range. When a 60× scale-up does not
  move the metric, the bottleneck is the *information content of the
  input*, not model capacity.
- The shuffle-label test passed (AUC ≈ 0.50 on shuffled labels), so
  this is not a leakage artifact in either direction — the model
  genuinely cannot distinguish positive from negative trades.
- The honest read: the L2 event tape at this horizon does not contain
  exploitable directional information for TSLA 0DTE, at least not in
  a form a transformer can extract before option spreads eat any
  marginal edge.

See `LESSONS_LEARNED.md` **§5 — Shuffle-label smoke test and the
honest "AUC ≈ 0.50" conclusion** for the full write-up.

## What to learn from this

- **The `DESIGN.md` document is the artifact.** It is the cleanest
  example in this repository of:
  - a *states-prior* table written before training,
  - pre-registered honesty checkpoints,
  - an explicit train/serve parity requirement,
  - and a kill-criterion that was honored when the metrics came in.
- **Shuffle-label smoke test:** the canonical worked example here.
  A clean AUC ≈ 0.50 on shuffled labels is the only way to be sure
  that a real AUC ≈ 0.50 is *also* honest, not a cancelling pair of
  leaks.
- **Capacity is not a substitute for signal.** Scaling 398K → 25M did
  not move AUC. This is the experiment that justifies *not* burning
  more compute on a bigger model when the small one is already at
  chance.

## Do NOT use this for live trading

The model is statistically chance. It has no directional edge and any
backtest using it as an entry signal will lose to spreads.

## Files

| File | Purpose |
|---|---|
| `DESIGN.md` | Pre-registered research plan: states-prior table, honesty checkpoints, train/serve parity, kill criteria. The reason this directory is in the repo. |
| `tokenizer.py` | L2 event-tape tokenizer (shared between train and serve). |
| `model_v1.py` | ~398K-param encoder-only transformer. |
| `model_v2.py` | ~25M-param encoder-only transformer (capacity test). |
| `train.py` | Training loop with purged walk-forward and shuffle-label test hook. |
| `eval.py` | Per-fold AUC / PF / DD evaluation. |
| `RESULTS.md` | Per-fold metrics for v1 and v2. |
| `RETIRED.md` | Retirement notice. |

> File names are illustrative; the actual filenames in this directory
> may vary, but the responsibilities are as described above.
