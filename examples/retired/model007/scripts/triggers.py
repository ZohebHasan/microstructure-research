"""Multi-trigger candidate generator.

A *candidate* is a (timestamp, direction) pair where a directional
impulse just fired. We sweep multiple trigger families and let the
validation layer decide which carry signal.

LEAK-FREE GUARANTEE: every trigger uses **only** data with timestamp
≤ the candidate's timestamp. All rolling windows are *time-based*
(via DatetimeIndex.rolling("30T")) to avoid the row-count window bug
that produced the m001/m002 train-serve skew.

Each function takes a per-day DataFrame (rows = OB events, columns =
v3 schema) and returns a per-day candidates DataFrame with columns:
    timestamp, price, trigger_family, direction, trigger_magnitude,
    trigger_extras (json), et_minute_of_day
"""

from __future__ import annotations

from typing import Iterator

import numpy as np
import pandas as pd

# -----------------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------------

WARMUP_MIN = 30          # no triggers in first 30 min of session (warmup)
DEBOUNCE_S = 60          # one fire per (family, direction) per 60s
ROLLING_HISTORY_MIN = 30 # rolling-quantile / z-score lookback

# Trigger thresholds (basis points of pct return — i.e. R=0.0015 means 0.15%).
MOMO_30S_GRID = (0.0015, 0.0020, 0.0030)
MOMO_60S_GRID = (0.0025, 0.0040)
OFI_Z_THRESHOLD = 2.5
VOL_BURST_Q = 0.95
ABSORPTION_Q = 0.90


# -----------------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------------

def _ts_index(df: pd.DataFrame) -> pd.DataFrame:
    """Return df with a UTC DatetimeIndex from `timestamp` (epoch seconds).

    Required for time-based pandas rolling windows. We avoid mutating
    the original df.
    """
    out = df.copy()
    out.index = pd.to_datetime(out["timestamp"].to_numpy(), unit="s", utc=True)
    out.index.name = "ts"
    return out


def _backward_return(
    prices: pd.Series, window_s: int, ts_seconds: np.ndarray | None = None,
) -> pd.Series:
    """Backward return at each tick: (price_now − price_{t-window_s}) / price_{t-window_s}.

    Uses pure numpy.searchsorted on epoch-seconds — handles duplicate
    timestamps cleanly (pandas reindex cannot). For each `t` we find the
    *latest* sample with ts ≤ `t - window_s`. Rows whose lookback falls
    before the day's first sample → NaN.

    `ts_seconds` is an optional float64 epoch-seconds array aligned to
    `prices`. If None, derived from `prices.index` (must be DatetimeIndex).
    """
    px = prices.to_numpy(dtype=np.float64)
    if ts_seconds is None:
        # DatetimeIndex → epoch seconds
        ts_seconds = prices.index.astype("int64").to_numpy() / 1e9
    ts = ts_seconds
    target = ts - float(window_s)
    # latest sample with ts ≤ target  ←→  searchsorted right then -1
    j = np.searchsorted(ts, target, side="right") - 1
    valid = j >= 0
    j_safe = np.where(valid, j, 0)
    past_px = px[j_safe]
    ret = np.where(past_px > 0, (px - past_px) / past_px, np.nan)
    ret[~valid] = np.nan
    return pd.Series(ret, index=prices.index)


def _rolling_quantile_prior(s: pd.Series, window: str, q: float) -> pd.Series:
    """Rolling quantile over the prior `window` (e.g. "30min") — current
    row excluded. Computed by shifting first then rolling.
    """
    return s.rolling(window, closed="left").quantile(q)


def _rolling_zscore_prior(s: pd.Series, window: str) -> pd.Series:
    mean = s.rolling(window, closed="left").mean()
    std = s.rolling(window, closed="left").std(ddof=0)
    return (s - mean) / std.replace(0, np.nan)


def _warmup_mask(df: pd.DataFrame, ts_index: pd.DatetimeIndex) -> np.ndarray:
    """Mask out the first WARMUP_MIN minutes of each session.

    df must have an et_date column; we use it to find session-start.
    For each row, exclude if it is within WARMUP_MIN of session start.
    """
    et = ts_index.tz_convert("America/New_York")
    et_min = (et.hour - 9) * 60 + et.minute - 30  # 0 = 09:30
    return (et_min >= WARMUP_MIN) & (et_min < 390)  # before 16:00


# -----------------------------------------------------------------------------
# Per-family trigger functions — each returns a mask + magnitude per row.
# Direction is computed at the call site.
# -----------------------------------------------------------------------------

def _trig_momo(df_i: pd.DataFrame, seconds: int, threshold: float):
    """MOMO_{seconds}s with |back-return| ≥ threshold."""
    ts_s = df_i["timestamp"].to_numpy(dtype=np.float64)
    ret = _backward_return(df_i["price"], seconds, ts_seconds=ts_s)
    up = (ret >= threshold).to_numpy()
    dn = (ret <= -threshold).to_numpy()
    return up, dn, ret.to_numpy()


def _trig_breakout_5m(df_i: pd.DataFrame):
    """Price exceeds 5-min rolling high (or below low) by at least 1 tick.

    1 tick on TSLA = $0.01. We use a small epsilon (0.5 cents) to avoid
    boundary degeneracy.
    """
    p = df_i["price"]
    hi = p.rolling("5min", closed="left").max()
    lo = p.rolling("5min", closed="left").min()
    eps = 0.005
    up = (p > (hi + eps)).to_numpy()
    dn = (p < (lo - eps)).to_numpy()
    mag = (p - (hi + lo) / 2).to_numpy()
    return up, dn, mag


def _trig_vol_burst(df_i: pd.DataFrame):
    """VOL_BURST: trade_arrival_rate ≥ rolling-30m q95.

    Direction inferred from `trade_aggressor_imb` sign at the same tick
    (positive = buy-driven → UP candidate; negative = sell-driven).
    """
    rate = df_i["trade_arrival_rate"]
    thresh = _rolling_quantile_prior(rate, f"{ROLLING_HISTORY_MIN}min", VOL_BURST_Q)
    fire = ((rate >= thresh) & thresh.notna() & (thresh > 0)).to_numpy()
    aggr = df_i["trade_aggressor_imb"].to_numpy()
    up = fire & (aggr > 0)
    dn = fire & (aggr < 0)
    return up, dn, rate.to_numpy()


def _trig_absorption(df_i: pd.DataFrame):
    """ABSORPTION: absorption_intensity ≥ rolling-30m q90, direction from
    `net_absorption` sign (positive = bid-side absorbing sells → UP).
    """
    absi = df_i["absorption_intensity"]
    thresh = _rolling_quantile_prior(absi, f"{ROLLING_HISTORY_MIN}min", ABSORPTION_Q)
    fire = ((absi >= thresh) & thresh.notna() & (thresh > 0)).to_numpy()
    net = df_i["net_absorption"].to_numpy()
    up = fire & (net > 0)
    dn = fire & (net < 0)
    return up, dn, absi.to_numpy()


def _trig_ofi_impulse(df_i: pd.DataFrame):
    """OFI_IMPULSE: |imb_weighted_10 z-score| ≥ threshold (rolling 30m)."""
    imb = df_i["imb_weighted_10"]
    z = _rolling_zscore_prior(imb, f"{ROLLING_HISTORY_MIN}min")
    up = (z >= OFI_Z_THRESHOLD).to_numpy()
    dn = (z <= -OFI_Z_THRESHOLD).to_numpy()
    return up, dn, z.to_numpy()


# -----------------------------------------------------------------------------
# Top-level driver
# -----------------------------------------------------------------------------

REQUIRED_COLS = (
    "timestamp", "price",
    "trade_arrival_rate", "trade_aggressor_imb",
    "absorption_intensity", "net_absorption",
    "imb_weighted_10",
)


def _emit(
    df_i: pd.DataFrame,
    mask_up: np.ndarray, mask_dn: np.ndarray,
    family: str,
    mag: np.ndarray,
) -> pd.DataFrame:
    """Materialise (family, direction) candidates from boolean masks."""
    rows = []
    ts = df_i["timestamp"].to_numpy()
    px = df_i["price"].to_numpy()
    et_min = df_i["et_minute_of_day"].to_numpy()
    if mask_up.any():
        idx = np.where(mask_up)[0]
        rows.append(pd.DataFrame({
            "timestamp": ts[idx],
            "price": px[idx],
            "trigger_family": family,
            "direction": "UP",
            "trigger_magnitude": mag[idx],
            "et_minute_of_day": et_min[idx],
        }))
    if mask_dn.any():
        idx = np.where(mask_dn)[0]
        rows.append(pd.DataFrame({
            "timestamp": ts[idx],
            "price": px[idx],
            "trigger_family": family,
            "direction": "DOWN",
            "trigger_magnitude": mag[idx],
            "et_minute_of_day": et_min[idx],
        }))
    if not rows:
        return pd.DataFrame(columns=[
            "timestamp", "price", "trigger_family",
            "direction", "trigger_magnitude", "et_minute_of_day",
        ])
    return pd.concat(rows, ignore_index=True)


def _debounce(cands: pd.DataFrame, window_s: int = DEBOUNCE_S) -> pd.DataFrame:
    """Keep at most one candidate per (family, direction) per `window_s`."""
    if cands.empty:
        return cands
    cands = cands.sort_values("timestamp").reset_index(drop=True)
    keep = np.zeros(len(cands), dtype=bool)
    last_seen: dict[tuple[str, str], float] = {}
    for i, row in enumerate(cands.itertuples(index=False)):
        key = (row.trigger_family, row.direction)
        last = last_seen.get(key, -1e18)
        if row.timestamp - last >= window_s:
            keep[i] = True
            last_seen[key] = row.timestamp
    return cands.loc[keep].reset_index(drop=True)


def generate_candidates(day_df: pd.DataFrame) -> pd.DataFrame:
    """Generate all candidates for a single day.

    `day_df` must contain at least REQUIRED_COLS. The function adds an
    `et_minute_of_day` column internally and applies session warmup.
    """
    missing = [c for c in REQUIRED_COLS if c not in day_df.columns]
    if missing:
        raise ValueError(f"missing required cols: {missing}")
    # Sort by timestamp (defensive — v3 is typically already sorted).
    day_df = day_df.sort_values("timestamp").reset_index(drop=True)
    df_i = _ts_index(day_df)

    et = df_i.index.tz_convert("America/New_York")
    df_i["et_minute_of_day"] = ((et.hour - 9) * 60 + et.minute - 30).astype("int32")

    warmup_ok = _warmup_mask(df_i, df_i.index)

    parts: list[pd.DataFrame] = []

    # MOMO_30s
    for thr in MOMO_30S_GRID:
        up, dn, mag = _trig_momo(df_i, 30, thr)
        up = up & warmup_ok; dn = dn & warmup_ok
        parts.append(_emit(df_i, up, dn, f"MOMO_30s_{int(thr*10000)}bp", mag))
    # MOMO_60s
    for thr in MOMO_60S_GRID:
        up, dn, mag = _trig_momo(df_i, 60, thr)
        up = up & warmup_ok; dn = dn & warmup_ok
        parts.append(_emit(df_i, up, dn, f"MOMO_60s_{int(thr*10000)}bp", mag))
    # BREAKOUT_5m
    up, dn, mag = _trig_breakout_5m(df_i)
    up = up & warmup_ok; dn = dn & warmup_ok
    parts.append(_emit(df_i, up, dn, "BREAKOUT_5m", mag))
    # VOL_BURST
    up, dn, mag = _trig_vol_burst(df_i)
    up = up & warmup_ok; dn = dn & warmup_ok
    parts.append(_emit(df_i, up, dn, "VOL_BURST", mag))
    # ABSORPTION
    up, dn, mag = _trig_absorption(df_i)
    up = up & warmup_ok; dn = dn & warmup_ok
    parts.append(_emit(df_i, up, dn, "ABSORPTION", mag))
    # OFI_IMPULSE
    up, dn, mag = _trig_ofi_impulse(df_i)
    up = up & warmup_ok; dn = dn & warmup_ok
    parts.append(_emit(df_i, up, dn, "OFI_IMPULSE", mag))

    cands = pd.concat(parts, ignore_index=True)
    cands = _debounce(cands)
    return cands.sort_values("timestamp").reset_index(drop=True)


if __name__ == "__main__":
    # Self-test on a recent local day
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from data_io import read_day, filter_rth  # noqa
    import datetime as dt

    d = dt.date(2024, 2, 14)
    df = read_day(d)
    df = filter_rth(df)
    cands = generate_candidates(df)
    print(f"{d}: rows={len(df):,}  candidates={len(cands):,}")
    print(cands.groupby(["trigger_family", "direction"]).size().to_string())
