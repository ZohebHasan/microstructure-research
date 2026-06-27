# Lessons Learned

A field report from roughly six months of TSLA 0DTE microstructure research.
Every trading model produced by this project was eventually retired without a
demonstrated edge. This document is the post-hoc honest accounting: what we
tried, what looked promising, and the specific failure modes that killed each
candidate after closer inspection.

It is written for the next person — possibly future-us — who reads a backtest
showing a 95% win rate and wants to believe it.

---

## Why we wrote this

Over the lifetime of this project we built five generations of intraday models
on Tesla 0DTE options:

- `model001` / `model002` — XGBoost ensembles over L2 book features
- `model007` — clean-room rebuild with a purged walk-forward harness
- `m011-1` — voter-ensemble morning continuation strategy
- `m012-5` — macro-feature voter for a multi-day swing variant
- `m013` — encoder-only transformer on the raw L2 event tape

Every one of them looked promising at some checkpoint. None survived a fully
adversarial validation pass. The interesting research output of this project
is therefore not a strategy — it is the catalogue of ways a TSLA 0DTE model can
look profitable and not be.

The remainder of this document walks through the five most instructive
failures, what specifically was wrong, and what the next researcher should
build (or test) to avoid repeating each one.

---

## Section 1 — Lookahead leakage via `ret_300s` (model001 / model002)

### What we built

`model001` was a long-only XGBoost classifier on L2 book features sampled at
1-second cadence. `model002` extended it to a long/short ensemble with a
cascade-style exit (multi-tier take-profit, trailing stop, EOD force-close).
Both models were trained on roughly 2.5 years of TSLA tick data assembled from
Databento L2 archives, with options-leg payoffs simulated against historical
chain quotes.

On the canonical backtest the joint `model001 + model002` deployment turned a
$3,000 nominal bankroll into roughly $43M over the validation window. Win rate
hovered around 95%. Profit factor was above 4. The equity curve was almost
suspiciously smooth.

We deployed it in internal-paper mode and started building the live execution
layer around it.

### What broke it

The training feature `ret_300s` was defined as:

```
ret_300s[t] = (mid[t + 300s] - mid[t]) / mid[t]
```

i.e. the return *300 seconds after* each tick. It was intended as a
forward-looking *label*, but somewhere in the feature-engineering pipeline it
was also folded back into the *feature matrix* as one of the predictors.

The model was not predicting future returns. It was reading them.

The bug was easy to miss because:

1. The label and the feature had the same name (`ret_300s`), differing only by
   which dataframe column they were drawn from.
2. The pipeline had grown organically across three model generations; the
   feature was inherited from `book_features_v3.py` and was never re-audited
   when later models adopted it.
3. The leak was perfectly aligned with the prediction horizon, which produced
   AUC > 0.95 — well above what a sane microstructure model should ever
   achieve, but not so absurd (AUC=1.0) that we immediately disbelieved it.

### Clean OOS performance

Once `ret_300s` was rebuilt as a strict lag feature (return over the *prior*
300 seconds, sampled at `t - 300s`), the same model on the same data dropped
from ~95% WR to ~51% WR on out-of-sample folds. That is chance for a balanced
binary problem.

The corresponding equity curve was a slow, jagged drift to zero once realistic
spreads were applied.

### Lesson

- Every feature must be lag-traceable to data available **strictly before** the
  prediction timestamp. Not "at the same timestamp," not "approximately
  before." Strictly before.
- Name forward-looking labels distinctly from lagged features. We now use a
  `label_*` prefix for anything that incorporates future information and a
  `feat_*` prefix for predictors.
- Add a `leakage_guard.py`-style sentinel that trains the production pipeline
  twice — once with real labels, once with shuffled labels — and refuses to
  ship if shuffled-label AUC exceeds chance by more than a small tolerance.
  See `examples/retired/model007/` for a reference implementation.
- A clean train/serve parity test (predict on a historical bar using only the
  exact feature values that would have been observable in production at that
  bar's timestamp) would have caught this in a day. We did not have one for
  model001/model002.

---

## Section 2 — Walk-forward looked clean, real spreads killed PnL (model007)

### What we built

After the `ret_300s` disaster, we rebuilt from scratch under stricter rules:

- Every feature went through a lag audit and was prefixed `feat_` only after
  passing.
- `leakage_guard.py` was wired into the training driver and the shuffle-label
  smoke test ran on every fold.
- Validation used a purged k-fold walk-forward with a 1-day embargo on either
  side of each test fold, to defeat overlap-driven leakage.
- We trained 5 folds across 4 exit-engine variants (fixed bracket, ATR trail,
  cascade, time-stop) to make sure no single exit was carrying the model.

The headline result was modest but coherent: profit factor in the 1.1–1.3
range across folds, win rate around 56%, drawdowns within tolerance. It looked
like a real, small, defensible edge.

### What broke it

The backtest priced every entry and exit at the option-leg **mid**:

```
fill_price = 0.5 * (bid + ask)
```

For TSLA 0DTE options the bid/ask spread can run 5–25% of premium even during
peak-liquidity windows (open + first hour, last hour). On contracts trading
under $1.00 the spread is frequently $0.05–$0.15 wide, which is enormous as a
fraction of premium.

When we replaced mid fills with realistic execution assumptions — buy at ask,
sell at bid, with conservative slippage adders pulled from the EODHD options
chain snapshots — the picture changed completely:

- Every fold dropped to PF < 1.
- Several folds hit −100% drawdown inside the test window.
- The win-rate fell from 56% to roughly 41%, because the spread eats the small
  favorable moves the model was relying on.

The model was learning to harvest small mid-to-mid drifts. Those drifts do not
exist as tradeable PnL once you cross the spread on both sides.

### Lesson

- Backtest fills must reflect the side of the book the order is actually
  taking. Buying at mid is a fiction; you buy at ask (or worse during fast
  markets).
- For options, especially 0DTE, the spread is the single largest cost. A model
  whose backtest edge is smaller than the round-trip spread is not a model;
  it's a measurement of the spread.
- Always include at least one "worst-case execution" sweep in the validation
  matrix: buy at ask + half-tick, sell at bid − half-tick, plus a slippage
  budget proportional to the contract's recent quote volatility.
- If you do not have real bid/ask snapshots, do not pretend to backtest
  options. Use a synthetic spread model with conservative parameters and label
  the results clearly as such.

---

## Section 3 — Flat-IV assumption inflated paper Sharpe (m011-1)

### What we built

`m011-1` was the first model in the `01-series` rewrite. It was a morning
continuation strategy on top of a voter ensemble: at 9:35 AM ET, if a majority
of voters agreed on direction and the regime engine confirmed trend, the model
opened a long single-leg call (or put on the short side) targeted at a
30-delta strike.

After roughly a year of paper trading and a re-run of the same period through
the backtester, the headline numbers were:

- Intraday Sharpe ≈ 2.73
- Win rate ≈ 58%
- Profit factor ≈ 2.1
- Equity curve: $2,500 → $79K over 3.4 simulated years at a fixed 10% of
  bankroll per 0DTE position

This was the most credible result we had produced. We were within a week of
moving it from internal-paper to cash mode when we started auditing the
options-leg pricing.

### What broke it

The payoff for each trade was computed as:

```
payoff(t) = delta * (S(t) - S(entry)) + gamma_term
```

with implied volatility held constant at its open value. In practice, the
realized IV on TSLA 0DTE crushes hard through the morning and continues
bleeding into the close as theta accelerates. By 11:00 AM ET, ATM IV is often
20–40% lower than the open print on a non-event day.

A model that's long premium and assumes IV stays flat will, in simulation,
keep its gamma kicker for the whole holding window. In reality that kicker is
canceled (and then some) by vega losses as IV decays.

When we replaced the flat-IV assumption with an empirical IV path drawn from
the EODHD chain snapshots — same direction, same delta, but actual same-day
IV trajectory — the strategy's Sharpe collapsed from 2.73 to roughly 0.35.
Profit factor fell below 1 on the long side once vega losses on losing trades
were properly accounted for.

### Lesson

- Option-leg backtests require, at minimum, a stochastic IV model that
  reflects the realized intraday IV path of the underlying. Constant-IV is a
  bug, not a simplification.
- For 0DTE specifically, IV decay is *the* dominant payoff term in most
  trades, often larger in magnitude than the delta P&L the model is trying to
  capture.
- If you cannot model IV path, the cheapest honest substitute is to price the
  exit using the actual historical exit-time bid/ask from the chain, rather
  than computing payoff analytically from greeks at entry. That removes the
  IV-path assumption entirely at the cost of needing a dense quote archive.
- Sharpe is a particularly dangerous metric on 0DTE because the daily return
  distribution is so heavy-tailed; a backtest with bad pricing assumptions can
  show a beautiful Sharpe right up until first cash deployment.

---

## Section 4 — Self-referential proxy leakage (m012-5)

### What we built

`m012-5` was the macro-feature voter for the `m012` swing-style variant. It
sat on top of the same execution stack but used multi-day positioning signals
rather than intraday continuation.

One of the inputs was a "TSLA-comparable" baseline series, defined informally
as a 0.6× scaled version of TSLA's recent return profile blended with two
sector ETFs. The intent was a regime baseline: "Tesla relative to a
TSLA-shaped reference."

### What broke it

The baseline was reconstructed inside the feature pipeline from same-day TSLA
data. The "reference" against which TSLA was being compared was, in part,
TSLA itself, at the same timestamp as the prediction.

This is a self-referential leak. It is harder to spot than a direct lookahead
because the offending feature looks like it's referencing something external
("a macro baseline"), but its construction reaches back into the same series
the model is supposed to predict.

The model achieved an apparent edge that was almost entirely explained by
correlation between `feat_baseline_resid` and the contemporaneous TSLA return.
Removing the baseline feature dropped AUC from 0.61 to 0.503.

### Lesson

- Every derived feature needs a documented provenance chain. For `feat_X`, you
  should be able to answer: which raw series, sampled at which timestamps,
  with which transformations.
- Be especially suspicious of features whose construction involves "the same
  asset" or "the same universe" the model is trying to predict. Cross-asset
  features must use cross-asset data only.
- A simple provenance audit — `for each feature, list every raw column it
  touches and the latest timestamp from each` — catches this class of bug
  cheaply. Make it part of the training-pipeline preflight.

---

## Section 5 — Chance-level AUC isn't always obvious (m013)

### What we built

`m013` was an encoder-only transformer trained on the raw L2 event tape:
top-of-book updates, trades, and microstructure-derived deltas, encoded as a
token stream rather than handcrafted features.

The architecture had two scales:
- A 398K-parameter "small" model for fast iteration.
- A 25M-parameter "production" model for the final pass.

`DESIGN.md` was unusually careful: it stated a Bayesian prior, defined
explicit honesty checkpoints (shuffle test, train/serve parity test, ablation
ladder), and required all checkpoints to pass before any positive result could
be reported.

On the first fold the production model reported AUC = 0.5605. Not exciting,
but consistently better than chance, and over a 25M-parameter model on raw
microstructure that would have been a real signal.

### What broke it

The honesty checkpoint did its job. We ran the shuffle-label smoke test:
identical training pipeline, identical hyperparameters, but with the labels
randomly permuted across the training set. If the architecture has any
inductive bias toward signal, shuffled-label AUC should be ≈ 0.50.

Shuffled-label AUC came back at 0.5598 — essentially identical to the
real-label run.

The 0.06 "lift" over chance was a metric artifact, not signal. It came from
class-imbalance interactions with the AUC estimator on the specific fold
boundaries we were using. Real AUC across all 4 folds, once the metric
artifact was corrected for, was 0.50–0.52.

### Lesson

- Always run shuffle-label training alongside production training, on the same
  fold layout. If shuffled-label achieves comparable performance to your
  "real" model, your apparent edge is measurement noise.
- This is the cheapest, highest-value validation step in machine learning for
  finance. It costs one extra training run and rules out an enormous class of
  false positives.
- A small AUC lift on a single fold is never enough to declare signal. You
  need a consistent lift across multiple folds, *and* a shuffle-label control
  that lands at chance, *and* a train/serve parity check on held-out data.

---

## What was salvageable

Even though no model survived, several pieces of the project remain useful and
are preserved in this repository:

### Engine architecture (`project003/`)

The execution stack survived every model retirement intact. It is designed to
be model-agnostic: any `StrategyModel` subclass can be wired into the same
state machine, allocator, OMS, position registry, and lifecycle. Key
components:

- `models/base.py` — `StrategyModel` base class with the entry/exit state
  machine and EOD watchdog
- `allocator/` — central capital allocator with owner registration and
  per-model sizing
- `oms/` — order management with idempotency and stuck-order detection
- `positions/` — position registry with crash-recovery (rebuilds state from
  broker on restart)
- `lifecycle/` — full trade lifecycle from entry through cascade exit through
  reconcile
- `reliability.py` + `services/` — periodic reconcile, halt path, broker
  stops, EOD flatten
- `test_harness/` — force-entry, force-exit, and scenario runner used in CI

The architecture is documented in `docs/ops/SYSTEM.md` and deployment is
covered in `docs/ops/DEPLOYMENT.md`.

### Validation harness

The real reusable intellectual output of this project is the validation
harness. The version in `examples/retired/model007/` includes:

- `leakage_guard.py` — shuffle-label sentinel + train/serve parity check
- Purged k-fold walk-forward with configurable embargo
- Realistic-execution backtest hooks driven from EODHD bid/ask snapshots
- An IV-path replay so option-leg payoffs use historical chain quotes rather
  than constant-IV greeks

Any future model built on this codebase should pass through that harness
before a single dollar of risk is committed.

### Failure documentation

Every retired model has a postmortem in `docs/research-notes/`. Those
documents — and this one — are the honest output of the project. Future
researchers should read them first.

---

## Recommendations for future researchers

If you are starting a similar project (intraday options, microstructure
features, ML on a single ticker), the following is the order of operations we
wish we had followed from day one:

1. **Build the leakage guard first.** Before you train a single model, write
   the shuffle-label sentinel and the train/serve parity check. Run them
   against a deliberately-leaky toy feature to confirm they fire. Then wire
   them into every training driver as a precondition.

2. **Use realistic execution assumptions from day one.** Buy at ask, sell at
   bid, apply slippage. Model the spread as observed, not assumed. For options
   specifically, never price exits with constant IV. If you do not have an IV
   path, price the exit from the actual historical chain quote.

3. **Adversarially verify every promising finding from at least three
   independent angles.** A single backtest result is never sufficient. Ask:
   does the shuffle-label control land at chance? Does the train/serve parity
   check match? Does the result survive a 1-day-embargo purged walk-forward?
   Does it survive worst-case execution? If any one of those fails, the
   finding is not real.

4. **Document every retirement reason in a postmortem.** The retirements are
   the real research output. A repository of honest, specific postmortems is
   more valuable to the next researcher than any single backtest, because it
   teaches them the local failure modes of the asset and the market regime
   they're working in.

5. **Be especially suspicious of beautiful numbers.** A 95% win rate on a
   liquid intraday options market is not a discovery; it is a bug. A Sharpe
   above 2 on 0DTE with a smooth equity curve is not a discovery; it is a
   pricing assumption. The market is approximately efficient at the
   timescales this project operates on, and the prior on "we found a 4x
   profit factor" should be very low.

6. **Treat the engine and the model as separate projects.** The execution
   stack — order management, position recovery, reconcile, EOD safety — has
   to be correct independently of whether any given model has edge. Build it
   to that standard. Most of this repository's residual value is in that
   layer.

The honest summary of six months of research: we did not find a tradeable
edge in TSLA 0DTE microstructure under realistic execution assumptions, and
the project's most useful artifact is the harness and the postmortems that
explain why.

If you are reading this because you want to try anyway: good. Build the
leakage guard first.
