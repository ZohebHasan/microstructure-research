# Model 003 — ARCHIVED 2026-05-11

Archived after one research session. Five rule-based reversal strategies
were tested against 286 days of TSLA L2 data, paired with four exit
policies (symmetric target/stop, trail-after-target, 2:1 asymmetric,
3:1 asymmetric). **All 20 (strategy × exit) variants produced negative
Sharpe with the proper cost model in place.**

## What we tested

| Strategy | Mechanism |
|---|---|
| R1_extreme_wall | Price at HOD/LOD with growing wall on the opposite side |
| R2_move_then_stall | Sharp 5-min move followed by 30-sec volatility collapse |
| R3_imbalance_flip | imb_weighted_10 was strongly skewed, now flipping |
| R4_vwap_snapback | Price far from session VWAP, 60-sec momentum dying |
| R5_tod_reversal | Triggers in 10:00–10:15, 11:30–11:45, 14:00–14:15 ET windows |

| Exit | Mechanism |
|---|---|
| E1_target_stop | Symmetric 0.30% target / 0.30% stop |
| E2_trail_after_tgt | Trail 0.20% after hitting initial target |
| E3_asymm_2to1 | 0.80% target / 0.30% stop |
| E4_asymm_3to1 | 1.20% target / 0.30% stop |

## Why it doesn't work

Best variant (R3 + E4, 3:1 asymmetric):

| Metric | Value |
|---|---|
| Win rate | 19.9% |
| Avg win % on premium | +110% |
| Avg loss % on premium | −33% |
| Win/loss ratio | 3.27× |
| Avg per trade (gross) | −4.4% |
| Avg per trade (after 1% costs) | **−5.1%** |
| Sharpe | −1.63 |

Math: 20% × 110% + 80% × (−33%) = 22% − 26.4% = **−4.4% gross**. Even
this geometry-favorable setup loses to the underlying reversal base rate.
The pattern is not "tuning is wrong" but "TSLA 0DTE doesn't reverse
often enough at these signatures."

This matches the prior in IDEA.md:
- Heavy retail momentum flow
- Gamma squeeze dynamics
- High short interest → upside squeezes

The reversal hypothesis is structurally penalized on TSLA. A reversal
model would need significantly more selective triggers (e.g. specific
session structure + macro context + options-flow exhaustion) than we
tested in this first pass.

## Cost model (FIXED — unlike model 002)

This time the backtest used proper drag from day 1:
- Slippage 0.30% per leg × 2 = 0.60% round-trip
- Commission $0.65 / contract × 2 legs ≈ 0.59% on typical 0DTE premium
- Total ~1.19% round-trip drag

So **these are not understated negative numbers** — they reflect realistic
exec costs.

## Code

Preserved at `/archive/tools_model003/`:
- `model003_lib.py` — data loader, vectorized reversal labels, **correct**
  cost model (subtracts both slippage AND commission)
- `model003_strategies.py` — 5 reversal signals
- `model003_backtest.py` — engine + 4 exit policies

## To revive

If revisiting:
1. Move files back to `project003/models/model003/` and `tools/`.
2. Don't repeat the rule-based-only approach — try XGB on reversal labels
   from day 1. The 5 rules above are coarse; ML might find subsets where
   reversal probability is meaningfully > 50%.
3. Consider regime-conditional reversal — TSLA may reverse during quiet
   chop days but never during squeeze days. Need a day-classifier filter
   FIRST, then reversal signal SECOND.
4. Consider longer horizon (30–60 min hold) — most "reversals" need time
   to play out vs the 5–15 min the models tested.

The fact that model 003's negative numbers are **comparable in magnitude
to model 002's negative numbers under the corrected cost model** is itself
useful information: TSLA 0DTE rule-based strategies in general — both
continuation and reversal — don't survive realistic execution costs at
high trade frequency.
