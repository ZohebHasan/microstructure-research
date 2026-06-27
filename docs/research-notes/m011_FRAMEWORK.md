# 01-Series Framework — what we're building and why

**Drafted 2026-05-23** (after the 00-series retirement and the first
positive 01-series result). This is the meta-level doc — what the whole
01-series is trying to be, the model-numbering convention, and the
mathematical bar before any live deploy. The detailed per-model specs live
elsewhere (see "Where things live" at the bottom).

---

## 1. The shift from 00-series

**00-series (m001–m006) was:** train XGBoost on L2 microstructure features
to predict short-horizon stock direction. Across ~10 independent runs the
OOS AUC stayed at ≈0.50. Retired 2026-05-22 — see
[`../RESEARCH_ARCHIVE_2026-05.md`](../RESEARCH_ARCHIVE_2026-05.md) and
[`../m001_m002_final_verdict.md`](../) for the formal verdict.

**The lesson.** Predicting the next tick from book features at retail
latency does not work. HFT-grade firms collapse that edge in microseconds.
By the time we can act on a signal, the signal is consumed.

## 2. The 01-series bet, in one sentence

> The edge isn't in *predicting* the next price — HFT eats that. The edge
> is in *riding* mechanical flows that take **minutes to hours** to play
> out, because retail latency is fast enough for that timescale.

Everything in the 01-series follows from that statement.

## 3. The three structural forces we believe exist on TSLA

These are real causes, not statistical fingerprints. Each one has a known
mechanism in equity-microstructure literature.

1. **Dealer short-gamma hedging.** TSLA has daily 0DTE options. Customers
   are massively long calls → dealers are net short gamma → when price
   moves, dealers *must* hedge in the same direction → they amplify the
   move. Real, mechanical, well-documented. Plays out over 10-60 min via
   VWAP-style execution algos.
2. **Strike pinning.** High-open-interest strikes (round $10s on TSLA)
   attract price into the close because hedging activity intensifies as
   expiry nears. Documented in single-stock 0DTE post-2022.
3. **Calendar mechanics.** OPEX week, monthly expiry, day-of-week flows.
   Slow enough that retail latency captures them.

## 4. The portfolio thesis

No single one of these is huge. Morning continuation alone is +39 bp/trade,
~25 trades/year — about +10% CAGR stock-only.

**The ambition:** find **3-5 uncorrelated structural edges**, run them as
independent decision-makers sharing infrastructure (data feed, broker,
allocator, OMS), and let diversification do the heavy lifting.

Diversification math (toy version): five independent Sharpe-1.0
strategies → composite Sharpe ≈ √5 × 1.0 ≈ 2.2. That's the framework
target. Anything less is a useful base hit; anything more invites a
re-audit for leakage.

**The hard part isn't trade count.** It's finding edges that fire on
*different days*. If two strategies both fire on big-move days, they're
one strategy in disguise — stacking does nothing.

## 5. Model-numbering convention (final, 2026-05-23 evening)

**A `m0NN` is one executable trading system** — one *style* of trade with
its own entry, exit, sizing, and risk logic. Inside it live **sub-models**
named `m0NN-K` — small edges, signals, predictors, filters. Each system's
combiner produces a single trade decision per decision point.

**Two top-level systems. Each has its own combiner, sizing, exits, risk
gates. Capital allocator splits bankroll across them; they don't consult
each other.**

| Model | Role | Window | Trade shape |
|---|---|---|---|
| **m011** (breadwinner) | Intraday HFT | 10:00-15:55 ET | Multiple short trades/day, asymmetric stops, conjunction-of-voters |
| **m012** (swing) | Slower, mechanism-driven | Anytime (mostly morning) | 1-or-fewer/day, longer hold, bigger move |

### m011 sub-models — with active windows

Each sub-model declares the part of the session where it produces a
useful signal. The combiner enumerates *active* voters at each decision
point and runs conjunction-of-N on that set. No special "abstain" logic
needed; inactive sub-models simply aren't in the voter pool.

| Code | What | Active window | Status |
|---|---|---|---|
| **m011-1** | Trade-aggressor flow predictor (next-30 s buy/sell direction) | 10:00-15:55 ET | **AUC ~0.60 in training; validating** |
| **m011-2** | Detect-hedge-in-progress / VWAP-algo signature | 10:00-15:55 ET | Hypothesis |
| **m011-3** | Triple-barrier continuation classifier (former m007) | 10:00-15:30 ET (needs barrier room) | **Backtest re-running with realistic fills** |
| **m011-4** | News-event filter (gate; vetoes trades — not a voter) | Always | Hypothesis |
| **m011-5** | **Round-number / high-OI strike pin** (mechanism: gamma + dealer hedging) | **15:00-15:55 ET only** | Hypothesis — Tue (Massive) |
| **m011-6** | Dealer GEX positioning (information useful all day, edge concentrates in last hour) | 10:00-15:55 ET | Hypothesis — Tue (Massive) |
| **m011-N** | Combiner + sizing + asymmetric exits + risk gates | every 30 s | Build last |

**Design property: m011 fires structurally higher-conviction trades in
the last hour.** During 10:00-15:00 the active voter set is 4 (m011-1,
m011-2, m011-3, m011-6). During 15:00-15:30 it's 6 (pin joins). During
15:30-15:55 it's 5 (m011-3 drops out — no barrier room). 4-of-6 or 5-of-6
conjunction is rarer than 3-of-4 → last-hour trades are the most carefully
filtered ones m011 will take. Which is the right behaviour — theta drag
is worst at end of day, so trades there *should* be the highest conviction.

### m012 (swing) — sub-models

| Code | What | Active window | Status |
|---|---|---|---|
| **m012-1** | Morning continuation on top-decile big-move days | 10:15-13:00 ET | **PROVEN backtest** — Sharpe +2.73 OOS, n=86, p≈0; full validation pending |
| **m012-2** | Multi-day horizon directional bias | Pre-open / EOD | Hypothesis |
| **m012-3** | Vol-regime / OPEX-week filter | Always — gate | Hypothesis |
| **m012-N** | Combiner + sizing + exits | runs per signal | Build last |

### Why pin lives inside m011 (not a separate model)

Earlier drafts considered making round-number pin its own top-level
"m013 EOD pin trader." Final call: it's a sub-model of m011.

Reasoning:
- m011 is firing trades during 15:00-15:55 regardless. Pin's directional
  signal is *known structural information* about that window. Excluding
  it from m011's combiner leaves edge on the table.
- Pin alone has ~60 % WR; pin × (m011 conjunction) is structurally a
  stronger filter than either alone. Strictly additive.
- One trading decision per signal cluster (no two models double-bidding
  for capital at 15:15 ET on the same underlying move).
- Operational simplicity: one combiner, one OMS path.

If pin turns out to be powerful enough to deserve a separate sizing and
risk profile, we revisit. For now: voter in m011.

### Notes on naming history

The original `HYPOTHESES.md` (2026-05-22) used `m012`, `m013`, ..., for
individual hypothesis-tier strategies — old framing. The final framing
groups hypotheses into **sub-models inside m011 or m012**, by *trade
shape* rather than by individual edge. The hypotheses themselves are
unchanged; only their numbering moved.

## 6. The validation bar (mathematical battery, applies to every model)

Before any model goes from "promising backtest" → "paper trading" →
"live cash," it must pass:

1. **Deflated Sharpe Ratio** (Bailey–López de Prado 2014) — corrects the
   raw Sharpe for the number of variants searched. Target DSR ≥ 1.0.
2. **Probability of Backtest Overfitting** (López de Prado 2014) — split
   the OOS trade set repeatedly; check how often the walk-forward-picked
   variant is also the best on the held-out half. Target PBO ≤ 30%.
3. **Block-bootstrap robustness sweep** — re-run at block ∈ {3, 5, 10, 20}
   days, multiple RNG seeds. p-value should hold < 0.05 across all.
4. **Parameter sensitivity / neighborhood test** — perturb each input
   parameter by ±20%. If Sharpe collapses, it's an overfit point.
5. **Per-quarter and per-vol-regime stability** — per-year positives can
   hide quarter-level concentration. Look at the conditional return
   distribution.
6. **Realistic option fill modeling** — wider bid/ask on big-move days,
   IV crush during hold, slippage. Current backtests use Black-Scholes
   premiums and assume mid-fills; that overstates 0DTE returns by an
   estimated 30-60 % at 10% sizing.
7. **Paper-trade live, 1-2 months.** Only honest test before cash.

Failure on **any** layer halts that model. No exceptions.

## 7. What's "real" vs "modeled" right now — layered honesty

| Layer | Status |
|---|---|
| 1. Walk-forward OOS Sharpe on TSLA stock (m012-1 morning continuation) | **Measured** — +2.73, n=86, p≈0. Real numbers. |
| 2. 0DTE option return simulation (m012-1) | **Modeled** — uses real EODHD IV but Black-Scholes premium, no spread/IV-crush/slippage. **Biased optimistic.** |
| 3. m011-1 trade-aggressor predictor | **Validating** — AUC ~0.60 in training fold 1, full 5-fold + economic-value tests pending (~Sun evening). |
| 4. m011-3 triple-barrier classifier (former m007) | **Re-backtesting** — realistic-fill EODHD+BS simulator running on Mac, ETA ~60 min. |
| 5. Three independent models (m011, m012, m013) deploying together | **Architecture** — code-complete decision, sub-models still being built. |

The composite "$2,500 → $79K over 3.4 yr at 10% sizing" headline lives
in Layer 2 — modeled, biased optimistic. Real-money equivalent is
probably 30-60 % lower at the option level once we apply realistic fill
costs. The Sharpe of +2.73 on the stock is Layer 1.

## 8. The transformer sub-model (now m011-1) — outcome

**The original transformer plan** (drafted 2026-05-22 as "m013") tested
whether a sequence model could find directional alpha that XGBoost
couldn't. The v1 architecture (0.4M params, 9 features, 200-event windows)
returned **AUC 0.506 across 3 folds** — same as random, same as v1's
XGB attempts. v1 verdict written at `m013_v1_VERDICT.md`.

**The v2 retry** (38M params, 16 IBKR-recoverable features, 500-event
windows, 5 multi-task heads, bf16) returned the same null on the
direction-prediction heads (AUC ~0.50 at 5s / 30s / 2min / 10min),
BUT found a real signal on the **trade-aggressor-direction head**:
~AUC 0.60 stable across all 5 epochs of fold 1.

**That trade-aggressor predictor IS m011-1** — the first proper m011
(intraday-HFT) sub-model. It predicts whether the next 30 seconds of
trades will be majority buy-aggressive or sell-aggressive, given the
last 500 events. It is **not** a price predictor; it's a flow predictor,
useful as one input among many to m011's combiner.

**Pending validation** (~Sunday evening): finish all 5 folds, run the
3 honesty tests (baseline-vs-m011-1 head-to-head, flow-→-price correlation,
shuffle-label smoke test). If all pass, m011-1 graduates from "validating"
to "confirmed sub-model."

See `m013_v2_OVERNIGHT_STATUS.md` for the operational log of the v2 run
+ the 5 OOM-style issues fixed before training actually started.

## 9. Operational architecture (when models start deploying)

One trading process running on one server. Models share infrastructure:
- One data feed (L2 stream, option chain)
- One broker connection (IBKR gateway)
- One capital allocator (decides who gets capital when multiple want it)
- One OMS and one exit pipeline

Each model is its own Python module under
`project003/models/series_01/m0NN/`. Each owns:
- Its entry signal logic
- Its exit logic
- Its position state
- Its model weights or rules

They never communicate with each other. Diversification emerges from
their independent decisions on different days — not from any meta-model
that internally "balances" them.

## 10. Where things live

| What | Where |
|---|---|
| This framework doc | `audit/m011/FRAMEWORK.md` |
| Hypotheses backlog (now mapped onto m011-K / m012-K sub-models) | `audit/m011/HYPOTHESES.md` (numbering predates the reframe — see §5) |
| m012-1 (morning continuation) spec | `audit/m011/STRATEGY_morning_continuation.md` |
| m012-1 verdict + validation checklist | `audit/m011/STRATEGY_morning_continuation.md` |
| m011-1 (trade-aggressor) v1 verdict | `audit/m011/m013_v1_VERDICT.md` |
| m011-1 (trade-aggressor) v2 operational log | `audit/m011/m013_v2_OVERNIGHT_STATUS.md` |
| 00-series exhaustion record | `audit/RESEARCH_ARCHIVE_2026-05.md` |
| m011 / m012 deployable code (when refactored) | `project003/models/series_01/{m011,m012}/m{011,012}_NN_*/` |
| m011-1 (transformer) code as of now | `project003/models/series_01/m013/` (will move to `m011/m011_01_trade_aggr/`) |
| Backtest outputs / walk-forward CSVs | `audit/<topic>/` and `~/data/models/series_01/m013_v2/fold{N}/` on home box |

## 11. Open items as of 2026-05-23 evening

- [ ] **m011-1 validation completes** (~Sun evening): 5 folds + 3 honesty tests.
- [ ] **Dir refactor**: `series_01/m013/` → `series_01/m011/m011_01_trade_aggr/`
      and move `series_01/model007/` to `series_01/m011/m011_07_triple_barrier/`.
      Create `series_01/m012/m012_01_morning_continuation/`.
- [ ] **m012-1 validation battery** (§6, all 7 layers) — pending; the +2.73
      Sharpe is a backtest; needs DSR/PBO/sensitivity/realistic-fills check.
- [ ] **Massive options data lands Tue** — unblocks m011-2 (round-number pin
      with real OI) and m011-3 (dealer GEX positioning).
- [ ] **Build m011 combiner** once 2-3 sub-models are stable.
- [ ] **News pipeline** (EODHD news + X API basic) — feeds m011-4.
