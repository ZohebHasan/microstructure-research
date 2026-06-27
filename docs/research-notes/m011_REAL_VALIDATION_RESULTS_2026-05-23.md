# m011 REAL Validation — historical replay verdicts

**Run date:** 2026-05-23
**Date range under test:** first available → last available
**Data source:** `data/eodhd_full_chain.parquet` (EODHD EOD chain snapshots)
**Decision time per day:** 15:30 ET (one decision/day, near close)
**Outcome horizon:** next trading day's spot proxy (ATM-strike-by-delta)

## Voters under test

- `m011-5_pin`
- `m011-6_gex`
- `m011-25_cp_oi_ratio`
- `m011-135_net_dealer_gamma`

## Gates polled (diagnostic only, not in hit-rate)

- `m011-132_iv_rank`

## Replay stats

- **Trading days walked:** 679
- **Days skipped:** 5
  - bad_spot: 5
- **Outcomes resolved:** 1268
- **Outcomes dropped (insufficient forward window):** 4
- **YES firings recorded:**
  - `m011-5_pin`: 592 firings
  - `m011-135_net_dealer_gamma`: 574 firings
  - `m011-6_gex`: 82 firings
  - `m011-25_cp_oi_ratio`: 24 firings

## Gauntlet results

| Voter | N firings | Hit rate | 95% CI | p-value | Net E (per trade) | Sharpe | Verdict |
|---|---:|---:|---|---:|---:|---:|---|
| `m011-135_net_dealer_gamma` | 573 | 53.58% | [49.48%, 57.62%] | 0.0434 | +2.51% | 2.72 | FAIL |
| `m011-25_cp_oi_ratio` | 23 | 52.17% | [32.96%, 70.76%] | 1.0000 | +1.95% | 2.12 | INSUFFICIENT DATA |
| `m011-5_pin` | 591 | 53.81% | [49.78%, 57.79%] | 0.0321 | +2.73% | 2.94 | FAIL |
| `m011-6_gex` | 81 | 53.09% | [42.33%, 63.57%] | 0.2893 | +2.52% | 2.68 | INSUFFICIENT DATA |

### Survivors

_(none)_

## Per-regime breakdown

### `m011-135_net_dealer_gamma` per regime

| Regime | N | Correct | Hit rate |
|---|---:|---:|---:|
| high_vol_range | 361 | 197 | 54.57% |
| low_vol_range | 99 | 49 | 49.49% |
| high_vol_trend | 61 | 30 | 49.18% |
| low_vol_trend | 52 | 31 | 59.62% |

### `m011-25_cp_oi_ratio` per regime

| Regime | N | Correct | Hit rate |
|---|---:|---:|---:|
| high_vol_range | 9 | 4 | 44.44% |
| high_vol_trend | 6 | 5 | 83.33% |
| low_vol_trend | 4 | 3 | 75.00% |
| low_vol_range | 4 | 0 | 0.00% |

### `m011-5_pin` per regime

| Regime | N | Correct | Hit rate |
|---|---:|---:|---:|
| high_vol_range | 385 | 209 | 54.29% |
| low_vol_range | 101 | 52 | 51.49% |
| high_vol_trend | 59 | 29 | 49.15% |
| low_vol_trend | 46 | 28 | 60.87% |

### `m011-6_gex` per regime

| Regime | N | Correct | Hit rate |
|---|---:|---:|---:|
| high_vol_range | 47 | 25 | 53.19% |
| low_vol_range | 25 | 13 | 52.00% |
| low_vol_trend | 7 | 3 | 42.86% |
| high_vol_trend | 2 | 2 | 100.00% |

## Reproducibility

- Synthetic option-return model (deterministic, seeded):
  win → uniform[+15%, +25%], loss → uniform[-10%, -8%]; RNG seed
  `20260523`.
- No lookahead: voter sees ONLY day-t snapshot at decision time;
  outcome computed from day t+1 spot AFTER the vote is recorded.
- Realized vol & iv_rank computed from STRICT past history (no
  inclusion of today's value).
- `m011-5_pin` runs with `require_book_pressure_confirm=False`
  because the EOD historical data has no live tick-pressure feed.
