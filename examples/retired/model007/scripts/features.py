"""Leak-free feature pipeline.

For each candidate row from `triggers.generate_candidates`, attach:

  A.  The 48 v3 OB-snapshot features as-of the candidate's tick.
  B.  Backward returns over {10, 30, 60, 180, 300, 900}s — recomputed
      from `price`, NEVER read from the v3 `ret_*` columns (forward).
  C.  Realized volatility over {5, 15, 30}-min rolling backward windows.
  D.  Amihud-style illiquidity over rolling 5-min windows.
  E.  Imbalance momentum (Δ imb_weighted_10 over 30s, 60s back).
  F.  Spread-percentile, depth-velocity-change.
  G.  Trigger context: time-of-day (sin/cos), session distance metrics,
      number of prior triggers today, seconds since last trigger.

Every value at row index `i` depends ONLY on samples with ts ≤ `t_i`.
The `assert_feature_timestamps` helper verifies this invariant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

import leakage_guard as lg

# The 48 OB-snapshot columns from v3 — all naturally as-of-event.
OB_SNAPSHOT_COLS: tuple[str, ...] = (
    "imb_1", "imb_3", "imb_5", "imb_10",
    "imb_weighted_5", "imb_weighted_10",
    "imb_delta_5s", "imb_delta_10s",
    "bid_wall_size", "bid_wall_dist", "ask_wall_size", "ask_wall_dist",
    "wall_imbalance", "wall_count_ratio",
    "spread_bps", "spread_vs_avg", "spread_trend", "spread_percentile",
    "bid_depth_velocity", "ask_depth_velocity", "depth_accel", "tick_pressure",
    "bid_absorption", "ask_absorption", "net_absorption", "absorption_intensity",
    "bid_levels", "ask_levels", "bid_level_density", "ask_level_density",
    "top_heaviness", "book_depth_ratio",
    "bid_orders_top1", "ask_orders_top1", "order_count_imb",
    "avg_order_size_bid", "avg_order_size_ask", "order_concentration",
    "add_rate_bid", "add_rate_ask", "cancel_rate_bid", "cancel_rate_ask",
    "cancel_ratio", "trade_aggressor_imb",
    "large_trade_ratio", "trade_arrival_rate", "trade_size_trend", "trade_intensity",
)

assert len(OB_SNAPSHOT_COLS) == 48, "v3 has 48 OB-snapshot cols"

# Backward return horizons in seconds.
BACK_RETURN_HORIZONS: tuple[int, ...] = (10, 30, 60, 180, 300, 900)

# Realized-vol rolling windows in seconds.
RV_WINDOWS: tuple[int, ...] = (5 * 60, 15 * 60, 30 * 60)


# -----------------------------------------------------------------------------
# Backward-only primitives.
# -----------------------------------------------------------------------------

def _searchsorted_prior(ts: np.ndarray, target: np.ndarray) -> np.ndarray:
    """For each `target[i]`, return the largest j with ts[j] ≤ target[i].
    Returns -1 when no such j exists.
    """
    j = np.searchsorted(ts, target, side="right") - 1
    return j


def _backward_return_arr(
    px: np.ndarray, ts: np.ndarray, window_s: float
) -> np.ndarray:
    """Backward return: (px_now − px[t-window]) / px[t-window]."""
    target = ts - window_s
    j = _searchsorted_prior(ts, target)
    valid = j >= 0
    j_safe = np.where(valid, j, 0)
    past = px[j_safe]
    out = np.where(past > 0, (px - past) / past, np.nan)
    out[~valid] = np.nan
    return out


def _backward_realized_vol(
    px: np.ndarray, ts: np.ndarray, window_s: float
) -> np.ndarray:
    """Realized vol = sqrt(sum of squared log-returns in the prior window).

    Computed per-row via a numpy cumsum trick on tick-by-tick squared
    log-returns, then a searchsorted to bound the rolling window.
    """
    if len(px) < 2:
        return np.full(len(px), np.nan)
    log_ret = np.zeros(len(px))
    log_ret[1:] = np.log(px[1:] / np.clip(px[:-1], 1e-9, None))
    sq = log_ret * log_ret
    csum = np.cumsum(sq)
    target = ts - window_s
    j = _searchsorted_prior(ts, target)
    valid = j >= 0
    j_safe = np.where(valid, j, 0)
    # sum from j+1 .. current i (inclusive) = csum[i] − csum[j]
    i = np.arange(len(px))
    window_sum = csum[i] - csum[j_safe]
    window_sum = np.where(valid, window_sum, np.nan)
    return np.sqrt(window_sum)


def _amihud_illiquidity(
    px: np.ndarray, ts: np.ndarray, trade_intensity: np.ndarray, window_s: float
) -> np.ndarray:
    """Amihud-style: rolling mean of (|return_60s| / trade_intensity)."""
    r60 = _backward_return_arr(px, ts, 60.0)
    ti = np.where(trade_intensity > 1e-6, trade_intensity, np.nan)
    raw = np.abs(r60) / ti
    # rolling mean over `window_s` via the same backward-window primitive.
    return _backward_rolling_mean(raw, ts, window_s)


def _backward_rolling_mean(
    val: np.ndarray, ts: np.ndarray, window_s: float
) -> np.ndarray:
    """Mean of `val` over the prior `window_s` seconds, end-anchored at t.

    Uses cumsum + searchsorted; NaNs in `val` are treated as 0 for the
    sum but reduce the divisor — we approximate by simple cumsum (any
    NaN propagates). For our use that's acceptable; downstream models
    can handle NaN.
    """
    csum = np.nan_to_num(val, nan=0.0).cumsum()
    cnt = (~np.isnan(val)).astype(np.int64).cumsum()
    target = ts - window_s
    j = _searchsorted_prior(ts, target)
    valid = j >= 0
    j_safe = np.where(valid, j, 0)
    i = np.arange(len(val))
    s = csum[i] - csum[j_safe]
    c = cnt[i] - cnt[j_safe]
    out = np.where(c > 0, s / np.maximum(c, 1), np.nan)
    out[~valid] = np.nan
    return out


def _session_vwap(
    px: np.ndarray, ts: np.ndarray, trade_intensity: np.ndarray, et_min: np.ndarray
) -> np.ndarray:
    """Cumulative session VWAP using `trade_intensity` as a volume proxy.

    Resets at every new ET minute_of_day == 0 (handled by caller via
    `et_min`). `trade_intensity` isn't true volume but it's a monotone
    proxy and any monotone proxy yields a valid VWAP-like reference.
    """
    # Detect session boundaries: et_min strictly decreasing → new session.
    boundary = np.zeros(len(px), dtype=bool)
    boundary[0] = True
    if len(px) > 1:
        boundary[1:] = et_min[1:] < et_min[:-1]
    # For each row, vwap = cum( px * w ) / cum( w )  restarted at boundary.
    w = np.where(trade_intensity > 0, trade_intensity, 0.0)
    px_w = px * w
    seg_id = np.cumsum(boundary)
    # cumsum per segment via groupby — vectorise with a numpy trick.
    df = pd.DataFrame({"pxw": px_w, "w": w, "seg": seg_id})
    cum_pxw = df.groupby("seg", sort=False)["pxw"].cumsum().to_numpy()
    cum_w = df.groupby("seg", sort=False)["w"].cumsum().to_numpy()
    return np.where(cum_w > 0, cum_pxw / cum_w, px)


def _session_hi_lo_open(
    px: np.ndarray, et_min: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Running session high, low, and open price (resets each session)."""
    boundary = np.zeros(len(px), dtype=bool)
    boundary[0] = True
    if len(px) > 1:
        boundary[1:] = et_min[1:] < et_min[:-1]
    seg_id = np.cumsum(boundary)
    df = pd.DataFrame({"px": px, "seg": seg_id})
    hi = df.groupby("seg", sort=False)["px"].cummax().to_numpy()
    lo = df.groupby("seg", sort=False)["px"].cummin().to_numpy()
    open_px = df.groupby("seg", sort=False)["px"].transform("first").to_numpy()
    return hi, lo, open_px


# -----------------------------------------------------------------------------
# Top-level feature attach
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class FeatureSpec:
    name: str
    is_forbidden: bool = False


def attach_features(
    candidates: pd.DataFrame,
    day_df: pd.DataFrame,
) -> pd.DataFrame:
    """Compute the full per-candidate feature row.

    candidates  : rows from `triggers.generate_candidates` (timestamp,
                  price, trigger_family, direction, trigger_magnitude,
                  et_minute_of_day).
    day_df      : full v3 day, sorted by timestamp.
    """
    if candidates.empty:
        return candidates

    # ---- Day-level series (computed once across the day, sampled per candidate)
    day_df = day_df.sort_values("timestamp").reset_index(drop=True)
    ts = day_df["timestamp"].to_numpy(dtype=np.float64)
    px = day_df["price"].to_numpy(dtype=np.float64)
    trade_int = day_df["trade_intensity"].to_numpy(dtype=np.float64)

    # ET minute-of-day for VWAP / session anchors
    dt_utc = pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York")
    et_min = ((dt_utc.hour - 9) * 60 + dt_utc.minute - 30).to_numpy(dtype=np.int32)

    # ---- 1. Backward returns (replace the forbidden forward ret_*)
    back_rets: dict[str, np.ndarray] = {}
    for h in BACK_RETURN_HORIZONS:
        back_rets[f"ret_back_{h}s"] = _backward_return_arr(px, ts, h)

    # ---- 2. Realized vol
    rvs: dict[str, np.ndarray] = {}
    for w in RV_WINDOWS:
        rvs[f"rv_back_{w//60}m"] = _backward_realized_vol(px, ts, w)

    # ---- 3. Amihud illiquidity (5-min rolling)
    amihud_5m = _amihud_illiquidity(px, ts, trade_int, 5 * 60)

    # ---- 4. Imbalance momentum — absolute delta (imb is already bounded [-1,1])
    imb = day_df["imb_weighted_10"].to_numpy(dtype=np.float64)
    def _abs_delta(arr, ts, w):
        j = _searchsorted_prior(ts, ts - w)
        valid = j >= 0
        j_safe = np.where(valid, j, 0)
        out = arr - arr[j_safe]
        out[~valid] = np.nan
        return out
    imb_shift_30s = _abs_delta(imb, ts, 30.0)
    imb_shift_60s = _abs_delta(imb, ts, 60.0)

    # ---- 5. Session anchors
    vwap = _session_vwap(px, ts, trade_int, et_min)
    hi, lo, op = _session_hi_lo_open(px, et_min)
    dist_open = (px - op) / op
    dist_hi = (px - hi) / hi
    dist_lo = (px - lo) / lo
    dist_vwap = (px - vwap) / vwap

    # ---- 6. Spread / depth velocity context (just rolling-mean smoothing)
    spr_pct = day_df["spread_percentile"].to_numpy(dtype=np.float64)
    spr_pct_5m = _backward_rolling_mean(spr_pct, ts, 5 * 60)
    dv_diff = (
        day_df["bid_depth_velocity"].to_numpy()
        - day_df["ask_depth_velocity"].to_numpy()
    )
    dv_diff_5m = _backward_rolling_mean(dv_diff, ts, 5 * 60)

    # ---- Sample at candidate indices.
    cand_ts = candidates["timestamp"].to_numpy(dtype=np.float64)
    idx = np.searchsorted(ts, cand_ts, side="right") - 1
    idx = np.clip(idx, 0, len(ts) - 1)

    out = candidates.copy()

    # OB snapshot at the candidate's index (as-of-event by construction)
    for c in OB_SNAPSHOT_COLS:
        out[c] = day_df[c].to_numpy()[idx]

    # Backward returns
    for k, v in back_rets.items():
        out[k] = v[idx]
    # Realized vols
    for k, v in rvs.items():
        out[k] = v[idx]
    out["amihud_5m"] = amihud_5m[idx]
    out["imb_w10_chg_30s"] = imb_shift_30s[idx]
    out["imb_w10_chg_60s"] = imb_shift_60s[idx]
    out["spread_pct_5m"] = spr_pct_5m[idx]
    out["depth_vel_diff_5m"] = dv_diff_5m[idx]

    # Session-relative
    out["dist_open"] = dist_open[idx]
    out["dist_session_hi"] = dist_hi[idx]
    out["dist_session_lo"] = dist_lo[idx]
    out["dist_vwap"] = dist_vwap[idx]

    # ---- 7. Time-of-day (sin/cos)
    minute = out["et_minute_of_day"].to_numpy(dtype=np.float64)
    # 390-minute trading day
    phase = 2.0 * np.pi * minute / 390.0
    out["tod_sin"] = np.sin(phase)
    out["tod_cos"] = np.cos(phase)

    # ---- 8. Trigger sequence context: per-day, ordered by ts
    out = out.sort_values("timestamp").reset_index(drop=True)
    out["trig_count_today"] = np.arange(1, len(out) + 1, dtype=np.int32)
    same_dir_prev = (
        out.groupby("direction", sort=False)["timestamp"].shift(1)
    )
    out["secs_since_prev_same_dir"] = (out["timestamp"] - same_dir_prev).fillna(99999).astype(np.float32)

    # Hard leak guard — confirm none of the forbidden cols leaked in.
    feature_cols = _feature_columns(out)
    lg.assert_no_forbidden(feature_cols, context="attach_features")
    return out


def _feature_columns(df: pd.DataFrame) -> list[str]:
    """All columns we'd hand to the model — exclude metadata + labels."""
    exclude_prefix = ("label__", "label_str__", "duration_s__",
                      "exit_price__", "exit_timestamp__",
                      "up_barrier__", "dn_barrier__")
    meta = {
        "timestamp", "price", "trigger_family", "direction",
        "et_minute_of_day", "et_date", "year", "quarter", "date",
    }
    out = []
    for c in df.columns:
        if c in meta:
            continue
        if any(c.startswith(p) for p in exclude_prefix):
            continue
        # Skip non-numeric columns defensively
        if df[c].dtype == object or str(df[c].dtype).startswith("datetime"):
            continue
        out.append(c)
    return out


def feature_columns(df: pd.DataFrame) -> list[str]:
    """Public alias (validated against the leak-guard)."""
    cols = _feature_columns(df)
    lg.assert_no_forbidden(cols, context="feature_columns")
    return cols


if __name__ == "__main__":
    import sys, datetime as dt
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from data_io import read_day, filter_rth  # noqa
    from triggers import generate_candidates  # noqa
    from labels import label_all_grids  # noqa

    d = dt.date(2024, 2, 14)
    df = filter_rth(read_day(d))
    cands = generate_candidates(df)
    feat = attach_features(cands, df)
    feat = label_all_grids(feat, df)
    cols = feature_columns(feat)
    print(f"{d}: candidates={len(feat):,}  total cols={len(feat.columns)}  "
          f"feature cols={len(cols)}")
    print("\nfirst 10 feature cols:", cols[:10])
    print("last 10 feature cols:", cols[-10:])
    # NaN audit (first few rows might have NaNs from the warmup)
    miss = feat[cols].isna().mean().sort_values(ascending=False).head(10)
    print("\ntop-10 most-missing feature cols:")
    print(miss.to_string())
