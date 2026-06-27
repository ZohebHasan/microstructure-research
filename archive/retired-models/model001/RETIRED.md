# MODEL 001 — RETIRED 2026-05-22

**Do not deploy. Do not trade. No OOS edge on any deployable feature set.**

Walk-forward OOS validation (v3 dataset, leakage-free) showed the v1
direction model at AUC ≈ 0.50 — a coin flip — across all 4 folds, on
both the 36- and 42-feature IBKR-deployable sets. The prior strong
backtest numbers were inflated by `ret_300s` lookahead leakage.

Full writeup: `audit/FINAL_VERDICT_m001_m002.md`
Superseded by: the new morning-direction model (see `tools/m003_*`).
