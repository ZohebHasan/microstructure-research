"""XGB live scorer for model002 entries.

Loads the long + short boosters once at construction and scores
52-feature row vectors. Feature column order MUST match the order the
models were trained against (`FEATURE_COLS` in `constants.py`), since
xgboost validates named-feature DMatrices on `predict`.

Thread-safe: `xgboost.Booster.predict` is GIL-bounded and this class
mutates no state after `load()`.
"""
from __future__ import annotations

import logging
from typing import Optional

import numpy as np

from project003.models.series_00.model002.constants import (
    ENTRY_HORIZON_MIN,
    FEATURE_COLS,
    WEIGHTS_DIR,
)

log = logging.getLogger("model002.scheduler")


class _XGBLiveScorer:
    """Loads long + short XGB boosters and scores 52-feature vectors.

    Failure to load leaves the scorer disabled (`loaded` stays False).
    The scheduler must check `loaded` before calling `score` — a
    degraded scorer always returns `(0.0, 0.0)` so no threshold can
    fire from junk."""

    def __init__(self, horizon_min: int = ENTRY_HORIZON_MIN):
        import xgboost as xgb
        self._xgb = xgb
        self._long: Optional["xgb.Booster"] = None
        self._short: Optional["xgb.Booster"] = None
        self._horizon = int(horizon_min)
        self._loaded = False

    def load(self) -> bool:
        """Eager-load both weights. Returns True iff both files were
        found and parsed."""
        import xgboost as xgb
        long_path = WEIGHTS_DIR / f"xgb_long_{self._horizon}m.json"
        short_path = WEIGHTS_DIR / f"xgb_short_{self._horizon}m.json"
        if not long_path.exists() or not short_path.exists():
            log.error(
                "model002 XGB weights missing: long=%s short=%s",
                long_path.exists(), short_path.exists(),
            )
            return False
        try:
            self._long = xgb.Booster()
            self._long.load_model(str(long_path))
            self._short = xgb.Booster()
            self._short.load_model(str(short_path))
            self._loaded = True
            log.info(
                "model002 XGB scorer ready: horizon=%dm long=%s short=%s",
                self._horizon, long_path.name, short_path.name,
            )
            return True
        except Exception:
            log.exception("model002 XGB load failed")
            return False

    @property
    def loaded(self) -> bool:
        return self._loaded

    def score(self, feats_52: np.ndarray) -> tuple[float, float]:
        """Return `(P_long_continuation, P_short_continuation)`. Both
        are in `[0, 1]`. Returns `(0.0, 0.0)` on any error, on NaN/inf
        inputs/outputs, or if the scorer isn't loaded — no threshold
        can fire on junk.

        F22 fix (2026-05-14 audit): explicit NaN/inf guards on both
        the input feature vector AND the model output. XGBoost can
        return NaN through `predict` (no exception) if the input
        matrix contains NaN; downstream comparisons with NaN are
        False (any comparison with NaN), but `direction = "long" if
        p_long >= p_short else "short"` silently flips to "short"
        when p_long is NaN — accidentally trading the wrong side.
        """
        if not self._loaded or self._long is None or self._short is None:
            return 0.0, 0.0
        try:
            X = np.asarray(feats_52, dtype=np.float32).reshape(1, -1)
            if X.shape[1] != 52:
                return 0.0, 0.0
            # Reject non-finite inputs — propagating these to the
            # model yields NaN outputs.
            if not np.all(np.isfinite(X)):
                log.warning("model002 score: non-finite feature in vector — "
                            "returning (0.0, 0.0)")
                return 0.0, 0.0
            dm = self._xgb.DMatrix(X, feature_names=FEATURE_COLS)
            p_long = float(self._long.predict(dm)[0])
            p_short = float(self._short.predict(dm)[0])
            # Reject non-finite outputs.
            import math as _math
            if not (_math.isfinite(p_long) and _math.isfinite(p_short)):
                log.warning("model002 score: NaN/inf in output "
                            "p_long=%r p_short=%r — returning zeros",
                            p_long, p_short)
                return 0.0, 0.0
            return p_long, p_short
        except Exception:
            log.exception("model002 score failed")
            return 0.0, 0.0
