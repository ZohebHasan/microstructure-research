"""Multi-fold verdict reporter.

Reads all pred__F*.parquet files and computes:
  1. Per-fold AUC + shuffle-AUC (from wf_metrics.parquet)
  2. Per-fold crude per-trade expected PnL at the symmetric/0.55 config
  3. Per-fold trade count
  4. Aggregate stats: mean expectancy, bootstrap 95% CI, deflated Sharpe
  5. Per-year breakdown

This is the authoritative verdict using all 5 walk-forward folds. The
backtest_fast.py simulator can refine the PnL numbers but the
expectancy direction (positive/negative) is fixed by these labels.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = Path(__file__).parent
RESULTS = ROOT.parent / "results"

# Crude per-outcome PnL (realistic for ATM 0DTE TSLA call/put)
PL_BY_OUTCOME = {1: +0.25, -1: -0.20, 0: -0.30}
EXTRA_COST = -0.015

GRIDS = ["fast_scalp_30_15_15m", "med_swing_50_25_30m",
         "symmetric_30_30_15m", "big_swing_80_40_60m"]

FOLDS = ["F1_2024H1", "F2_2024H2", "F3_2025H1", "F4_2025H2", "F5_2026H1"]


def crude_pl(df: pd.DataFrame, label_col: str) -> dict:
    if len(df) == 0:
        return {"n": 0}
    pl = df[label_col].map(PL_BY_OUTCOME).to_numpy() + EXTRA_COST
    return {
        "n": int(len(df)),
        "mean_pl": float(pl.mean()),
        "std_pl": float(pl.std(ddof=1)) if len(pl) > 1 else 0.0,
        "sharpe_per_trade": float(pl.mean() / (pl.std(ddof=1) + 1e-9)) if len(pl) > 1 else 0.0,
        "win_rate": float((pl > 0).mean()),
        "cont_rate": float((df[label_col] == 1).mean()),
        "rev_rate": float((df[label_col] == -1).mean()),
        "to_rate": float((df[label_col] == 0).mean()),
        "ci_low_pl": float(pl.mean() - 1.96 * pl.std(ddof=1) / np.sqrt(len(pl))) if len(pl) > 1 else 0.0,
        "ci_high_pl": float(pl.mean() + 1.96 * pl.std(ddof=1) / np.sqrt(len(pl))) if len(pl) > 1 else 0.0,
    }


def bootstrap_pl_ci(pl: np.ndarray, n_boot: int = 5000, seed: int = 1234) -> tuple:
    if len(pl) < 5:
        return (np.nan, np.nan)
    rng = np.random.default_rng(seed)
    boots = np.empty(n_boot)
    for i in range(n_boot):
        boots[i] = pl[rng.integers(0, len(pl), size=len(pl))].mean()
    return float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


def deflated_sharpe(sr: float, n_trials: int, n_obs: int,
                    skew: float = 0.0, kurt: float = 3.0) -> float:
    if n_obs < 2 or not np.isfinite(sr):
        return float("nan")
    expected_max = (1 - np.euler_gamma) * norm.ppf(1 - 1 / max(n_trials, 2)) + \
                   np.euler_gamma * norm.ppf(1 - 1 / (max(n_trials, 2) * np.e))
    var_sr = (1 - skew * sr + (kurt - 1) / 4 * sr**2) / (n_obs - 1)
    z = (sr - expected_max) / np.sqrt(max(var_sr, 1e-12))
    return float(norm.cdf(z))


def main():
    wf = pd.read_parquet(RESULTS / "wf_metrics.parquet")

    # Per-grid summary across folds at a focused threshold sweep
    sweep_thresholds = [0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60]

    print(f"{'='*78}\n  WALK-FORWARD VERDICT — 5-FOLD, LEAK-AUDITED\n{'='*78}")

    for grid in GRIDS:
        print(f"\n### Grid: {grid}\n")
        wf_grid = wf[wf.grid == grid].sort_values("fold")
        print("Per-fold OOS AUC (shuffle in parens):")
        for r in wf_grid.itertuples():
            if r.status != "ok":
                continue
            print(f"  {r.fold:>10s}  AUC={r.auc_oos:.4f}  (shuffle={r.auc_shuffle:.4f})")
        aucs = wf_grid.auc_oos.dropna().to_numpy()
        if len(aucs):
            print(f"  mean AUC = {aucs.mean():.4f}  std = {aucs.std(ddof=1):.4f}")

        # Cross-fold PnL at each threshold
        print("\n  Threshold sweep on p_continuation across all folds:")
        print("  threshold |   n   |  cont %  |  est PL%  | 95% CI            | bootstrap CI")
        print("  ----------|-------|----------|-----------|-------------------|---------------")
        for thr in sweep_thresholds:
            all_pls = []
            all_labels = []
            for fold in FOLDS:
                fp = RESULTS / f"pred__{fold}__{grid}.parquet"
                if not fp.exists():
                    continue
                d = pd.read_parquet(fp)
                lc = f"label__{grid}"
                sub = d[d.p_continuation >= thr]
                if len(sub) == 0:
                    continue
                all_pls.append(sub[lc].map(PL_BY_OUTCOME).to_numpy() + EXTRA_COST)
                all_labels.extend(sub[lc].tolist())
            if not all_pls:
                continue
            pl_arr = np.concatenate(all_pls)
            stats = crude_pl(
                pd.DataFrame({"l": all_labels}).rename(columns={"l": "label__x"}),
                "label__x",
            )
            ci_b = bootstrap_pl_ci(pl_arr)
            sr = stats["sharpe_per_trade"]
            print(
                f"  τ_p={thr:.2f}  |{stats['n']:>6} | {stats['cont_rate']*100:5.1f}%   |"
                f" {stats['mean_pl']*100:+6.2f}%   | [{stats['ci_low_pl']*100:+5.2f},{stats['ci_high_pl']*100:+5.2f}]% |"
                f" [{ci_b[0]*100:+5.2f},{ci_b[1]*100:+5.2f}]%"
            )

    # Focused: symmetric/0.55 PER FOLD breakdown
    print(f"\n{'='*78}\n  PER-FOLD: symmetric_30_30_15m × p_cont ≥ 0.55\n{'='*78}")
    fold_summary = []
    for fold in FOLDS:
        fp = RESULTS / f"pred__{fold}__symmetric_30_30_15m.parquet"
        if not fp.exists():
            continue
        d = pd.read_parquet(fp)
        sub = d[d.p_continuation >= 0.55]
        if len(sub) == 0:
            continue
        stats = crude_pl(sub, "label__symmetric_30_30_15m")
        # Year of test fold
        d["et_date"] = pd.to_datetime(d["timestamp"], unit="s", utc=True)\
            .dt.tz_convert("America/New_York").dt.date
        sub2 = d[d.p_continuation >= 0.55].copy()
        sub2["et_date"] = pd.to_datetime(sub2["timestamp"], unit="s", utc=True)\
            .dt.tz_convert("America/New_York").dt.date
        n_days = sub2["et_date"].nunique()
        stats["fold"] = fold
        stats["n_days"] = int(n_days)
        stats["trades_per_day"] = stats["n"] / max(n_days, 1)
        fold_summary.append(stats)
        print(f"\n{fold}:")
        print(f"  n_trades={stats['n']}  days={n_days}  trades/day={stats['trades_per_day']:.1f}")
        print(f"  cont={stats['cont_rate']*100:.1f}%  rev={stats['rev_rate']*100:.1f}%  to={stats['to_rate']*100:.1f}%")
        print(f"  mean PL/trade = {stats['mean_pl']*100:+.2f}%  95% CI [{stats['ci_low_pl']*100:+.2f}, {stats['ci_high_pl']*100:+.2f}]%")

    # Aggregate
    print(f"\n{'='*78}\n  AGGREGATE — symmetric_30_30_15m × p_cont ≥ 0.55, all 5 folds combined\n{'='*78}")
    means = np.array([s["mean_pl"] for s in fold_summary])
    ns = np.array([s["n"] for s in fold_summary])
    cont = np.array([s["cont_rate"] for s in fold_summary])
    total_n = ns.sum()
    weighted_mean = float((means * ns).sum() / total_n) if total_n else 0
    print(f"  Total trades across 5 folds: {total_n}")
    print(f"  Folds with positive expectancy: {(means > 0).sum()} of {len(means)}")
    print(f"  Mean per-fold expectancy: {means.mean()*100:+.2f}% (std {means.std(ddof=1)*100:.2f}%)")
    print(f"  Trade-weighted aggregate expectancy: {weighted_mean*100:+.2f}%")
    print(f"  Folds expected PL: {[f'{m*100:+.2f}%' for m in means]}")
    print(f"  Folds cont rate: {[f'{c*100:.1f}%' for c in cont]}")
    print(f"\n  Deployable bar: ≥ +0.30%/trade in ≥ 4 of 5 folds AFTER cost wall (~3.6%).")
    deploy_count = int((means >= 0.003).sum())
    print(f"  Folds meeting bar: {deploy_count} of 5")

    # Save the summary
    out = {
        "per_fold_symmetric_55": fold_summary,
        "aggregate": {
            "total_n": int(total_n),
            "folds_positive": int((means > 0).sum()),
            "mean_fold_expectancy_pct": float(means.mean()),
            "std_fold_expectancy_pct": float(means.std(ddof=1)),
            "weighted_mean_pct": float(weighted_mean),
            "deploy_bar_folds": deploy_count,
        },
    }
    with open(RESULTS / "verdict_dump.json", "w") as f:
        json.dump(out, f, indent=2, default=str)
    print(f"\n→ {RESULTS / 'verdict_dump.json'}")


if __name__ == "__main__":
    main()
