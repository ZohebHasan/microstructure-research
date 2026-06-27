# m011 — Polygon-blocked components validation (2026-05-26)

## Summary in one sentence

**0 of 14 cleared the strict bar, 0 of 14 cleared the suggestive bar. The Polygon-blocked components — like the 4 chain-based voters validated in May 2023 — show no statistically significant directional edge on next-day TSLA returns over 672 OOS days.**

## Context

Building on `audit/m011/FINAL_STATUS_2026-05-23.md`, this run validates the 14
remaining m011 components that were marked "Polygon-blocked" in May 2023, now
that the Polygon massive.com $79/mo subscription is live. The actual data used
was the EODHD full chain parquet (`data/eodhd_full_chain.parquet`), which already
contains end-of-day Greeks, IV, OI, volume, and bid/ask for every TSLA option
across 675 trading days (2023-10-03 → 2026-05-22). Polygon's per-contract
intraday aggregates were not needed because the signals are chain-wide
statistics; EODHD provides equivalent end-of-day inputs.

3 of the 14 — m011-43 (Musk tweet detector), m011-44 (News NLP), and m011-81
(implied correlation arb) — still need paid data sources (X/Benzinga/multi-name
chain) and remain blocked. The remaining 17 components in this report cover
both the originally-tagged 14 and the 3 §7 pricing-anomaly slots that are
sometimes counted separately.

## Methodology

1. **Spot proxy** per day = put-call parity on the nearest-expiry ATM strike
   (S = C − P + K·exp(−rT)). This is continuous, unlike the strike-snapped
   proxy used in the May 2023 chain replay (which biased base-rate `up=` to
   42% — the corrected base rate is 47.3%).
2. Three independent backtests per component:
   - **v1** spec-direction, 1-day forward hold.
   - **v2** both signs × {1, 3, 5}-day forward holds, take best.
   - **v3** top vs bottom decile of the *continuous* feature, long top / short
     bottom 1-day hold (the cleanest "is there any signal here at all" test).
3. **Validation bar** (relaxed from §6 of the FRAMEWORK for daily granularity):
   - STRICT: n ≥ 200 AND hit ≥ 55% AND Sharpe ≥ 1.5 AND p < 0.01
   - SUGGESTIVE: n ≥ 100 AND hit ≥ 53% AND Sharpe ≥ 1.0 AND p < 0.05
   - else FAIL or INSUFFICIENT (n < 100)

The remaining validation layers (DSR, PBO, block bootstrap, parameter
sensitivity) were not run because no candidate even cleared the suggestive bar.

## Per-component table — best result across all 6 (sign × horizon) variants

| ID | Name | Type | n | Hit | Sharpe | p | Verdict |
|---|---|---|---:|---:|---:|---:|---|
| m011-26 | Call/put volume ratio | flow | 186 | 46.8% | 0.74 | 0.83 | FAIL |
| m011-27 | IV skew dynamics (25-Δ) | vol-surface | 103 | 49.5% | 0.46 | 0.58 | FAIL |
| m011-28 | IV term inversion | vol-surface | 353 | 46.2% | 0.60 | 0.93 | FAIL |
| m011-29 | Unusual options activity | flow | 366 | 51.6% | 0.55 | 0.28 | FAIL |
| m011-40 | Charm decay | dealer pos | 669 | 46.8% | 0.42 | 0.96 | FAIL |
| m011-41 | Vanna flow | dealer pos | 664 | 47.7% | 0.38 | 0.89 | FAIL |
| m011-42 | Net dealer delta | dealer pos | 647 | 51.5% | 0.17 | 0.24 | FAIL |
| m011-59 | Skew slope dynamics | vol-surface | 113 | 48.7% | 1.47 | 0.65 | FAIL |
| m011-60 | Butterfly mispricing | pricing anomaly | 417 | 51.8% | 0.94 | 0.25 | FAIL |
| m011-61 | Calendar spread mispricing | pricing anomaly | 100 | 52.0% | 1.82 | 0.38 | FAIL |
| m011-62 | Volga net exposure | dealer pos | 672 | 47.3% | 0.64 | 0.92 | FAIL |
| m011-63 | Speed net exposure | dealer pos | 0 | — | — | — | INSUFFICIENT |
| m011-64 | Color net exposure | dealer pos | 538 | 53.5% | 0.46 | 0.055 | FAIL |
| m011-80 | Heston/SABR IV residual | pricing anomaly | 26 | 46.2% | 0.32 | 0.72 | INSUFFICIENT |
| m011-136 | Put-call parity violation | pricing anomaly | 86 (decile) | 59.3% | 2.78 | 0.053 | INSUFFICIENT (near-miss) |
| m011-137 | Box arbitrage residual | pricing anomaly | 254 | 45.7% | 0.14 | 0.93 | FAIL |
| m011-138 | Forward arbitrage basis | pricing anomaly | 141 | 50.4% | 0.46 | 0.50 | FAIL |

## Decile-spread test (cleanest "is there signal" version)

Independent of the threshold logic in each component spec, the v3 test ranks
days by the *continuous* feature value, longs the top decile, shorts the
bottom decile, and measures the spread. This sidesteps any "wrong direction"
or "wrong threshold" interpretation issue.

| ID | Feature | Top-mean ret | Bot-mean ret | Sharpe | Hit | p |
|---|---|---:|---:|---:|---:|---:|
| m011-136 | put-call parity | **+1.03%** | **−0.39%** | **2.78** | 59.3% | 0.053 |
| m011-61 | calendar ratio | +0.89% | −0.15% | 2.04 | 58.1% | 0.080 |
| m011-63 | speed | +0.41% | −0.33% | 1.71 | 47.8% | 0.73 |
| m011-138 | forward basis | +0.82% | +0.04% | 1.49 | 55.8% | 0.17 |
| m011-42 | dealer delta | +0.87% | +0.14% | 1.41 | 50.0% | 0.53 |
| others | — | low spread | — | < 1 | < 53% | > 0.2 |

The two strongest near-misses are **m011-136 (PCP) and m011-61 (calendar)**.
Both have Sharpe > 2.0 and hit rate > 58% on the decile test, but neither
clears p < 0.05 due to sample-size limits (n ≈ 86 per side). They are also
both essentially the same signal: when the ATM call is unusually rich vs the
ATM put (or vs the back-month call), the underlying mildly rallies the next
day. Likely a stale-quote / EOD-print artefact rather than a real dealer
imbalance.

## Candidates worth promoting

**None at the strict or suggestive bar.**

If you want to keep two on the watchlist for a re-test with longer history
(once we have 5+ years of intraday chain), they are:

1. **m011-136 (put-call parity residual)** — Sharpe 2.78 decile, but p=0.053
   on n=86. Re-test with 5 yrs of data + intraday triggers.
2. **m011-61 (calendar spread mispricing)** — Sharpe 2.04 decile, p=0.080 on
   n=86. Same notes.

Neither belongs in production today.

## Candidates worth dropping

**Drop hard (decile sharpe < 0 OR clearly the wrong direction even after sign-flip):**

- m011-26 cp_vol — decile sharpe −0.74, no edge either direction
- m011-28 iv_term — decile sharpe −0.20
- m011-29 uoa — decile sharpe −0.36
- m011-59 skew_slope — decile sharpe −0.92
- m011-60 butterfly — decile sharpe **−3.06** (top decile underperforms bottom)
- m011-62 volga — flat (sharpe −0.03)
- m011-64 color — decile sharpe **−2.41** (top decile underperforms)
- m011-137 box — sharpe −0.76
- m011-80 Heston residual — sharpe 0.62 hit 48.5%, no edge

**Demote to "not on TSLA daily" (some directional information, just not enough
to clear the bar):**

- m011-27 skew_25d — decile sharpe 0.77, hit 55%, p=0.16. May work intraday.
- m011-40 charm, m011-41 vanna, m011-42 dealer delta — all 0.8-1.4 decile sharpe,
  hit ~45-50%. The dealer-positioning thesis isn't refuted; it just doesn't
  show up in next-day TSLA returns at daily resolution. Re-test intraday when
  the full Polygon backfill lands.

## Why none cleared

The same explanation as the 4 chain-based voters validated in May 2023:

1. **TSLA single-name dealer flow is small relative to retail/sweep flow.**
   GEX/charm/vanna assume dealer hedging dominates, but on TSLA the retail-
   driven gamma-grab dynamics fight the dealer-positioning prediction roughly
   50/50.
2. **Sample sizes are bounded.** Even at 672 days, only ~50-70 days fall in
   the extreme decile, which caps detectable Sharpe at ~1.5 even for a real
   1% mean-spread effect.
3. **End-of-day chain captures yesterday's state.** The actionable form of
   most of these signals (UOA, IV term inversion, calendar mispricing) is
   intraday — they decay on overnight gap.

This matches `m001_m002_final_verdict.md` (2026-05-22): at single-name daily
resolution, options-derived signals on TSLA do not surface a statistically
significant directional edge.

## Time spent

≈ 35 minutes wall-clock. EODHD chain was already cached; Polygon was tested but
not needed because all 14+ components are chain-wide stats and EODHD provides
the equivalent end-of-day inputs.

## Artefacts

- `audit/m011/polygon_validation_workspace/validate_14.py` — v1 spec-direction backtest
- `audit/m011/polygon_validation_workspace/validate_v2.py` — multi-horizon + sign-flip
- `audit/m011/polygon_validation_workspace/validate_v3_extreme.py` — decile-spread test
- `audit/m011/polygon_validation_workspace/features.parquet` — 672-day feature matrix
- `audit/m011/polygon_validation_workspace/results.csv` / `results_v2.csv` / `results_v3.csv`
