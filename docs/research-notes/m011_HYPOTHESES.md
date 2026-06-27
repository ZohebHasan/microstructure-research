# Model 011 — Research Hypotheses

**Drafted 2026-05-22.** Untested angles surfaced during the post-mortem of
m001–m006 and the gamma / 10am / iceberg event studies. Each hypothesis
is specific, testable, has an explicit mechanism, and lists what would
constitute success or rejection.

See [`audit/RESEARCH_ARCHIVE_2026-05.md`](../RESEARCH_ARCHIVE_2026-05.md)
for what's already been exhausted (do not repeat).

---

## What's already exhausted — DO NOT REPEAT

- **Direction prediction** from book features (any aggregation, any horizon
  5min–EOD) via XGBoost. ~10 independent tests, all AUC ≈ 0.50.
- **Continuation / reversal** at short horizons (m002, m004 reversal target).
- **Sweep-recovery** at our latency (HFT-arb'd).
- **Iceberg / absorption-flag** trades at minute-scale (event study showed
  ~0% direction-adjusted forward return).
- **Friday afternoon continuation** (gamma-flow blunt test) — survived on
  35-day local fluke but died at 186 Fridays on full data.
- **Naïve straddle** on the m004/m006 volatility signal — loses at
  realistic 0DTE option cost; top-confidence days move *less* than average.

---

## Untested hypotheses

### H1 — Round-number-strike gamma attraction ★ run first

**Claim.** In the **last hour** (15:00–close), TSLA's price drifts *toward
the nearest $10 multiple* more often than chance, conditional on the book
showing one-sided pressure pointing the same way.

**Mechanism.** Round-number strikes ($420, $430, $440…) consistently
carry the highest open interest on TSLA's daily 0DTE chain. Dealers
short-gamma at those strikes hedge in a direction that pulls the spot
toward them as expiry approaches (the "pin" effect). We don't have OI
data, but round-number strikes are a *known proxy* for high-OI levels on
TSLA — robust enough to test.

**Test.**
- Per day: at 15:00, compute distance to nearest $10 multiple (in $ and
  in book-vol units), and direction (above/below).
- Compute close vs nearest-$10 distance at the close.
- Measure: P(close closer to nearest-$10 than at 15:00) vs the null of
  random walk (~50%).
- Stratify by book pressure at 15:00 (top-decile tick_pressure /
  absorption_intensity) — pin should be strongest when book confirms.
- Walk-forward per year. Block-bootstrap p-value.

**Data.** `book_features_v3` (just price + tick_pressure column). No
options data, no raw, no GPU.

**Cost & time.** ~$1 EC2, ~30 min. Existing harness pattern (m006 / gamma
flow style).

**Prior.** *Moderate.* Pin behavior is documented in equity microstructure
literature (Krishnan & Nelken on SPX, multiple studies on single-stock
0DTE post-2022). For TSLA specifically with daily 0DTE: plausible.

**Success criterion.** Walk-forward OOS hit-rate ≥ 54% with block-bootstrap
p < 0.05 AND profit after 3–5 bps stock friction at any reasonable
position sizing.

---

### H2 — Sequence models on raw event tape

**Claim.** LSTMs / transformers operating on the raw per-event mbp-10
sequence detect sequential micro-patterns XGBoost on aggregated features
cannot — specifically the *order* and *micro-timing* of add/cancel/trade
events that precede directional moves.

**Mechanism.** XGBoost on aggregated features (means, stds, slopes over a
window) destroys ordering and exact micro-timing information. A
sequence model with attention can weight specific recent events and
their temporal relationships — closer to how real microstructure
patterns (sweep+refill, iceberg+absorption, quote-flicker bursts)
actually unfold.

**Test.**
- Input: window of the last N events (e.g., last 200 events) from the
  raw mbp-10 — action, side, depth, price, size, book state at each.
- Target: forward stock direction over 30 s / 5 min.
- Architecture: small transformer encoder (~1–5M params) or LSTM, with
  walk-forward train/test.
- Compare OOS AUC to the same target predicted by XGBoost on aggregated
  features over the same window.

**Data.** Raw mbp-10 (after Glacier restore — m005 will share the same
data). Plus a GPU box for training.

**Cost & time.** ~$50–200 (G4 / G5 GPU box for 2–3 days of training +
walk-forward).

**Prior.** *Uncertain.* XGBoost is usually competitive on tabular but raw
sequences are where attention-based models shine. Honest expectation:
modest improvement on AUC if it works (0.52–0.55), still has to clear
costs. Not a magic-bullet bet but a genuinely untested architecture.

**Success criterion.** OOS AUC ≥ 0.55 on a holdout year *and* feature
importance / attention shows interpretable sequential patterns (sanity
check vs noise-fitting).

---

### H3 — Multi-day horizon directional prediction

**Claim.** At 1–5 day horizons (longer than HFT-relevant, shorter than
fundamental-fund-relevant), simple structural features (prior return,
prior 5-day vol, day-of-week, days-to-monthly-OPEX) carry weak but
positive directional information that survives costs because daily-scale
trading has much lower frictions and competition is thinner.

**Mechanism.** The "middle horizon" (1d–1w) is too slow for HFT to bother
with and too short for fundamental quants to express. Structural flows
(retail momentum, ETF rebalancing, OPEX-week charm/vanna unwinds) play
out on this scale.

**Test.**
- Build daily-level features: prior 1/3/5/10-day return, prior realized
  vol, day-of-week, days-to-monthly-expiration, days-since-earnings (if
  we can derive from data).
- Train XGB / logistic / linear models predicting next 1/3/5-day return
  sign.
- Walk-forward annually, block-bootstrap p, transaction cost sensitivity.

**Data.** `book_features_v3` aggregated to daily OHLC + features. We have
3.7 years (≈ 931 days) — enough for a daily model but only 4-5
walk-forward folds.

**Cost & time.** ~$1, ~30 min. Trivial harness.

**Prior.** *Weak.* Academic literature broadly: daily-scale single-name
prediction is hard. TSLA-specific (retail-driven, momentum-prone) might
differ but the prior is dim.

**Success criterion.** OOS Sharpe ≥ 0.8 net of 5 bps friction per round-
trip, across at least 3 OOS years.

---

### H4 — Pure-price technical patterns

**Claim.** Classical chart patterns (support/resistance break, moving-
average crosses, opening-range breakout/failure) on TSLA carry
information our microstructure-feature models miss.

**Mechanism.** Self-fulfilling — many traders watch the same levels;
collective behaviour creates real structural effects at those levels.

**Test.**
- Compute: 20/50/200-day MAs, intraday highs/lows, opening range, prior
  swing highs/lows.
- Events: cross-above-20-DMA, opening-range-break, ORB-failure, etc.
- Per event, forward 1d / 3d / 5d return, walk-forward.

**Data.** v3 daily aggregates + intraday prices.

**Cost & time.** ~$1, ~30 min.

**Prior.** *Very weak.* Decades of academic work shows technical signals
on liquid stocks are mostly noise after costs. Including here for
completeness — *do not raise expectations*.

**Success criterion.** Same as H3.

---

### H5 — Detect-hedge-in-progress (event-conditional reactive trade)

**Claim.** A dealer's gamma hedge against a sudden price move doesn't
happen instantaneously — it executes over 10–60 minutes via VWAP-style
algos. The first 1–2 minutes of that hedge leave a *specific signature*
in the order book (persistent one-sided trade aggression, regular small
market orders at near-fixed intervals, asymmetric depth depletion). If
that signature is reliably detectable in minute 1, the next 10–30
minutes can be traded *with* the dealer's continued hedge.

**Mechanism.** Reactive trade — recognize a hedge that's already started,
ride the remaining tail. Not predicting the dealer; following them by
seconds–minutes instead of microseconds.

**Test.**
- From the raw event tape: detect "VWAP-algo signature" windows —
  persistent one-sided trade direction over N seconds, with size/timing
  patterns characteristic of execution algos.
- For each detected event, measure forward stock direction over 5 / 15 /
  30 minutes.
- Walk-forward, OOS hit-rate + P&L vs costs.

**Data.** Raw mbp-10 (after thaw — m005 reuses).

**Cost & time.** ~$5–10 EC2, ~1–2 hours of compute. Reuses the m005 raw-
data pipeline.

**Prior.** *Moderate.* The signature *does* exist; the question is
whether retail-grade detection latency is fast enough to ride the
remaining tail before HFT arbs it out. Probably 5–15 min residual tail
is realistic.

**Success criterion.** OOS hit-rate ≥ 56% on detected events with mean
forward move > 5 bps after costs.

---

### H6 — Calendar / strike features added to existing models

**Claim.** Adding three calendar/structural features — (a) distance to
nearest $10 multiple, (b) days-to-monthly-OPEX, (c) day-of-week — to the
existing m004 / m006 setups will *modestly* lift their AUC because they
encode the gamma-mechanical flow without needing options data.

**Mechanism.** The current models had only microstructure features. The
gamma-driven character of TSLA is mostly *calendar-and-strike*
conditioned, not microstructure-conditioned. Adding those conditioners
gives the model a way to know "this is a high-gamma day near a
gamma-attractor strike."

**Test.**
- Re-run m006 walk-forward with the three additional features.
- Compare OOS AUC pooled and per year vs the baseline.

**Data.** Existing v3 + simple-to-derive calendar features.

**Cost & time.** ~$2, ~1 hour. Quick add-on to existing harness.

**Prior.** *Faint.* Most likely a small improvement at best; could also
introduce overfitting on the small training sets. Run as a low-cost
ablation, not a hero bet.

**Success criterion.** Lift bigmove13 pooled OOS AUC from 0.575 to ≥ 0.60
*and* lift the high-confidence day mean |move| above the straddle cost.

---

## Priority order

1. **H1** — round-number strike. Cheap, specific, testable now, plausible
   mechanism, doesn't need raw data thaw or GPU.
2. **H3** — multi-day horizons. Cheap, ~$1, tests a different timescale.
3. **H5** — detect-hedge-in-progress. Needs raw data (shares m005's
   thaw); moderate prior; best of the raw-data hypotheses.
4. **H6** — calendar features ablation. Quick low-cost add-on.
5. **H2** — sequence models on raw events. Bigger investment ($50–200,
   2–3 days); save for after the cheaper ones report.
6. **H4** — pure-price technical patterns. Very weak prior; only run if
   nothing else worked.

## Standing methodology rules (apply to every hypothesis)

- **Strict walk-forward** train/test split. No peeking.
- **Block-bootstrap p-value** on aggregate OOS returns (block ≥ 5 days).
- **Random-sign null benchmark** on the same trade dates — confirm null
  Sharpe ≈ 0.
- **Per-year stability** report — single fold positives mean nothing.
- **Transaction cost sensitivity** grid (1 / 2 / 3 / 5 / 10 bps).
- **Multiple-testing awareness** — when running grids of variants, the
  walk-forward parameter selection step *is* the correction; do not
  cherry-pick the best variant after seeing OOS.
- **Failures reported with the same rigor as successes.**

## What "success" looks like overall

A walk-forward OOS Sharpe of **≥ 1.0** net of realistic costs across at
least 3 independent years, with block-bootstrap p < 0.05 and stable per-
year behaviour. Anything less is noise dressed up; anything more is
suspicious and gets re-audited for leakage.

If all six hypotheses fail at that bar, the honest conclusion is the one
already documented: this dataset on this stock at retail latency without
options data does not contain extractable alpha — and the next move is
acquiring different data (options surface, cross-asset, news/event) or
accepting the answer.
