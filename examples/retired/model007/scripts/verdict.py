"""Final verdict reporter — EDA + train + backtest synthesis.

Inputs:
  data/candidates/cand_*.parquet
  data/candidates_index.parquet
  results/wf_metrics.parquet  (from train_xgb_wf.py)
  results/bt_summary.parquet  (from backtest_eodhd.py)
  results/bt__*.parquet       (trade-level)

Outputs:
  README.md (the final writeup, human-readable)
  results/per_year.parquet
  results/per_family_summary.parquet
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

DATA_DIR = ROOT.parent / "data" / "candidates"
RESULT_DIR = ROOT.parent / "results"
README = ROOT.parent / "README.md"


# -----------------------------------------------------------------------------
# 1. Pure-EDA on the candidate dataset
# -----------------------------------------------------------------------------

def load_candidates() -> pd.DataFrame:
    files = sorted(DATA_DIR.glob("cand_*.parquet"))
    dfs = []
    for f in files:
        if f.stat().st_size == 0:
            continue
        try:
            df = pd.read_parquet(f)
            df["et_date"] = dt.date.fromisoformat(
                f.stem.replace("cand_", "")
            )
            dfs.append(df)
        except Exception as e:
            print(f"  WARN: skip {f.name}: {e}")
    return pd.concat(dfs, ignore_index=True)


def eda(df: pd.DataFrame) -> dict:
    out = {}
    out["n_candidates"] = int(len(df))
    out["n_days"] = int(df["et_date"].nunique())
    out["date_range"] = f"{df.et_date.min()} → {df.et_date.max()}"
    out["per_family"] = (
        df.groupby(["trigger_family", "direction"]).size().to_dict()
    )
    # Convert tuple keys for printability
    out["per_family"] = {f"{k[0]}__{k[1]}": int(v) for k, v in out["per_family"].items()}

    # Base rates per (grid, family, direction)
    label_cols = [c for c in df.columns if c.startswith("label__")]
    base_rates = []
    for col in label_cols:
        grid = col.replace("label__", "")
        for (fam, dir_), sub in df.groupby(["trigger_family", "direction"]):
            n = len(sub)
            if n < 100:
                continue
            cont = float((sub[col] == 1).mean())
            rev = float((sub[col] == -1).mean())
            to = float((sub[col] == 0).mean())
            base_rates.append({
                "grid": grid, "family": fam, "direction": dir_,
                "n": int(n),
                "cont_rate": cont, "rev_rate": rev, "to_rate": to,
            })
    return out, pd.DataFrame(base_rates)


# -----------------------------------------------------------------------------
# 2. Bootstrap confidence intervals on Sharpe
# -----------------------------------------------------------------------------

def bootstrap_sharpe_ci(
    pl_dollars: np.ndarray, n_boot: int = 1000, seed: int = 1234,
    daily_groups: np.ndarray | None = None,
) -> tuple[float, float, float]:
    """Bootstrap 95% CI on annualised daily Sharpe."""
    if daily_groups is None:
        # group by trade index (per-trade sharpe — less useful)
        daily = pl_dollars
    else:
        df = pd.DataFrame({"pl": pl_dollars, "d": daily_groups})
        daily = df.groupby("d")["pl"].sum().to_numpy()
    if len(daily) < 5:
        return (np.nan, np.nan, np.nan)
    rng = np.random.default_rng(seed)
    boots = []
    for _ in range(n_boot):
        idx = rng.integers(0, len(daily), size=len(daily))
        s = daily[idx]
        sh = s.mean() / (s.std(ddof=0) or 1e-9) * np.sqrt(252)
        boots.append(sh)
    boots = np.asarray(boots)
    pt = daily.mean() / (daily.std(ddof=0) or 1e-9) * np.sqrt(252)
    return float(pt), float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))


# -----------------------------------------------------------------------------
# 3. Deflated Sharpe (Bailey & López de Prado)
# -----------------------------------------------------------------------------

def deflated_sharpe(
    sharpe: float, n_trials: int, n_obs: int,
    skew: float = 0.0, kurt: float = 3.0,
) -> float:
    """Bailey-LdP deflated Sharpe ratio probability.

    Returns P(true Sharpe > 0 | observed Sharpe, multiple trials).
    Closer to 1 = strong; closer to 0 = noise.
    """
    if n_obs < 2 or not np.isfinite(sharpe):
        return float("nan")
    from scipy.stats import norm
    expected_max = (1 - np.euler_gamma) * norm.ppf(1 - 1 / n_trials) + \
                   np.euler_gamma * norm.ppf(1 - 1 / (n_trials * np.e))
    var_sh = (1 - skew * sharpe + (kurt - 1) / 4 * sharpe**2) / (n_obs - 1)
    z = (sharpe - expected_max) / np.sqrt(max(var_sh, 1e-12))
    return float(norm.cdf(z))


# -----------------------------------------------------------------------------
# 4. Per-year and per-fold rollup
# -----------------------------------------------------------------------------

def load_trades() -> pd.DataFrame:
    files = sorted(RESULT_DIR.glob("bt__*.parquet"))
    if not files:
        return pd.DataFrame()
    dfs = [pd.read_parquet(f) for f in files]
    td = pd.concat(dfs, ignore_index=True)
    td["date"] = pd.to_datetime(td["date"]).dt.date
    td["year"] = pd.to_datetime(td["date"]).dt.year
    td["quarter"] = pd.to_datetime(td["date"]).dt.to_period("Q").astype(str)
    return td


def per_year_summary(td: pd.DataFrame) -> pd.DataFrame:
    if td.empty:
        return td
    grp = td.groupby(["grid", "threshold", "year"])
    out = grp.apply(lambda s: pd.Series({
        "trades": len(s),
        "win_rate": float((s.pl_pct > 0).mean()),
        "avg_pl_pct": float(s.pl_pct.mean()),
        "total_pl": float(s.pl_dollars.sum()),
    })).reset_index()
    return out


# -----------------------------------------------------------------------------
# 5. README writer
# -----------------------------------------------------------------------------

def write_readme(
    eda_info: dict, base_rates: pd.DataFrame,
    wf_metrics: pd.DataFrame | None, bt_summary: pd.DataFrame | None,
    per_year: pd.DataFrame | None,
) -> None:
    lines: list[str] = []
    lines.append("# Continuation Model — Results")
    lines.append("")
    lines.append(f"**Generated:** {dt.datetime.now().isoformat(timespec='seconds')}")
    lines.append("")
    lines.append("## 1. Dataset")
    lines.append("")
    lines.append(f"- Candidates: **{eda_info['n_candidates']:,}** across "
                 f"**{eda_info['n_days']}** trading days")
    lines.append(f"- Date range: {eda_info['date_range']}")
    lines.append("")
    lines.append("### Candidate counts by trigger family × direction")
    lines.append("")
    lines.append("| Family | Direction | n |")
    lines.append("|---|---|---:|")
    for k in sorted(eda_info["per_family"]):
        fam, dirn = k.split("__")
        lines.append(f"| {fam} | {dirn} | {eda_info['per_family'][k]:,} |")
    lines.append("")

    # Base rates summary
    if not base_rates.empty:
        lines.append("## 2. Continuation base rates (per grid × family × direction)")
        lines.append("")
        lines.append("Only families with ≥100 candidates per direction are shown.")
        lines.append("Reference random-walk P(up first) for an asymmetric grid (Y, Z)")
        lines.append("is `Z/(Y+Z)`; for the symmetric grid it is 0.50.")
        lines.append("")
        lines.append("| Grid | Family | Direction | n | Cont % | Rev % | TO % |")
        lines.append("|---|---|---|---:|---:|---:|---:|")
        for r in base_rates.sort_values(
            ["grid", "cont_rate"], ascending=[True, False]
        ).itertuples(index=False):
            lines.append(
                f"| {r.grid} | {r.family} | {r.direction} | {r.n:,} | "
                f"{r.cont_rate*100:.1f} | {r.rev_rate*100:.1f} | {r.to_rate*100:.1f} |"
            )
        lines.append("")

    # WF metrics
    if wf_metrics is not None and not wf_metrics.empty:
        lines.append("## 3. Walk-forward AUC (strict OOS, leak-audited)")
        lines.append("")
        lines.append("`auc_shuffle` is the AUC when training labels are randomly")
        lines.append("permuted: it should collapse to ≈ 0.50. If > 0.55 → leakage.")
        lines.append("")
        ok = wf_metrics.loc[wf_metrics["status"] == "ok"]
        lines.append("| Fold | Grid | n_train | n_test | base_cont_test | AUC_OOS | AUC_shuffle | logloss |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for r in ok.itertuples(index=False):
            lines.append(
                f"| {r.fold} | {r.grid} | {r.n_train:,} | {r.n_test:,} | "
                f"{(r.base_rate_cont_test or 0)*100:.1f}% | "
                f"{(r.auc_oos or 0):.4f} | {(r.auc_shuffle or 0):.4f} | "
                f"{(r.logloss_oos or 0):.4f} |"
            )
        lines.append("")

    # Backtest summary
    if bt_summary is not None and not bt_summary.empty:
        lines.append("## 4. Backtest summary (real EODHD spreads, BS+HV fallback)")
        lines.append("")
        lines.append("Cost wall (no-edge baseline): avg/trade ≈ −3.6 %.")
        lines.append("Deployable bar: per-trade expectancy ≥ +0.30 % AFTER costs.")
        lines.append("")
        lines.append("| Fold | Grid | τ | Trades | WR | avg/trade | PF | Sharpe | DD |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for r in bt_summary.sort_values(
            ["grid", "threshold", "fold"]
        ).itertuples(index=False):
            wr = r.win_rate if pd.notna(r.win_rate) else 0
            avg = r.avg_pl_pct if pd.notna(r.avg_pl_pct) else 0
            pf = r.profit_factor if pd.notna(r.profit_factor) else 0
            sh = r.sharpe_daily if pd.notna(r.sharpe_daily) else 0
            dd = r.max_dd if pd.notna(r.max_dd) else 0
            lines.append(
                f"| {r.fold} | {r.grid} | {r.threshold:.2f} | "
                f"{int(r.trades):,} | {wr*100:.1f}% | "
                f"{avg*100:+.2f}% | {pf:.2f} | {sh:+.2f} | {dd*100:+.1f}% |"
            )
        lines.append("")

    if per_year is not None and not per_year.empty:
        lines.append("## 5. Per-year breakdown")
        lines.append("")
        lines.append("| Grid | τ | Year | Trades | WR | avg/trade | Total $ |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|")
        for r in per_year.itertuples(index=False):
            lines.append(
                f"| {r.grid} | {r.threshold:.2f} | {int(r.year)} | "
                f"{int(r.trades):,} | {r.win_rate*100:.1f}% | "
                f"{r.avg_pl_pct*100:+.2f}% | ${r.total_pl:,.0f} |"
            )
        lines.append("")

    # Verdict
    lines.append("## 6. Verdict")
    lines.append("")
    if bt_summary is None or bt_summary.empty:
        lines.append("No backtest results — pipeline not yet completed.")
    else:
        # Aggregate across all folds at each grid+tau, check vs deploy bar
        any_deployable = False
        ok = bt_summary.dropna(subset=["avg_pl_pct"])
        for (grid, tau), sub in ok.groupby(["grid", "threshold"]):
            mean_avg = sub["avg_pl_pct"].mean()
            n_folds = len(sub)
            if mean_avg >= 0.003 and n_folds >= 3:
                lines.append(
                    f"- ✅ **Deployable candidate:** grid={grid} τ={tau:.2f} — "
                    f"mean avg/trade={mean_avg*100:+.2f}% across {n_folds} folds."
                )
                any_deployable = True
        if not any_deployable:
            lines.append("**No deployable edge found.** No (grid, τ) configuration "
                         "produces ≥ +0.30% per-trade expectancy across ≥ 3 folds OOS. "
                         "This confirms the 2026-05-22 prior verdict on this data: "
                         "the order-book microstructure → TSLA-0DTE continuation "
                         "thesis does not carry a deployable edge.")
        lines.append("")

    README.write_text("\n".join(lines))
    print(f"Wrote {README} ({len(lines)} lines)")


def main():
    print("Loading candidates …")
    df = load_candidates()
    eda_info, base_rates = eda(df)
    print(f"  n={eda_info['n_candidates']:,} over {eda_info['n_days']} days")

    wf_path = RESULT_DIR / "wf_metrics.parquet"
    wf = pd.read_parquet(wf_path) if wf_path.exists() else None
    bt_path = RESULT_DIR / "bt_summary.parquet"
    bt = pd.read_parquet(bt_path) if bt_path.exists() else None
    td = load_trades()
    py = per_year_summary(td) if not td.empty else None

    base_rates.to_parquet(RESULT_DIR / "per_family_summary.parquet", index=False)
    if py is not None and not py.empty:
        py.to_parquet(RESULT_DIR / "per_year.parquet", index=False)

    write_readme(eda_info, base_rates, wf, bt, py)


if __name__ == "__main__":
    main()
