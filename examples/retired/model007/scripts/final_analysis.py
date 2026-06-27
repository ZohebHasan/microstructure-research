"""Final analysis — produce the numbers the README will quote.

Reads:
  data/candidates/cand_*.parquet  (~620 days of leak-free candidates)
  results/wf_metrics.parquet      (F1 walk-forward, real AUC + shuffle AUC)
  results/pred__F1*.parquet       (per-candidate OOS predictions)

Writes:
  results/analysis_dump.json — everything the README needs.
"""
from __future__ import annotations

import datetime as dt
import json
import glob
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

ROOT = Path(__file__).parent
RESULTS = ROOT.parent / "results"
DATA = ROOT.parent / "data" / "candidates"

# Crude per-outcome option PnL (ATM 0DTE, ~6h to expiry, delta ≈ 0.5).
# These are conservative net-of-spread approximations.
PL_BY_OUTCOME = {1: +0.25, -1: -0.20, 0: -0.30}
EXTRA_COST = -0.015

GRIDS = [
    ("fast_scalp_30_15_15m",  "0.30/0.15/15m"),
    ("med_swing_50_25_30m",   "0.50/0.25/30m"),
    ("symmetric_30_30_15m",   "0.30/0.30/15m"),
    ("big_swing_80_40_60m",   "0.80/0.40/60m"),
]


def load_candidates() -> pd.DataFrame:
    files = sorted(DATA.glob("cand_*.parquet"))
    dfs = []
    for f in files:
        if f.stat().st_size == 0:
            continue
        try:
            d = pd.read_parquet(f)
            d["et_date"] = dt.date.fromisoformat(f.stem.replace("cand_", ""))
            dfs.append(d)
        except Exception:
            pass
    df = pd.concat(dfs, ignore_index=True)
    df["year"] = df.et_date.apply(lambda d: d.year)
    return df


def eda(df: pd.DataFrame) -> dict:
    out = {
        "n_candidates": int(len(df)),
        "n_days": int(df["et_date"].nunique()),
        "date_min": str(df.et_date.min()),
        "date_max": str(df.et_date.max()),
        "by_year": df.groupby("year").size().to_dict(),
    }

    # Continuation rates by (year, grid)
    year_rates = []
    for y, sub in df.groupby("year"):
        for col, _ in [(f"label__{g[0]}", g[1]) for g in GRIDS]:
            if col not in sub:
                continue
            year_rates.append({
                "year": int(y),
                "grid": col.replace("label__", ""),
                "n": int(len(sub)),
                "cont": float((sub[col] == 1).mean()),
                "rev": float((sub[col] == -1).mean()),
                "to": float((sub[col] == 0).mean()),
            })
    out["by_year_grid"] = year_rates

    # By trigger family × grid: deviation from random-walk theoretical
    rw = {"fast_scalp_30_15_15m": 0.3333,
          "med_swing_50_25_30m": 0.3333,
          "symmetric_30_30_15m": 0.5000,
          "big_swing_80_40_60m": 0.3333}
    fam_rates = []
    for g_name, _ in GRIDS:
        for fam, sub in df.groupby("trigger_family"):
            for direction in ["UP", "DOWN"]:
                ss = sub.loc[sub.direction == direction]
                if len(ss) < 200:
                    continue
                c = float((ss[f"label__{g_name}"] == 1).mean())
                fam_rates.append({
                    "grid": g_name, "family": fam, "direction": direction,
                    "n": int(len(ss)),
                    "cont": c, "delta_vs_rw": c - rw[g_name],
                })
    out["by_family_grid"] = fam_rates
    return out


def f1_walkforward() -> dict:
    wf = pd.read_parquet(RESULTS / "wf_metrics.parquet")
    rows = []
    for r in wf.itertuples(index=False):
        if r.status != "ok":
            continue
        rows.append({
            "fold": r.fold, "grid": r.grid,
            "n_train": int(r.n_train), "n_test": int(r.n_test),
            "base_rate_cont_test": float(r.base_rate_cont_test or 0),
            "auc_oos": float(r.auc_oos or 0),
            "auc_shuffle": float(r.auc_shuffle or 0),
            "logloss_oos": float(r.logloss_oos or 0),
            "auc_by_family": json.loads(r.auc_by_family or "{}"),
        })
    return {"folds": rows}


def decile_lift_and_pnl() -> dict:
    out = []
    for grid, _ in GRIDS:
        fn = RESULTS / f"pred__F1_2024H1__{grid}.parquet"
        if not fn.exists():
            continue
        d = pd.read_parquet(fn)
        label_col = f"label__{grid}"
        base = float((d[label_col] == 1).mean())
        # Decile lift (top→bot) by p_continuation
        d2 = d.sort_values("p_continuation", ascending=False).reset_index(drop=True)
        n = len(d2) // 10
        deciles = []
        for i in range(10):
            s = d2.iloc[i*n:(i+1)*n]
            c = float((s[label_col] == 1).mean())
            est_pl = (s[label_col].map(PL_BY_OUTCOME).mean() + EXTRA_COST)
            deciles.append({"decile": i+1, "cont": c, "n": int(len(s)),
                            "est_pl_pct": float(est_pl)})
        # Threshold sweep
        thr_rows = []
        for thr in [0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55]:
            sub = d[d["p_continuation"] >= thr]
            if len(sub) < 50:
                continue
            c = float((sub[label_col] == 1).mean())
            est_pl = float(sub[label_col].map(PL_BY_OUTCOME).mean() + EXTRA_COST)
            thr_rows.append({"thr": thr, "n": int(len(sub)), "cont": c,
                             "est_pl_pct": est_pl})
        out.append({
            "grid": grid,
            "base_rate_cont": base,
            "deciles": deciles,
            "threshold_sweep": thr_rows,
        })
    return {"per_grid_lift": out}


def fade_analysis() -> dict:
    """What if we trade OPPOSITE direction of the trigger?

    For a put-on-up-trigger fade, our "favorable" is the trigger's REV
    barrier (price went down). PnL profile:
      cont (label=+1):   bad for fade → PL ≈ -25%
      rev  (label=-1):   good for fade → PL ≈ +15%   (smaller barrier)
      timeout (label=0): theta → PL ≈ -30%
    """
    PL_FADE = {1: -0.25, -1: +0.15, 0: -0.30}
    rows = []
    for grid, _ in GRIDS:
        fn = RESULTS / f"pred__F1_2024H1__{grid}.parquet"
        if not fn.exists():
            continue
        d = pd.read_parquet(fn)
        label_col = f"label__{grid}"
        # Use high p_reversal as "confident reversal" — trade OPPOSITE of trigger
        for thr in [0.40, 0.45, 0.50, 0.55, 0.60]:
            sub = d[d["p_reversal"] >= thr]
            if len(sub) < 50:
                continue
            est_pl = float(sub[label_col].map(PL_FADE).mean() + EXTRA_COST)
            rev_rate = float((sub[label_col] == -1).mean())
            rows.append({
                "grid": grid, "p_rev_threshold": thr,
                "n": int(len(sub)),
                "actual_rev_rate": rev_rate,
                "est_fade_pl_pct": est_pl,
            })
    return {"fade_sweep": rows}


def main():
    print("Loading candidates ...", flush=True)
    df = load_candidates()
    print(f"  {len(df):,} candidates over {df.et_date.nunique()} days", flush=True)

    out = {}
    out["meta"] = {
        "generated": dt.datetime.now().isoformat(timespec="seconds"),
        "candidates_n": int(len(df)),
        "days_n": int(df.et_date.nunique()),
    }
    out.update(eda(df))
    out.update(f1_walkforward())
    out.update(decile_lift_and_pnl())
    out.update(fade_analysis())

    path = RESULTS / "analysis_dump.json"
    with open(path, "w") as f:
        json.dump(out, f, indent=2, default=str)
    print(f"\nWrote {path}")

    # Print key numbers
    print("\n=== F1 OOS AUC (shuffle in parens) ===")
    for r in out["folds"]:
        print(f"  {r['grid']:32s} AUC={r['auc_oos']:.4f}  (shuffle={r['auc_shuffle']:.4f})")

    print("\n=== Top decile cont rate by grid (F1 OOS) ===")
    for g in out["per_grid_lift"]:
        top = g["deciles"][0]
        bot = g["deciles"][-1]
        print(f"  {g['grid']:32s} base={g['base_rate_cont']*100:5.1f}%  "
              f"top10%={top['cont']*100:5.1f}%  "
              f"bot10%={bot['cont']*100:5.1f}%  "
              f"top_est_pl={top['est_pl_pct']*100:+.2f}%")

    print("\n=== Best threshold per grid (highest est PnL) ===")
    for g in out["per_grid_lift"]:
        best = max(g["threshold_sweep"], key=lambda r: r["est_pl_pct"]) if g["threshold_sweep"] else None
        if best:
            print(f"  {g['grid']:32s} τ_p={best['thr']:.2f}  n={best['n']}  "
                  f"cont={best['cont']*100:.1f}%  est_pl={best['est_pl_pct']*100:+.2f}%")

    print("\n=== Fade strategy (high p_reversal → trade opposite) ===")
    for r in out["fade_sweep"]:
        if r["p_rev_threshold"] == 0.55:
            print(f"  {r['grid']:32s} τ_rev=0.55  n={r['n']}  "
                  f"rev_rate={r['actual_rev_rate']*100:.1f}%  "
                  f"est_fade_pl={r['est_fade_pl_pct']*100:+.2f}%")


if __name__ == "__main__":
    main()
