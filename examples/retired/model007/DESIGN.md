# Continuation Model — Design

**Date:** 2026-05-22
**Purpose:** Predict the *duration* of a TSLA directional move so we can
buy 0DTE calls/puts in the move's direction with confidence that justifies
0DTE option economics.

This is a **clean-room rebuild**. The prior `m002` (XGB continuation) was
retired today (2026-05-22) — its 95% WR was leakage (`ret_300s` used as a
feature). The broader 0DTE search archived ~10 models, all coin-flip OOS
on this dataset. This rebuild proceeds under explicit user instruction to
do it "Wall Street tier" and report the honest verdict.

---

## 0. Cost wall (the bar we must beat)

From the m002 v3 walk-forward postmortem:

- ~1.19 % round-trip drag (slippage + commission, real EODHD spreads)
- ~0.35 %/min 0DTE theta decay on ATM premium
- A no-edge 0DTE strategy loses **≈ −3.6 %/trade** with these assumptions.

To deploy, the strategy must produce *expected per-trade* PnL meaningfully
above zero **after** these costs. Anything ≤ +0.3 %/trade is in noise.

---

## 1. Problem framing

**Continuation:** conditional on a directional impulse firing at time `t`
in direction `d ∈ {UP, DOWN}`, will the price extend at least `+Y%` in
direction `d` before retracing `−Z%`, within time horizon `T`?

We will **not** predict next-tick direction (the m002 trap — and AUC ≈
0.50 everywhere on this data). We predict the triple-barrier outcome
*conditional* on a trigger. Two facts must both hold for edge:

1. **Conditional base rate ≠ 50 %.** P(up-hit | trigger UP) materially
   above 50 % for some trigger.
2. **Model AUC > 0.50** above and beyond the base rate, with calibrated
   probabilities, on strict OOS.

---

## 2. Triggers (multi-trigger sweep)

A trigger is a (timestamp, direction) candidate. We sweep many trigger
families and let the validation decide which (if any) carry signal.

| Family | Definition | Variants |
|---|---|---|
| MOMO_30s | back-30s return crosses ±R | R ∈ {0.15, 0.20, 0.30}% |
| MOMO_60s | back-60s return crosses ±R | R ∈ {0.25, 0.40}% |
| BREAKOUT_5m | price exceeds 5-min rolling high/low by ≥ 1 tick | (single) |
| VOL_BURST | trade_arrival_rate ≥ rolling-30m q95 + directional bias | (single) |
| ABSORPTION | absorption_intensity ≥ rolling-30m q90 + directional bias | (single) |
| OFI_IMPULSE | imb_weighted_10 z-score ≥ 2.5 over rolling 30m | (single) |

Each trigger debounced to 1 fire per (family, direction) per 60 s.
A "warmup" of 30 min from session open is required before any trigger
can fire (matches s3b leak-free convention).

---

## 3. Labels (triple-barrier, leak-free)

For each candidate (t, d):

```
upper barrier  = price(t) * (1 ± Y/100)   (direction d)
lower barrier  = price(t) * (1 ∓ Z/100)   (against d)
time barrier   = t + T minutes
```

**Label:** which barrier hit first ∈ {UP_HIT, DOWN_HIT, TIME_HIT}.
**Duration:** time from t to first hit (seconds).

Barrier grids tested:

| (Y, Z, T) | Notes |
|---|---|
| (0.30 %, 0.15 %, 15 min) | fast scalp, 2:1 R |
| (0.50 %, 0.25 %, 30 min) | medium 2:1 |
| (0.30 %, 0.30 %, 15 min) | symmetric, pure direction |
| (0.80 %, 0.40 %, 60 min) | swing |

Labels computed forward; **only the label is forward** — features never
peek beyond `t`.

---

## 4. Features (strictly backward-only)

**Forbidden inputs** (enforced by `leakage_guard.py`):

- `ret_10s`, `ret_30s`, `ret_60s`, `ret_300s` — stored as **forward**
  returns in v3 (data.md §4a note). These are the m002 leak.
- Any function of `price[t+ε:]` or `timestamp > t`.

**Allowed feature groups** (~80–100 columns total):

- **OB-snapshot** (48): the v3 imbalance/wall/spread/depth-velocity/
  absorption/levels/order-count/event-flow/trade groups. These are
  computed as-of-event from the L2 book → naturally backward.
- **Backward returns from price**: `ret_back_{10,30,60,180,300,900}s`
  recomputed from the `price` column (NOT the bucket).
- **Realized vol**: rolling 5/15/30 min sum-of-squared backward returns.
- **Amihud illiquidity**: `|ret_back_60s|` / `trade_intensity` rolling.
- **Trigger context**: magnitude crossed, time-of-day (sin/cos of
  minute_of_day), session VWAP distance, dist from session O/H/L,
  count of prior triggers today, seconds since last trigger.
- **Multi-resolution context**: imbalance change over last 30/60s,
  spread percentile rolling, depth velocity change.

---

## 5. Validation protocol

**Leak audits (run before any model):**

1. `leakage_guard.assert_no_forbidden(X)` — hard fails if any forbidden
   col is in feature matrix.
2. `leakage_guard.assert_timestamps_strict(X, t)` — every feature value
   timestamped ≤ t.
3. Shuffle-label smoke test: retrain on shuffled labels, AUC must drop
   to ≈ 0.50 ± 0.02. If higher → silent leak; debug before continuing.

**Walk-forward** (5 strictly OOS folds):

| Fold | Train | Test |
|---|---|---|
| F1 | 2022-09 → 2023-12 | 2024 H1 |
| F2 | 2022-09 → 2024-06 | 2024 H2 |
| F3 | 2022-09 → 2024-12 | 2025 H1 |
| F4 | 2022-09 → 2025-06 | 2025 H2 |
| F5 | 2022-09 → 2025-12 | 2026 H1 |

- **Purge:** drop training candidates whose label window overlaps test fold.
- **Embargo:** 1 trading day buffer between train end and test start.
- **No final-weights training on full history** — that was the s3b leak.

**Combinatorial Purged CV** (López de Prado) for hyperparameter selection
inside training, separate from the walk-forward evaluation.

---

## 6. Models

1. **XGBoost multi-class triple-barrier classifier** — `P(UP_HIT)`,
   `P(DOWN_HIT)`, `P(TIME_HIT)`. Trade when `P(UP_HIT) − P(DOWN_HIT) ≥ τ`.
2. **XGBoost regression on log-duration** (conditional on barrier hit) —
   used for time-aware exit / sizing.
3. **Cox PH survival model** on time-to-reversal — orthogonal hazard-
   based confidence; ensemble candidate.
4. **Calibrated logistic regression** — baseline / sanity floor. XGB
   must beat this OOS or the gain is overfit.

---

## 7. Backtest (realistic 0DTE)

Pricing source per date `d`:

- `d ≥ 2023-10-03`: real **EODHD ATM chain** bid/ask/IV/delta/OI.
- `d < 2023-10-03`: Black–Scholes with HV from prior 30-day realized vol
  (`stk_minute.stk_rv_30`).

Entry:

- Buy ATM 0DTE call (UP) or put (DOWN) at trigger fire time, paying ask
  + 1 tick slippage.

Exit cascade (matched to 0DTE theta):

- T1 +10 % premium → sell half
- T2 +50 % premium → sell remainder
- Stop −25 % premium
- Trail −10 pp from peak once peak ≥ +30 %
- Time stop = min(`t + 15 min`, 15:55 ET)

Position sizing: **fixed $1 000 notional per trade**, linear (no
compounding) for honest per-trade PnL. Compounded equity curve reported
separately.

---

## 8. Reporting

- Per-fold and per-year: trade count, WR, avg/trade, PF, Sharpe, max DD.
- Bootstrap 95 % CI on Sharpe (1000 bootstraps).
- Deflated Sharpe (Bailey & López de Prado) accounting for τ-grid &
  trigger-grid multiple testing.
- Equity curve plots per fold.
- Calibration plot (predicted vs realized P(UP_HIT) deciles).
- Sensitivity to (Y, Z, T) and τ.
- **Honest verdict:** state whether per-trade expectancy ≥ +0.3 % AFTER
  cost wall, OOS, across ≥ 4 of 5 folds. If yes → deployable candidate.
  If no → null result, archive.

---

## 9. File layout

```
audit/continuation_model_2026-05-22/
├── DESIGN.md           ← this file
├── README.md           ← results writeup (filled at end)
├── scripts/
│   ├── leakage_guard.py       hard rules, forbidden-col enforcement
│   ├── data_io.py             S3-streaming parquet reader (no local sync)
│   ├── triggers.py            multi-trigger candidate generator
│   ├── labels.py              triple-barrier + duration
│   ├── features.py            leak-free feature pipeline
│   ├── build_dataset.py       per-day driver → candidates parquet
│   ├── train_xgb_wf.py        walk-forward XGB w/ purge+embargo
│   ├── train_cox.py           survival model
│   ├── backtest_eodhd.py      real-spread option backtest
│   └── verdict.py             final per-year / per-fold reporting
├── data/                      candidate-level parquets (compact, ~MB scale)
├── weights/                   frozen per-fold XGB + Cox weights
└── results/                   per-fold metrics + equity curves + verdict
```
