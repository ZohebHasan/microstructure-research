"""Leakage guard — the lynchpin of this rebuild.

The prior m002's 95 % WR was caused by `ret_300s` (a forward 5-min return
stored alongside backward features) being used as a model input. We
hard-prohibit those columns and any feature whose computation looks past
the candidate timestamp. Every feature pipeline call site MUST run
through these asserts; the audit relies on it.

Usage:
    from leakage_guard import (
        FORBIDDEN_COLS, assert_no_forbidden,
        assert_max_timestamp, shuffle_label_smoke_test,
    )
"""

from __future__ import annotations

from typing import Iterable, Sequence

import numpy as np
import pandas as pd

# These are stored as FORWARD returns in book_features_v3 (data.md §4a).
# Never let them into a feature matrix.
FORBIDDEN_COLS: frozenset[str] = frozenset({
    "ret_10s", "ret_30s", "ret_60s", "ret_300s",
})

# Columns suffixed with these patterns are also assumed forward unless
# explicitly proven otherwise.
FORBIDDEN_SUFFIXES: tuple[str, ...] = (
    "_fwd", "_forward", "_future", "_ahead",
    "_label", "_target", "_outcome",
    "fwd_", "future_", "ahead_",
)


def assert_no_forbidden(cols: Iterable[str], context: str = "") -> None:
    """Hard-fail if any forbidden column name appears in the feature set.

    Catches the m002 leak class: forward-return columns or any name that
    smells like an outcome / label. Run on the X matrix's columns right
    before model.fit() and before model.predict().
    """
    cols = list(cols)
    bad_exact = [c for c in cols if c in FORBIDDEN_COLS]
    bad_suffix = [
        c for c in cols
        if any(s in c.lower() for s in FORBIDDEN_SUFFIXES)
    ]
    if bad_exact or bad_suffix:
        raise AssertionError(
            f"LEAKAGE GUARD TRIPPED ({context}). "
            f"Forbidden columns in feature matrix: "
            f"exact={bad_exact}  suffix-match={bad_suffix}. "
            "These are forward-looking (data.md §4a) and must never "
            "be used as model inputs."
        )


def assert_max_timestamp(
    feat_ts: pd.Series | np.ndarray,
    candidate_ts: pd.Series | np.ndarray,
    tol_s: float = 0.0,
    context: str = "",
) -> None:
    """For every row, the feature's `feat_ts` must be ≤ `candidate_ts`.

    `feat_ts` should be the *latest* event timestamp any feature on that
    row depends on. If you compute a feature as a window
    [t-W, t], pass `t` (the window's right edge) here.
    """
    feat = np.asarray(feat_ts, dtype=np.float64)
    cand = np.asarray(candidate_ts, dtype=np.float64)
    if feat.shape != cand.shape:
        raise AssertionError(
            f"LEAKAGE GUARD ({context}): timestamp shapes differ "
            f"feat={feat.shape} cand={cand.shape}"
        )
    over = feat - cand
    n_bad = int(np.sum(over > tol_s))
    if n_bad:
        worst = float(np.max(over))
        raise AssertionError(
            f"LEAKAGE GUARD ({context}): {n_bad} rows have a feature "
            f"timestamp AFTER the candidate timestamp "
            f"(worst overshoot {worst:.3f}s > tol {tol_s}s)."
        )


def shuffle_label_smoke_test(
    train_fn,
    X: np.ndarray,
    y: np.ndarray,
    n_repeats: int = 3,
    max_auc: float = 0.55,
    rng_seed: int = 1234,
    context: str = "shuffle-label-smoke",
) -> float:
    """Retrain on shuffled labels; AUC must collapse to ≈ 0.50.

    `train_fn(X, y_shuffled, X_eval, y_eval) → auc` is supplied by the
    caller; it should train a fresh model on shuffled training labels
    and return the AUC on a held-out set with the original (unshuffled)
    labels. Repeats are averaged.

    A shuffled-label AUC > `max_auc` is the canonical signature of
    feature leakage — the features carry label information they should
    not have.
    """
    rng = np.random.default_rng(rng_seed)
    aucs: list[float] = []
    n = len(y)
    split = int(n * 0.7)
    for r in range(n_repeats):
        perm = rng.permutation(n)
        Xs, ys = X[perm], y[perm].copy()
        rng.shuffle(ys[:split])
        auc = float(train_fn(Xs[:split], ys[:split], Xs[split:], y[perm][split:]))
        aucs.append(auc)
    mean_auc = float(np.mean(aucs))
    if mean_auc > max_auc:
        raise AssertionError(
            f"LEAKAGE GUARD ({context}): shuffle-label AUC = "
            f"{mean_auc:.4f} > {max_auc}. Features carry label "
            f"information they should not (forward leak suspected). "
            f"Per-run AUCs: {aucs}"
        )
    return mean_auc


def audit_feature_top_shap(
    feature_names: Sequence[str],
    shap_values: np.ndarray,
    top_k: int = 25,
    context: str = "",
) -> list[tuple[str, float]]:
    """Inspect the top-`k` SHAP-importance features and hard-fail if any
    forbidden column slipped in. Run after model training.
    """
    if shap_values.ndim == 2:
        importance = np.abs(shap_values).mean(axis=0)
    else:
        importance = np.abs(shap_values).reshape(-1, len(feature_names)).mean(axis=0)
    order = np.argsort(importance)[::-1][:top_k]
    top = [(feature_names[i], float(importance[i])) for i in order]
    names = [t[0] for t in top]
    assert_no_forbidden(names, context=f"{context}/top_shap")
    return top
