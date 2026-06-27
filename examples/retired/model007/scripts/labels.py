"""Triple-barrier labeling with duration capture.

For each candidate (t, direction), determine which barrier is hit first:
  UP_HIT (favorable Y% move in direction d),
  DOWN_HIT (adverse Z% move against d),
  TIME_HIT (T minutes elapsed without either).

Output also carries the *duration* (seconds to first hit) which we use
for the survival model and the per-trade exit logic.

This function looks at price[t+ε : t+T] — that is the **label**, not
features. Labels are allowed to look forward; features are not.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

UP_HIT = 1
DOWN_HIT = -1
TIME_HIT = 0


@dataclass(frozen=True)
class BarrierGrid:
    name: str
    up_pct: float    # favorable move (e.g. 0.30 for 0.30%)
    dn_pct: float    # adverse move
    horizon_s: int   # time barrier (seconds)


GRIDS: tuple[BarrierGrid, ...] = (
    BarrierGrid("fast_scalp_30_15_15m", 0.30, 0.15, 15 * 60),
    BarrierGrid("med_swing_50_25_30m",  0.50, 0.25, 30 * 60),
    BarrierGrid("symmetric_30_30_15m",  0.30, 0.30, 15 * 60),
    BarrierGrid("big_swing_80_40_60m",  0.80, 0.40, 60 * 60),
)


def _resolve_one_side(
    prices: np.ndarray,
    timestamps: np.ndarray,
    start_idx: int,
    start_price: float,
    horizon_s: int,
    up_barrier: float,
    dn_barrier: float,
) -> tuple[int, float]:
    """Walk forward from `start_idx` until a barrier or the time horizon.

    Returns (label, duration_s). Vectorising this across all candidates
    is the bottleneck — see `label_candidates` for the batched path.
    """
    t0 = timestamps[start_idx]
    t_end = t0 + horizon_s
    # Linear scan from start_idx until time horizon or barrier hit.
    n = len(prices)
    for j in range(start_idx + 1, n):
        if timestamps[j] > t_end:
            return TIME_HIT, horizon_s
        p = prices[j]
        if p >= up_barrier:
            return UP_HIT, timestamps[j] - t0
        if p <= dn_barrier:
            return DOWN_HIT, timestamps[j] - t0
    return TIME_HIT, horizon_s


def label_candidates(
    candidates: pd.DataFrame,
    day_df: pd.DataFrame,
    grid: BarrierGrid,
) -> pd.DataFrame:
    """Vectorised-ish triple-barrier labeling.

    For each row in `candidates`, find the first time `day_df.price`
    crosses an up- or down-barrier in [t, t+horizon_s]. Returns a
    new DataFrame with added columns:
      label, label_str, duration_s, exit_price, exit_timestamp,
      up_barrier, dn_barrier

    Optimisation: pre-compute searchsorted index of each candidate in
    day_df, then scan forward up to a max look-ahead determined by tick
    density. For 60-min horizons and ~60ms ticks this is ~60k events
    per candidate scanned in C-loops via numpy.
    """
    if candidates.empty:
        return candidates.assign(
            label=pd.Series(dtype="int8"),
            label_str=pd.Series(dtype=object),
            duration_s=pd.Series(dtype="float32"),
            exit_price=pd.Series(dtype="float32"),
            exit_timestamp=pd.Series(dtype="float64"),
            up_barrier=pd.Series(dtype="float32"),
            dn_barrier=pd.Series(dtype="float32"),
        )

    day_df = day_df.sort_values("timestamp").reset_index(drop=True)
    timestamps = day_df["timestamp"].to_numpy(dtype=np.float64)
    prices = day_df["price"].to_numpy(dtype=np.float64)

    cand_ts = candidates["timestamp"].to_numpy(dtype=np.float64)
    cand_px = candidates["price"].to_numpy(dtype=np.float64)
    dirs = candidates["direction"].to_numpy()

    # For each candidate, find its index in day_df.
    start_idx = np.searchsorted(timestamps, cand_ts, side="left")

    n = len(candidates)
    labels = np.full(n, TIME_HIT, dtype=np.int8)
    durations = np.full(n, float(grid.horizon_s), dtype=np.float32)
    exit_px = np.full(n, np.nan, dtype=np.float32)
    exit_ts = np.full(n, np.nan, dtype=np.float64)
    up_bar = np.full(n, np.nan, dtype=np.float32)
    dn_bar = np.full(n, np.nan, dtype=np.float32)

    for i in range(n):
        si = int(start_idx[i])
        if si >= len(timestamps):
            continue
        sp = float(cand_px[i])
        # Convention: `up_pct` is the *favorable* move; `dn_pct` is the
        # *adverse* move. For a DOWN candidate, "favorable" means price
        # falls by up_pct, "adverse" means price rises by dn_pct.
        if dirs[i] == "UP":
            ub = sp * (1.0 + grid.up_pct / 100.0)
            db = sp * (1.0 - grid.dn_pct / 100.0)
        else:  # DOWN
            ub = sp * (1.0 + grid.dn_pct / 100.0)  # adverse (price rises)
            db = sp * (1.0 - grid.up_pct / 100.0)  # favorable (price falls)
        up_bar[i] = ub
        dn_bar[i] = db

        lbl, dur = _resolve_one_side(
            prices, timestamps, si, sp, grid.horizon_s, ub, db
        )
        labels[i] = lbl
        durations[i] = dur
        # Resolve exit price/timestamp for bookkeeping
        if lbl == UP_HIT:
            exit_px[i] = ub
            exit_ts[i] = cand_ts[i] + dur
        elif lbl == DOWN_HIT:
            exit_px[i] = db
            exit_ts[i] = cand_ts[i] + dur
        else:
            # TIME_HIT: take the price at horizon end
            j_end = int(np.searchsorted(timestamps, cand_ts[i] + grid.horizon_s,
                                        side="right")) - 1
            if j_end >= 0 and j_end < len(prices):
                exit_px[i] = float(prices[j_end])
                exit_ts[i] = float(timestamps[j_end])
            else:
                exit_px[i] = sp
                exit_ts[i] = cand_ts[i] + grid.horizon_s

    # Re-interpret labels in the candidate's frame: a directional candidate
    # benefits from a "favorable" move. We re-encode so:
    #   +1 = favorable barrier hit ("continuation")
    #   -1 = adverse barrier hit ("reversal")
    #    0 = timeout
    relabel = np.where(
        labels == TIME_HIT, 0,
        np.where(
            (dirs == "UP") & (labels == UP_HIT), 1,
            np.where(
                (dirs == "UP") & (labels == DOWN_HIT), -1,
                np.where(
                    (dirs == "DOWN") & (labels == DOWN_HIT), 1,
                    -1,  # DOWN candidate, UP_HIT = adverse
                ),
            ),
        ),
    ).astype(np.int8)
    label_str = np.where(relabel == 1, "CONTINUATION",
                np.where(relabel == -1, "REVERSAL", "TIMEOUT"))

    out = candidates.copy()
    out[f"label__{grid.name}"] = relabel
    out[f"label_str__{grid.name}"] = label_str
    out[f"duration_s__{grid.name}"] = durations
    out[f"exit_price__{grid.name}"] = exit_px
    out[f"exit_timestamp__{grid.name}"] = exit_ts
    out[f"up_barrier__{grid.name}"] = up_bar
    out[f"dn_barrier__{grid.name}"] = dn_bar
    return out


def label_all_grids(
    candidates: pd.DataFrame,
    day_df: pd.DataFrame,
) -> pd.DataFrame:
    """Apply every barrier grid to the candidates. Result has one set of
    label/duration columns per grid (suffixed `__<grid.name>`).
    """
    out = candidates.copy()
    for grid in GRIDS:
        out = label_candidates(out, day_df, grid)
    return out


if __name__ == "__main__":
    import sys, datetime as dt
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).parent))
    from data_io import read_day, filter_rth  # noqa
    from triggers import generate_candidates  # noqa

    d = dt.date(2024, 2, 14)
    df = filter_rth(read_day(d))
    cands = generate_candidates(df)
    print(f"{d}: cands={len(cands):,}")
    labeled = label_all_grids(cands, df)
    print(f"  columns added: {len(labeled.columns) - len(cands.columns)}")
    print("\nLabel base rates per (grid, direction):")
    for g in GRIDS:
        col = f"label__{g.name}"
        for direction in ("UP", "DOWN"):
            sub = labeled[labeled.direction == direction]
            if len(sub) == 0:
                continue
            up_rate = (sub[col] == 1).mean()
            print(f"  {g.name:<28s} {direction:5s}  n={len(sub):4d}  "
                  f"cont={up_rate*100:5.1f}%  rev={(sub[col]==-1).mean()*100:5.1f}%  "
                  f"timeout={(sub[col]==0).mean()*100:5.1f}%")
