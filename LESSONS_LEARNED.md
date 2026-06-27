# Research record

A six-month research log on TSLA 0DTE options. What we tried, what survived,
what didn't, and what the failure modes teach about retail-observable
microstructure. This is a field report, not a marketing document. Numbers
below are the numbers we measured; postmortems are linked under
`docs/research-notes/`.

---

## Context

We started with a question that has been asked, badly, many times: does
retail-observable L2 microstructure on a single liquid name (TSLA) yield a
capturable edge after realistic execution costs? "Retail-observable" is the
load-bearing word — not SIP-vs-direct-feed timing arbitrage, not internalizer
flow inference, not colocated matching-engine games. The features a self-funded
researcher with an IBKR account and a Databento subscription can actually
reconstruct: microprice, order-flow imbalance, depth imbalance, trade-sign
autocorrelation, VPIN, queue-position proxies, ToB churn, simple iceberg
heuristics. We wanted to know whether anything in that observable set still
prints after the bid/ask wall and the retail latency floor.

We built the cleanest research stack we could afford. The training dataset is
Databento L2 from 2022-09 through 2026-05 (~3.7 years TSLA full book), and every
engineered feature was constrained at design time to be reconstructible from a
live IBKR L2 stream — no feature we couldn't serve in production. The
validation harness layers `leakage_guard.py` (pre-flight feature audit), a
shuffle-label sentinel (production AUC vs. shuffled-label control AUC,
side-by-side, on every training run), and purged k-fold walk-forward with
embargo. The harness is opinionated and slow on purpose. It caught our own
mistakes; it would have caught them earlier if we'd built it earlier.

We ran roughly six months of experiments — five generations of models, dozens
of candidate features, several engine rewrites, and one full strategy research
sweep. Most of the candidate strategies are now retired. The negative results
in this document are the answer to the original question, not a failure of
methodology. The methodology itself — the validation harness, the engine, the
postmortem discipline — is the durable artifact. If we did this again on a
different name or in a different regime, we would reuse all of it.

Each finding below is dated and locatable in `docs/research-notes/`. The
postmortems are the actual research output; the code is supporting evidence.

---

## Finding 1 — Lookahead leakage via `ret_300s` (model001 / model002)

**Dated**: 2026-05-22. Postmortem: `docs/research-notes/FINAL_VERDICT_m001_m002.md`.

### What we built

XGBoost ensembles over L2 book features sampled at 1-second cadence and
ensembled across 15/30/60-minute prediction horizons, with a cascade exit
(multi-tier take-profit, trailing stop, EOD force close). The full feature set
included microprice, OFI at the top 5 levels, depth imbalance, trade-sign
autocorrelation lags, a rolling VPIN bucket estimator, and assorted churn
counters. Trained on ~2.5 years of TSLA L2 from Databento with options-leg
payoffs simulated against historical chain quotes (EODHD). On the canonical
joint backtest the m001 + m002 stack reported WR 93.8%, PF >4, and an
implausibly smooth equity curve over the validation window.

### How we caught it

The shuffle-label sentinel. We run every production training pipeline twice in
parallel: once on real labels, once on a uniformly permuted copy of the same
labels. A clean model should drive shuffled-label AUC to ~0.500 and the real
model AUC to whatever the true signal is worth. On m001/m002, the shuffled-label
AUC came back at ~0.5598. Production AUC on the real labels was ~0.5605. The
delta — 0.0007 — was metric noise. Both signals had the same source.

That 0.56 floor on shuffled labels is the diagnostic. With permuted targets,
the model has no causal access to the future; the only way to clear 0.500 is to
read the future through a feature. The model wasn't predicting; it was reading.

### Root cause

`ret_300s` had been computed in the training feature pipeline as the return over
the 300 seconds *after* each row's timestamp, then naively included in the
feature matrix. It was the strongest feature in the model by XGB gain. It was,
literally, the label shifted by five minutes. The 95% win rate was a price
oracle running on a 300-second lead.

It survived initial review because the feature dataframe was built by a
vectorised pipeline and the shift sign was buried under a `groupby().shift(-N)`
where `-N` looks the same as `+N` to anyone speed-reading. The shuffle-label
sentinel does not care about code review aesthetics; it would catch it again.

### Clean rebuild

We removed `ret_300s` and audited every other feature for the same class of
defect (`leakage_guard.py` now checks every shift direction and rejects any
feature whose maximum source-timestamp exceeds the row timestamp). Clean OOS
WR drops to ~51% — essentially null on directional binary classification.
Profit factor collapses below 1 once realistic spreads are applied. Both models
were retired the same day.

### Lesson

Feature lag must be lag-traceable, mechanically, to data strictly preceding the
prediction timestamp. The shuffle-label sentinel catches this entire category
of bug in <30 seconds of compute. Every training run should have one.

A secondary lesson, more cultural: a 93.8% WR backtest should be treated as a
bug report, not as a result. We treated it as a result for several weeks. That
was the most expensive mistake of the project, measured in human-time spent
deploying and operationalising a leaked model. The validation harness exists
to prevent that mistake — but the harness only works if you actually believe
its output. We didn't, initially. We do now.

---

## Finding 2 — Edge exists; the bid/ask wall eats it (model007)

**Dated**: 2026-05-23. Postmortem: `docs/research-notes/m007_walkforward_verdict.md`.

### What we built

A clean-room rebuild after the m001/m002 retirement, designed from the start
to be leakage-resistant. Purged 5-fold walk-forward with embargo (24h gap on
either side of every fold boundary), shuffle-label sentinel pre-flighted on
every fold, `leakage_guard.py` enforced before training. Four exit variants
were swept across each fold to test for exit-policy overfitting:

- `fast_scalp_30_15_15m` — 30bp target, 15bp stop, 15-minute horizon
- `symmetric_30_30_15m` — symmetric 30/30, 15-minute horizon
- `med_swing_50_25_30m` — 50bp target, 25bp stop, 30-minute horizon
- `big_swing_80_40_60m` — 80bp target, 40bp stop, 60-minute horizon

Feature set was the lag-cleaned subset of m002: microprice, OFI, depth
imbalance, trade-sign autocorrelation, VPIN bucket estimator, ToB churn rate,
trade-size percentile, and a Kyle's lambda proxy estimated on 5-minute rolling
windows.

### What we measured

OOS AUC of 0.51-0.54 persistent across all 5 folds, all 4 exit variants. The
lift is small but it survives shuffling, embargo, and re-runs on held-out time
slices. We are confident it is signal, not noise.

At MID-price execution (synthetic mid of the historical bid/ask quote), profit
factor came in >1 on several fold × exit combinations — most reliably on
`med_swing_50_25_30m` and `big_swing_80_40_60m`.

### What killed it

Replacing MID with realistic execution prices. We re-ran every fold under three
spread scenarios:

1. MID (the optimistic baseline)
2. EODHD historical bid/ask (the honest scenario for retail)
3. Bid/ask + 1 tick of slippage (the conservative scenario)

On TSLA 0DTE, the EODHD historical spread is 5-25% of premium even at peak
liquidity windows (09:45-10:30 ET, 14:30-15:30 ET), and widens above 30% in the
dead zones. Under scenario 2, PF < 1 on every fold and every exit variant.
Under scenario 3, PF < 0.8.

The signal exists at our resolution; the bid/ask wall eats it before retail
execution can land. That is the entire finding.

### Microstructure framing

This is a classic execution-cost wall, not a signal absence. The L2 features
we engineered carry real, small, persistent directional information about the
next 15-60 minutes of TSLA price action. With prop-shop infrastructure — DMA
to lit venues, NBBO-tight effective spread, colocated matching engine, sub-ms
roundtrip — those same signals might cross the profitability threshold. From a
retail execution path that routes through IBKR's smart router (PFOF-adjacent
internalizers, SIP-lag NBBO calculation, 50-200ms API roundtrip), they do not.

The half-life of the edge in our feature set is short enough that the bid/ask
spread on a 0DTE option dominates the expected PnL of every signal we
generated. There is no clever exit policy that fixes this; we tried four and
they all break under realistic execution.

### Lesson

Backtest at MID is optimistic and routinely misleading for retail options
research. The bid/ask wall is the single largest source of fictional alpha in
0DTE backtests. Re-run at realistic spread before celebrating any result.
Better: run all three scenarios (MID, real bid/ask, bid/ask + slip) in parallel
during the harness sweep, and treat the worst as the headline.

---

## Finding 3 — Flat-IV pricing artifact (m011-1)

**Dated**: 2026-05-26. Postmortem: `docs/research-notes/m011_1_iv_artifact.md`.

### What we built

`m011-1` is the morning-continuation strategy on the m011 voter ensemble.
Entry signal: continuation of the overnight gap during the 09:35-10:30 ET
window, gated by a 3-of-5 model voter. Exit: 13:00 ET force-close or 50bp move
on the underlying, whichever first. Reported intraday Sharpe ~2.73 on ~1 year
of paper-replay validation. $2.5K → $79K over 3.4 years at 10% 0DTE position
sizing. We were briefly very excited about this one.

### What killed it

The option-leg P&L in the replay engine assumed constant implied volatility
from entry to exit. The strategy is morning-only, holding for 1-4 hours into a
13:00 ET window. 0DTE IV crushes hard through the day — particularly between
10:00 and 13:00 ET — and the strategy was unknowingly long that crush. The
constant-IV assumption was paying us for the IV decay it should have been
charging us for.

We replaced the flat-IV pricer with an empirical IV path reconstructed from the
EODHD chain quotes themselves (per-strike, per-minute IV interpolated from the
quoted mids). On the same trades, with the same entry/exit logic, intraday
Sharpe collapsed from 2.73 to ~0.35. Per-trade expectancy dropped 80%. Equity
curve flattens to noise around zero.

### Lesson

Option-leg backtests need a stochastic IV model, or — more defensibly — the
realized IV path computed from contemporaneous chain quotes. `delta × stock
return` on a 0DTE leg without IV dynamics is a backtest artifact, full stop.
On 0DTE specifically, vega and theta dominate delta over 1-4 hour holds, and
ignoring vega means the backtest is unaware of half its own PnL.

This generalises beyond TSLA: any 0DTE or near-dated options backtest that
quotes a flat IV should be treated with suspicion until the IV path is shown.

---

## Finding 4 — Self-referential baseline (m012-5)

**Dated**: 2026-05-24. Postmortem: `docs/research-notes/m012_5_self_ref.md`.

### What we built

`m012-5` is the macro-feature voter for the m012 multi-day swing model.
Among its features was a "TSLA proxy" baseline, intended to capture
sector-relative dislocation. The construction: a scaled blend of QQQ and a
small Tesla-adjacent basket, with the scaling coefficient (~0.6) fit empirically
on a rolling window. AUC came in at 0.61 OOS, which would be a strong result at
that horizon. The voter was about to be promoted into the next training cycle.

### What killed it

The rolling fit of the scaling coefficient pulled from same-day TSLA returns.
The "baseline" was therefore not actually a baseline — it was a derived
function of the target variable, computed on overlapping data. Same class of
defect as `ret_300s` (Finding 1), expressed through a different mechanism. The
shuffle-label sentinel flagged it; we audited the data lineage and confirmed
the leak.

We rederived the baseline with prior-day-only data (scaling coefficient frozen
at the previous session's close). AUC collapsed from 0.61 to 0.503. The voter
was retired.

### Lesson

Every "baseline" or "reference" series in a feature pipeline needs an explicit
audit trail showing (a) the exact source data and (b) the maximum source
timestamp that could have contributed to the value at row `t`. If you can't
answer (b) for every feature, you have a leak and don't know about it yet.

`leakage_guard.py` now requires a `max_source_ts <= row_ts` invariant for
every column, declared by the feature author and verified mechanically against
the data lineage. Features without that declaration cannot enter training.

---

## Finding 5 — Transformer null at architectural ceiling (m013)

**Dated**: 2026-06-18. Postmortem: `docs/research-notes/m013_transformer_null.md`.

### What we built

An encoder-only transformer on the raw L2 event tape (not on engineered
features — the model was given the tokenised event stream and asked to learn
its own representations). v1 at 398K params (sanity-check scale), v2 at 25M
params (the architectural ceiling we could afford on a single retail GPU
budget). Full train/serve parity protocol: the tokeniser used in training is
the same tokeniser used in the live inference path, byte-for-byte. Honesty
checkpoints written into the design doc: stated prior (we expected null),
shuffle-label control runs alongside production runs, walk-forward folds with
embargo identical to the m007 harness.

### What we measured

Per-fold AUC 0.50-0.52 across 4 folds. Shuffled-label control AUC: 0.50-0.51,
inside the confidence interval of the production AUC on every fold. The model
is at null.

We checked the obvious failure modes — tokeniser bugs, padding artifacts,
position-embedding inversions, fold contamination — and found none. The v1
model also runs at null, ruling out capacity. The training loss curves
descend monotonically and plateau, so it's not an optimisation failure.

### What this tells us

At the architectural ceiling we could afford, retail-visible L2 microstructure
on TSLA does not carry signal above the noise floor at retail-observable
latency. The negative result is informative: it tightens our prior that
m007's 0.51-0.54 AUC was approximately the ceiling of what is extractable
from this feature set, regardless of model complexity. A larger transformer
trained on more data might lift this, but the academic literature on
short-horizon L2 edges suggests not by much — short-horizon book signals
decay in microseconds, well below the latency floor of any retail execution
path.

### Lesson

Negative results from honestly-run experiments are valuable. They constrain
the prior for the next experiment. m013's null tells us that throwing model
capacity at this feature set is unlikely to help; the next-generation work
should attack the latency wall (Finding 2) rather than the model.

---

## What survives

The strategies are retired. The infrastructure isn't.

- **The engine** (`project003/`) — production-grade, 382 tests pass. Strategy
  state machine (CLOSED → INTENT → OPEN → PENDING_SELL → CLOSED), allocator
  round-trip, crash-recovery boot reconstruction from a SQLite position
  registry, EOD watchdog thread, periodic reconcile against IBKR-side state,
  circuit breaker on broker calls, paper ↔ cash mode swap orchestrator that
  rebuilds the L2 stream and algo engine against the target gateway port
  without restarting the process. The OMS supports single-flight async exit
  jobs with deduplication and idempotency; the broker negotiation layer
  limit-chases with a market fallback.
- **The validation harness** — `leakage_guard.py` (mechanical feature-lag
  audit), shuffle-label sentinel (control AUC alongside every production run),
  purged k-fold walk-forward with embargo. This caught m001/m002, caught
  m012-5, and would have caught both earlier if it had existed earlier.
- **The dataset and tooling** — 3.7 years of cleaned Databento L2 for TSLA
  with engineered features that round-trip to a live IBKR stream. Training
  data layout, partitioning, and the IBKR-parity feature library are reusable
  for any new candidate name.
- **The research record** — every retirement has a dated postmortem in
  `docs/research-notes/`. The postmortems are the actual research output.
- **An honest answer to the original question** — at retail latency and
  execution costs, the L2 microstructure features we examined do not yield a
  capturable edge on TSLA 0DTE within our window of investigation. m007
  established the existence of a small persistent edge (AUC 0.51-0.54); m013
  established that the model side is not the binding constraint; Finding 2
  established that execution cost is the binding constraint.

---

## Recommendations for next-generation work

1. **Build leakage_guard FIRST**, before any training run. Run the
   shuffle-label sentinel alongside every production training pipeline. Treat
   the shuffled-label AUC as a first-class metric in every training report.
   Both controls caught real defects in our work and would have caught them
   sooner if they had existed sooner.

2. **Backtest at realistic bid/ask, not MID.** Run MID, real bid/ask, and
   bid/ask-plus-slip in parallel during every harness sweep, and lead with the
   worst as the headline number. The execution wall is most of the loss for
   retail microstructure work; the optimism of a MID backtest is a coin flip
   from a fictional result.

3. **If you have venue colocation, revisit the model007 candidate features.**
   The 0.51-0.54 AUC at our latency may cross the profitability threshold at
   sub-millisecond execution. The features themselves are not the problem;
   the path between feature observation and order fill is. A reader at a
   shop with DMA and NBBO-tight effective spread should not assume our
   negative profitability transfers to their stack — only our negative
   profitability at our stack.

4. **Match the cross-asset signal hop to your latency budget.** A CME ES
   futures feature received at AWS us-east-1 takes a ~30ms unavoidable
   network hop (CHI → NY fiber, ~17ms one-way + AWS ingress). Any signal
   with a half-life shorter than that decays before the model sees it. The
   research design has to be honest about its latency budget at the data
   level, not just at the execution level.

5. **Document every retirement in a dated postmortem.** The postmortems are
   the actual research output — the code is supporting evidence. A reader two
   years from now (possibly future-you) will trust a dated postmortem over a
   commit message. Build the discipline early; it compounds.

6. **Option-leg backtests need an IV path.** Any 0DTE or near-dated option
   strategy that quotes a flat IV in its backtest should be treated as
   unvalidated until the IV path is shown. m011-1's Sharpe-2.73 to Sharpe-0.35
   collapse is the cleanest demonstration of this we produced; it will not be
   the last instance of it in the broader literature.

7. **Treat suspicious wins as bug reports.** A 93.8% WR backtest is not a
   result; it is a pull request that has not been reviewed yet. The harness
   only works if you let it overrule your intuition. We learned this the hard
   way; the reader is invited not to.
