# Research Archive & Synthesis — TSLA 0DTE Strategy Search

**Archived 2026-05-22.** Complete record of the model/strategy search:
every model, every test, every idea, every result — and an honest
synthesis of what it all means.

---

## 1. Objective

Build a profitable strategy for leveraged TSLA 0DTE options, using the
data available.

## 2. Data inventory — what we have, and don't

**Have:** TSLA market-by-price order book (Databento `mbp-10`).
- `raw_l2/` — 103 GB raw: full 10-level book (price/size/**count**) +
  the complete event tape (add/cancel/modify/trade), 2022-09→2026-05.
- `book_features_v3/` — 49 GB processed: 48 features/tick distilled
  from the raw, leakage-fixed.

**Do NOT have:** any options data (no IV, skew, Greeks, option prices),
no other tickers / cross-asset, no fundamentals, no news/events.
Consequence: every strategy here = predict TSLA's underlying from its
order book, trade the option on that, P&L simulated.

## 3. Every model & test

| Model | Idea | Predicts | OOS result | Verdict |
|---|---|---|---|---|
| **m001** | v1 + mega XGB ensemble, flex-3/7, cascade exit | direction | v1 AUC **0.50** all 4 folds (36- & 42-feat) | dead — retired |
| **m002** | XGB order-book continuation + cascade exit | direction/continuation | ~51% WR, **−1.9%/trade**; 46-feat no better | dead — retired |
| **m003** | morning 9:30-10:00 read → daily direction | direction | v1 AUC **0.50**, 0 trades | dead |
| **m004** | morning read → multi-target | dir / vol / reversal | dir 0.485, **bigmove 0.566**, reversal 0.475 | dir+rev dead; vol faint |
| **full52** | direction, ALL 52 features incl order-counts | direction | folds 51 / 56 / 51 / 58% WR, avg/trade net **negative** | dead/breakeven |
| **m006** | exhaustive v3 features (228) → volatility | volatility | bigmove13 pooled **0.575** (vs m004's 0.566) | not strengthened |
| **straddle backtest** | trade the m006 volatility signal as a 0DTE straddle | P&L | **−0.4% to −1.4%/trade** at realistic 2-3% straddle cost | does not convert to money |
| **m005** | exhaustive features from RAW mbp-10 → volatility | volatility | *pending — raw data thawing from Glacier* | TBD |
| (2026-05-19 sweep) | 7 separate candidate strategies | various | all archived | dead |

## 4. The ideas tried — and what each showed

- **Order-book direction prediction** (m001, m002, m003, full52): the
  central idea — imbalance / walls / pressure / absorption predict which
  way TSLA goes. **~10 independent OOS tests, every one AUC ≈ 0.50.**
  TSLA's short-horizon direction is not predictable from its order book.
- **Continuation** (m002): "price moved, will it keep going?" — dead.
- **Volatility / magnitude** (m004, m006): "will TSLA make a big move,
  either way?" — the **only** target that beat a coin flip (AUC ~0.57).
  Real but faint. The straddle backtest then showed it does not beat
  0DTE option costs, and its high-confidence days don't even move more
  than average.
- **Mean-reversion** (m004 reversal): does the morning move reverse —
  dead (AUC 0.475).
- **Cascade / moonshot exit** (m001, m002): a good exit cannot rescue a
  coin-flip entry — proven.
- **Richer features** (full 52, 228 engineered, raw depth): more
  features never moved the result. The signal isn't a feature-engineering
  problem.

## 5. What we proved

1. **TSLA short-horizon direction is not predictable** from this
   order-book data. Conclusive — ~10 independent tests.
2. **Volatility is *faintly* predictable** (AUC ~0.57) but **not
   tradeably so** — it doesn't beat the cost of a 0DTE straddle, and the
   signal doesn't concentrate in the days you'd actually act on.
3. **The old "82% / 95% win rate" backtests were not real** — inflated
   by `ret_300s` lookahead leakage (a forward return used as an input
   feature) plus overfitting. Discovering this *before* trading real
   money is the single most valuable outcome of the whole effort.

## 6. The combination / ensemble question — honest analysis

The natural next thought: "combine all the models, find edge." Every
concrete form was considered:

- **Ensemble / voting** — averaging the models. An ensemble's edge is
  *bounded by its components*. Every component here is AUC ≈ 0.50.
  Averaging coin flips gives a smoother coin flip, not an edge.
  **0 + 0 + 0 = 0.**
- **Stacking / meta-model** — train a model on the base models' outputs.
  If the inputs are noise, the meta-model learns noise. (A meta-filter
  was already tried in earlier work.)
- **Regime-switching** — "use model A in regime X, B in regime Y." Needs
  (a) predictable regimes and (b) real conditional edge in each. We have
  evidence of neither — the volatility signal was 0.62 in 2025 and ~0.50
  in 2024/2026, which is noise lining up once, not a stable regime.
- **Agreement / confidence filter** — "trade only when models agree / are
  most confident." Already tested: the straddle backtest's confidence
  deciles. The **top-10%-confidence days moved *less* than average**
  (1.70% vs 1.89%). Concentrating on high confidence made it worse.
- **Multi-model system** (entry + exit + sizing models) — m001 *was*
  exactly this. A system built from edgeless parts is edgeless.

**Conclusion: there is no combination of these models that produces
edge.** This is arithmetic, not pessimism. You cannot ensemble, stack,
or vote your way from zero edge to positive edge. The components have to
have edge first, and — proven exhaustively — they do not.

## 7. Root cause

This isn't a modelling failure — it's a data-and-market reality.
Short-horizon TSLA direction is, to first order, a random walk; the
visible order book does not contain a retail-exploitable directional
edge. Volatility carries a whisper of predictability, but a whisper does
not beat the option premium you must pay. ~10 models, many feature sets,
many horizons all reaching AUC ≈ 0.50 is the market answering the
question.

## 8. What finding edge would actually require

Not another model on this data. Genuinely one of:
- **Different data** — live options data (IV surface, skew, dealer gamma
  positioning), cross-asset signals, or news/event feeds. Edge in options
  more often lives in the options market itself than in the underlying's
  order book. (Databento live MBO was priced at ~$1,500 and declined.)
- **A different edge type** — not statistical prediction of the move:
  e.g. liquidity provision, structural/mechanical edges. Different data,
  different infrastructure — a different project.

## 9. Preserved & reusable

Not wasted — all model-agnostic:
- `book_features_v3` — clean, leakage-free 3.7-year dataset.
- The walk-forward harnesses (`tools/m00*`) — a rigorous, leak-free
  validation framework.
- The execution + safety infrastructure (gateway, OMS, halt logic).
- The hard lessons: validate before believing; lookahead leakage; that
  order-book microstructure does not predict TSLA direction.

---

*Pending: m005 (raw mbp-10 volatility) runs once the Glacier restore
completes (~2026-05-23). It is the last untested stone; expectations are
low. This archive will be closed out after it reports.*
