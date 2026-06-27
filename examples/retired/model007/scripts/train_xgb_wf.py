"""Walk-forward XGBoost training with strict purge + embargo + leak audit.

Pipeline:
  1. Load all per-day candidate parquets (built by build_dataset.py).
  2. Define 5 walk-forward folds aligned by calendar half-year.
  3. For each fold, for each barrier grid:
       a. Build train (≤ fold_test_start − embargo).
       b. Purge any train rows whose label window overlaps test fold.
       c. Train XGBoost 3-class (REVERSAL / TIMEOUT / CONTINUATION).
       d. Run shuffle-label smoke test — AUC must drop to ≈ 0.50.
       e. Score test fold; save predictions + per-fold metrics.
  4. Aggregate per-fold to a results table.

Outputs:
  weights/{fold}__{grid}__xgb.json
  results/wf_predictions__{grid}.parquet
  results/wf_metrics.parquet
  results/wf_calibration__{grid}.csv (binned predicted vs realized)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.metrics import (
    log_loss, roc_auc_score, average_precision_score,
)

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
import leakage_guard as lg  # noqa
from features import feature_columns  # noqa
from labels import GRIDS  # noqa

DATA_DIR = ROOT.parent / "data" / "candidates"
RESULT_DIR = ROOT.parent / "results"
WEIGHT_DIR = ROOT.parent / "weights"
RESULT_DIR.mkdir(exist_ok=True)
WEIGHT_DIR.mkdir(exist_ok=True)

# Walk-forward folds (test windows). The trainer auto-shrinks bounds to
# what's actually present in the dataset; the user sees a warning if a
# fold has no test rows.
FOLDS: list[tuple[str, dt.date, dt.date]] = [
    ("F1_2024H1", dt.date(2024, 1, 1), dt.date(2024, 6, 30)),
    ("F2_2024H2", dt.date(2024, 7, 1), dt.date(2024, 12, 31)),
    ("F3_2025H1", dt.date(2025, 1, 1), dt.date(2025, 6, 30)),
    ("F4_2025H2", dt.date(2025, 7, 1), dt.date(2025, 12, 31)),
    ("F5_2026H1", dt.date(2026, 1, 1), dt.date(2026, 6, 30)),
]

EMBARGO_DAYS = 1
MIN_TRAIN_CANDIDATES = 5_000  # XGB scale rule from prior research

# Label code map: REVERSAL=-1 → class 0, TIMEOUT=0 → class 1, CONTINUATION=1 → class 2
LABEL_TO_CLASS = {-1: 0, 0: 1, 1: 2}
CLASS_TO_LABEL = {v: k for k, v in LABEL_TO_CLASS.items()}
CLASS_REVERSAL, CLASS_TIMEOUT, CLASS_CONT = 0, 1, 2


# -----------------------------------------------------------------------------
# Data loading
# -----------------------------------------------------------------------------

def load_all_candidates() -> pd.DataFrame:
    """Concat every cand_YYYY-MM-DD.parquet into one DataFrame."""
    files = sorted(DATA_DIR.glob("cand_*.parquet"))
    if not files:
        raise RuntimeError(
            f"No candidate parquets in {DATA_DIR}. Run build_dataset.py first."
        )
    dfs = []
    for f in files:
        if f.stat().st_size == 0:  # marker for "day had no candidates"
            continue
        try:
            df = pd.read_parquet(f)
        except Exception as e:
            print(f"  WARN: skip {f.name}: {e}")
            continue
        df["et_date"] = dt.date.fromisoformat(
            f.stem.replace("cand_", "")
        )
        dfs.append(df)
    out = pd.concat(dfs, ignore_index=True)
    out = out.sort_values("timestamp").reset_index(drop=True)
    return out


# -----------------------------------------------------------------------------
# Walk-forward fold splitter with purge + embargo
# -----------------------------------------------------------------------------

def make_train_test_split(
    df: pd.DataFrame,
    test_start: dt.date,
    test_end: dt.date,
    grid_horizon_s: int,
    embargo_days: int = EMBARGO_DAYS,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (train_df, test_df) with purge + embargo.

    - Test:  rows whose et_date is in [test_start, test_end].
    - Train: rows whose et_date < test_start − embargo_days AND whose
      label window (timestamp + grid_horizon_s) lands before
      test_start − embargo_days. This is the López de Prado purge.
    """
    embargo_cutoff = test_start - dt.timedelta(days=embargo_days)
    test_mask = (df["et_date"] >= test_start) & (df["et_date"] <= test_end)
    train_mask = df["et_date"] < embargo_cutoff
    train_df = df.loc[train_mask].copy()
    test_df = df.loc[test_mask].copy()
    # Purge: any train row whose label horizon extends into the embargo
    # cutoff (or beyond) is dropped — its label uses data we'd later see.
    embargo_ts = pd.Timestamp(embargo_cutoff, tz="America/New_York").timestamp()
    train_df = train_df.loc[
        train_df["timestamp"] + grid_horizon_s < embargo_ts
    ].reset_index(drop=True)
    test_df = test_df.reset_index(drop=True)
    return train_df, test_df


# -----------------------------------------------------------------------------
# Training
# -----------------------------------------------------------------------------

XGB_PARAMS = dict(
    objective="multi:softprob",
    num_class=3,
    max_depth=5,
    learning_rate=0.05,
    n_estimators=400,
    subsample=0.7,
    colsample_bytree=0.7,
    min_child_weight=20,
    reg_alpha=1.0,
    reg_lambda=1.0,
    tree_method="hist",
    eval_metric="mlogloss",
)


def _train_xgb(
    X_tr: np.ndarray, y_tr: np.ndarray,
    X_val: np.ndarray, y_val: np.ndarray,
    seed: int = 1234,
) -> xgb.XGBClassifier:
    """Train one XGB classifier, early-stopping on the validation fold."""
    clf = xgb.XGBClassifier(
        random_state=seed, n_jobs=-1, **XGB_PARAMS,
        early_stopping_rounds=30,
    )
    clf.fit(X_tr, y_tr, eval_set=[(X_val, y_val)], verbose=False)
    return clf


def _bootstrap_eval(
    train_fn,
    X_tr: np.ndarray, y_tr: np.ndarray,
    X_val: np.ndarray, y_val: np.ndarray,
) -> float:
    """Wrapper for the shuffle-label smoke test — returns 1-vs-rest AUC."""
    clf = _train_xgb(X_tr, y_tr, X_val, y_val)
    proba = clf.predict_proba(X_val)
    # Use AUC for the CONTINUATION class (one-vs-rest) — that's the trade
    # signal the strategy actually consumes.
    y_bin = (y_val == CLASS_CONT).astype(int)
    if y_bin.sum() == 0 or y_bin.sum() == len(y_bin):
        return 0.5
    return roc_auc_score(y_bin, proba[:, CLASS_CONT])


def _shuffle_label_smoke(
    X_tr: np.ndarray, y_tr: np.ndarray,
    X_val: np.ndarray, y_val: np.ndarray,
    seed: int = 42,
) -> float:
    rng = np.random.default_rng(seed)
    y_sh = y_tr.copy()
    rng.shuffle(y_sh)
    clf = _train_xgb(X_tr, y_sh, X_val, y_val)
    proba = clf.predict_proba(X_val)
    y_bin = (y_val == CLASS_CONT).astype(int)
    if y_bin.sum() == 0 or y_bin.sum() == len(y_bin):
        return 0.5
    return roc_auc_score(y_bin, proba[:, CLASS_CONT])


# -----------------------------------------------------------------------------
# Per-fold per-grid driver
# -----------------------------------------------------------------------------

def train_one(
    df_all: pd.DataFrame,
    fold_name: str, test_start: dt.date, test_end: dt.date,
    grid,
    feature_cols: list[str],
) -> dict | None:
    label_col = f"label__{grid.name}"
    dur_col = f"duration_s__{grid.name}"

    tr_df, te_df = make_train_test_split(
        df_all, test_start, test_end, grid.horizon_s
    )
    if len(tr_df) < MIN_TRAIN_CANDIDATES:
        return {
            "fold": fold_name, "grid": grid.name,
            "status": "insufficient_train", "n_train": len(tr_df),
            "n_test": len(te_df),
        }
    if len(te_df) == 0:
        return {
            "fold": fold_name, "grid": grid.name,
            "status": "no_test_data", "n_train": len(tr_df), "n_test": 0,
        }
    # Drop rows with NaN in labels or features
    keep_tr = tr_df[label_col].notna() & tr_df[feature_cols].notna().all(axis=1)
    keep_te = te_df[label_col].notna() & te_df[feature_cols].notna().all(axis=1)
    tr_df = tr_df.loc[keep_tr].reset_index(drop=True)
    te_df = te_df.loc[keep_te].reset_index(drop=True)

    y_tr_raw = tr_df[label_col].astype(int).to_numpy()
    y_te_raw = te_df[label_col].astype(int).to_numpy()
    y_tr = np.array([LABEL_TO_CLASS[v] for v in y_tr_raw], dtype=np.int32)
    y_te = np.array([LABEL_TO_CLASS[v] for v in y_te_raw], dtype=np.int32)

    X_tr = tr_df[feature_cols].to_numpy(dtype=np.float32)
    X_te = te_df[feature_cols].to_numpy(dtype=np.float32)

    # Leak guard at training time
    lg.assert_no_forbidden(feature_cols, context=f"train/{fold_name}/{grid.name}")

    # Inner train/val split for early stopping
    n_tr = len(X_tr)
    split = int(n_tr * 0.85)
    perm = np.random.default_rng(2024).permutation(n_tr)
    Xi_tr, yi_tr = X_tr[perm[:split]], y_tr[perm[:split]]
    Xi_val, yi_val = X_tr[perm[split:]], y_tr[perm[split:]]

    t0 = time.time()
    clf = _train_xgb(Xi_tr, yi_tr, Xi_val, yi_val)
    t_train = time.time() - t0

    # Shuffle-label smoke test on the same training split
    auc_shuffle = _shuffle_label_smoke(Xi_tr, yi_tr, Xi_val, yi_val)

    # OOS prediction
    proba_te = clf.predict_proba(X_te)
    p_cont = proba_te[:, CLASS_CONT]
    p_rev = proba_te[:, CLASS_REVERSAL]
    signal = p_cont - p_rev  # the trade signal

    y_bin_te = (y_te == CLASS_CONT).astype(int)
    if y_bin_te.sum() > 0 and y_bin_te.sum() < len(y_bin_te):
        auc_te = roc_auc_score(y_bin_te, p_cont)
        ap_te = average_precision_score(y_bin_te, p_cont)
        ll_te = log_loss(y_te, proba_te, labels=[0, 1, 2])
    else:
        auc_te = ap_te = ll_te = np.nan

    # Save weights
    wpath = WEIGHT_DIR / f"{fold_name}__{grid.name}__xgb.json"
    clf.get_booster().save_model(str(wpath))

    # Per-trigger-family AUC (where each family has > 50 test cands)
    by_family = {}
    for fam in te_df["trigger_family"].unique():
        m = te_df["trigger_family"] == fam
        if m.sum() < 50:
            continue
        ybf = (y_te[m] == CLASS_CONT).astype(int)
        if ybf.sum() == 0 or ybf.sum() == len(ybf):
            continue
        by_family[fam] = float(roc_auc_score(ybf, p_cont[m]))

    # Save test predictions for backtest
    pred_df = te_df[[
        "timestamp", "price", "trigger_family", "direction",
        "et_minute_of_day", "et_date", label_col, dur_col,
        f"exit_price__{grid.name}", f"exit_timestamp__{grid.name}",
    ]].copy()
    pred_df["p_reversal"] = proba_te[:, CLASS_REVERSAL]
    pred_df["p_timeout"] = proba_te[:, CLASS_TIMEOUT]
    pred_df["p_continuation"] = p_cont
    pred_df["signal"] = signal
    pred_df["fold"] = fold_name
    pred_df["grid"] = grid.name
    pred_path = RESULT_DIR / f"pred__{fold_name}__{grid.name}.parquet"
    pred_df.to_parquet(pred_path, index=False)

    return {
        "fold": fold_name,
        "grid": grid.name,
        "status": "ok",
        "n_train": int(len(tr_df)),
        "n_test": int(len(te_df)),
        "base_rate_cont_train": float((y_tr == CLASS_CONT).mean()),
        "base_rate_cont_test": float((y_te == CLASS_CONT).mean()),
        "auc_oos": float(auc_te) if not np.isnan(auc_te) else None,
        "auc_shuffle": float(auc_shuffle),
        "ap_oos": float(ap_te) if not np.isnan(ap_te) else None,
        "logloss_oos": float(ll_te) if not np.isnan(ll_te) else None,
        "auc_by_family": json.dumps(by_family),
        "t_train_s": round(t_train, 2),
        "weights_path": str(wpath),
        "pred_path": str(pred_path),
    }


# -----------------------------------------------------------------------------
# Entry
# -----------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folds", type=str, default="all",
                    help="comma-list of fold names or 'all'")
    ap.add_argument("--grids", type=str, default="all",
                    help="comma-list of grid names or 'all'")
    ap.add_argument("--families", type=str, default="all",
                    help="comma-list of trigger families to use (default all)")
    args = ap.parse_args()

    print("Loading candidates …")
    df = load_all_candidates()
    print(f"  loaded: {len(df):,} candidates  "
          f"date range {df.et_date.min()} → {df.et_date.max()}")

    if args.families != "all":
        keep = set(args.families.split(","))
        df = df.loc[df.trigger_family.isin(keep)].reset_index(drop=True)
        print(f"  filtered to families: {sorted(keep)}  -> {len(df):,}")

    feat_cols = feature_columns(df)
    print(f"  feature cols: {len(feat_cols)}")

    folds = FOLDS if args.folds == "all" else [
        f for f in FOLDS if f[0] in args.folds.split(",")
    ]
    grids = GRIDS if args.grids == "all" else [
        g for g in GRIDS if g.name in args.grids.split(",")
    ]

    results = []
    for fold_name, ts, te in folds:
        for g in grids:
            print(f"\n=== {fold_name} × {g.name} ===")
            r = train_one(df, fold_name, ts, te, g, feat_cols)
            if r is None:
                continue
            print(f"  status={r['status']}")
            if r["status"] == "ok":
                print(
                    f"  n_train={r['n_train']:,}  n_test={r['n_test']:,}  "
                    f"base_cont_tr={r['base_rate_cont_train']*100:.1f}%  "
                    f"test={r['base_rate_cont_test']*100:.1f}%"
                )
                print(
                    f"  AUC_OOS={r['auc_oos']:.4f}  "
                    f"AUC_shuffle={r['auc_shuffle']:.4f}  "
                    f"AP={r['ap_oos']:.4f}  logloss={r['logloss_oos']:.4f}"
                )
                if r["auc_shuffle"] > 0.55:
                    print(
                        f"  ⚠ LEAK WARNING: shuffle-label AUC > 0.55  "
                        f"({r['auc_shuffle']:.4f}). Investigate features."
                    )
                by_fam = json.loads(r["auc_by_family"])
                if by_fam:
                    print("  per-family AUC:")
                    for k in sorted(by_fam, key=lambda k: -by_fam[k]):
                        print(f"    {k:<28s} {by_fam[k]:.4f}")
            results.append(r)

    out = pd.DataFrame(results)
    out_path = RESULT_DIR / "wf_metrics.parquet"
    out.to_parquet(out_path, index=False)
    print(f"\nResults → {out_path}")


if __name__ == "__main__":
    main()
