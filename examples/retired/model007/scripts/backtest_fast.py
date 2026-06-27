"""Vectorised 0DTE backtest.

Same realism as `backtest_eodhd.py` (real EODHD bid/ask + IV when available,
BS+vol fallback otherwise) but the per-trade Python forward-scan is
replaced with numpy operations. ~50–100× faster, so the full
walk-forward fits in minutes rather than hours.

Simplification vs the cascade exit: this version uses a single profit
target + stop + trail + time-stop (no partial T1 exit). For 0DTE the
difference is small and the per-trade PnL direction is identical.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import norm

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from data_io import REPO, read_day, filter_rth  # noqa

RESULT_DIR = ROOT.parent / "results"
RESULT_DIR.mkdir(exist_ok=True)

EODHD_PATH = REPO / "data" / "eodhd_atm_chain.parquet"

# Cost / exit knobs
SLIPPAGE_TICK = 0.01
SPREAD_FALLBACK_BPS = 100
R_FREE = 0.05
PROFIT_TARGET = 0.30    # +30 % premium → take profit
STOP_LOSS = -0.30       # −30 % premium → cut
TRAIL_ARM = 0.25        # arm trail once peak ≥ +25 %
TRAIL_DROP = 0.10       # close if peak − pl ≥ +10pp
TIME_STOP_S = 15 * 60
CASH_PER_TRADE = 1_000.0
TRADE_DEBOUNCE_S = 60

THRESHOLD_GRID = (0.30, 0.35, 0.40, 0.45, 0.50, 0.55)
THRESHOLD_FIELD = "p_continuation"


# -----------------------------------------------------------------------------
# Vectorised BS
# -----------------------------------------------------------------------------

def bs_price_vec(
    S: np.ndarray, K: float, T: np.ndarray, r: float, sigma: float,
    is_call: bool,
) -> np.ndarray:
    """BS price across a vector of (S, T) — sigma scalar."""
    sq = sigma * np.sqrt(np.maximum(T, 1e-9))
    d1 = (np.log(np.maximum(S, 1e-9) / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    if is_call:
        out = S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2)
        intr = np.maximum(S - K, 0.0)
    else:
        out = K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)
        intr = np.maximum(K - S, 0.0)
    return np.where((T > 1e-8) & (sigma > 1e-6), out, intr)


# -----------------------------------------------------------------------------
# EODHD lookup
# -----------------------------------------------------------------------------

def load_eodhd() -> pd.DataFrame | None:
    if not EODHD_PATH.exists():
        return None
    df = pd.read_parquet(EODHD_PATH)
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df


def lookup_eodhd(eodhd: pd.DataFrame, date: dt.date, spot: float,
                 is_call: bool) -> dict | None:
    if eodhd is None:
        return None
    sub = eodhd.loc[eodhd["date"] == date]
    if sub.empty:
        return None
    K_col = "call_strike" if is_call else "put_strike"
    sub = sub.assign(_d=np.abs(sub[K_col].astype(float) - spot))
    row = sub.sort_values("_d").iloc[0]
    if is_call:
        bid, ask, iv = float(row["call_bid"]), float(row["call_ask"]), float(row["call_iv"])
        K = float(row["call_strike"])
    else:
        bid, ask, iv = float(row["put_bid"]), float(row["put_ask"]), float(row["put_iv"])
        K = float(row["put_strike"])
    mid = 0.5 * (bid + ask)
    spread_bps = (ask - bid) / max(mid, 0.01) * 10_000.0
    return {"iv": min(iv, 2.0), "K": K, "spread_bps": spread_bps}


# -----------------------------------------------------------------------------
# Per-trade vectorised simulator
# -----------------------------------------------------------------------------

def simulate_trade_fast(
    entry_ts: float, entry_et_min: int, entry_spot: float, is_call: bool,
    iv: float, K: float, spread_bps: float, day_ts: np.ndarray, day_px: np.ndarray,
) -> dict:
    """Vectorised simulator.

    Returns dict with exit_reason, pl_pct, hold_seconds, entry_premium.
    """
    seconds_to_close = max((390 - entry_et_min) * 60.0, 60.0)
    expiry_ts = entry_ts + seconds_to_close
    # Entry mid via BS (consistent with exit pricing)
    T0 = seconds_to_close / (365.25 * 24 * 3600)
    mid_at_entry = float(bs_price_vec(
        np.array([entry_spot]), K, np.array([T0]), R_FREE, iv, is_call,
    )[0])
    if mid_at_entry <= 0.05:
        return None  # type: ignore[return-value]
    half_spread = mid_at_entry * spread_bps / 2.0 / 10_000.0
    entry_cost = mid_at_entry + half_spread + SLIPPAGE_TICK

    si = int(np.searchsorted(day_ts, entry_ts, side="right") - 1)
    si = max(0, si)
    # Slice: from entry+1 to entry + 15min, but cap at end-of-day buffer
    end_ts = min(entry_ts + TIME_STOP_S, expiry_ts - 60.0)
    ei = int(np.searchsorted(day_ts, end_ts, side="right"))
    if ei <= si + 1:
        return {
            "entry_ts": entry_ts, "exit_ts": entry_ts,
            "hold_seconds": 0.0,
            "exit_reason": "INSUFFICIENT_DATA",
            "pl_pct": -float(half_spread + SLIPPAGE_TICK) / max(entry_cost, 1e-6),
            "entry_premium": entry_cost,
        }
    ts_slc = day_ts[si + 1 : ei]
    px_slc = day_px[si + 1 : ei]
    T_arr = np.maximum((expiry_ts - ts_slc) / (365.25 * 24 * 3600), 1e-7)
    P_mid = bs_price_vec(px_slc, K, T_arr, R_FREE, iv, is_call)
    P_sell = np.maximum(P_mid - half_spread - SLIPPAGE_TICK, 0.0)
    pl = (P_sell - entry_cost) / max(entry_cost, 1e-6)

    # Exit logic — first index where any condition triggers.
    # Profit target
    pt_idx = np.argmax(pl >= PROFIT_TARGET)
    pt_hit = pl[pt_idx] >= PROFIT_TARGET if len(pl) else False
    # Stop loss
    sl_idx = np.argmax(pl <= STOP_LOSS)
    sl_hit = pl[sl_idx] <= STOP_LOSS if len(pl) else False
    # Trail: peak_pl[i] - pl[i] >= TRAIL_DROP once peak_pl[i] >= TRAIL_ARM
    peak = np.maximum.accumulate(pl)
    trail_cond = (peak >= TRAIL_ARM) & ((peak - pl) >= TRAIL_DROP)
    trail_idx = np.argmax(trail_cond)
    trail_hit = bool(trail_cond[trail_idx]) if len(pl) else False

    # Pick the earliest hit
    candidates = []
    if pt_hit: candidates.append((int(pt_idx), "TARGET"))
    if sl_hit: candidates.append((int(sl_idx), "STOP"))
    if trail_hit: candidates.append((int(trail_idx), "TRAIL"))
    if candidates:
        idx, reason = min(candidates, key=lambda x: x[0])
    else:
        idx, reason = len(pl) - 1, "TIME_STOP"

    return {
        "entry_ts": entry_ts,
        "exit_ts": float(ts_slc[idx]),
        "hold_seconds": float(ts_slc[idx] - entry_ts),
        "exit_reason": reason,
        "pl_pct": float(pl[idx]),
        "pl_dollars": float(pl[idx] * CASH_PER_TRADE),
        "entry_premium": float(entry_cost),
        "strike": K, "iv": iv, "spread_bps": spread_bps,
    }


# -----------------------------------------------------------------------------
# Top-level driver
# -----------------------------------------------------------------------------

def _debounce(sigs: pd.DataFrame) -> pd.DataFrame:
    if sigs.empty:
        return sigs
    sigs = sigs.sort_values("timestamp").reset_index(drop=True)
    keep = np.ones(len(sigs), dtype=bool)
    last_ts: dict = {}
    for i, r in enumerate(sigs.itertuples(index=False)):
        key = (r.date, r.direction)
        if key in last_ts and r.timestamp - last_ts[key] < TRADE_DEBOUNCE_S:
            keep[i] = False
            continue
        last_ts[key] = r.timestamp
    return sigs.loc[keep].reset_index(drop=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--thresholds", type=str, default=",".join(f"{t:.2f}" for t in THRESHOLD_GRID))
    ap.add_argument("--fade", action="store_true",
                    help="Trade OPPOSITE direction (buy PUT on UP signal, CALL on DOWN)")
    ap.add_argument("--max-dates", type=int, default=10000)
    args = ap.parse_args()
    thresholds = [float(x) for x in args.thresholds.split(",")]

    eodhd = load_eodhd()
    print(f"EODHD chain: {'loaded ' + str(len(eodhd)) + ' rows' if eodhd is not None else 'NONE'}", flush=True)

    pred_files = sorted(RESULT_DIR.glob("pred__*.parquet"))
    if not pred_files:
        print("No prediction files. Run train_xgb_wf.py first.")
        return

    # Load all signal-eligible candidates
    preds = {}
    for pf in pred_files:
        df = pd.read_parquet(pf)
        df["date"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)\
            .dt.tz_convert("America/New_York").dt.date
        df = _debounce(df.loc[df[THRESHOLD_FIELD] >= min(thresholds)].copy())
        preds[pf] = df

    dates = sorted({d for df in preds.values() for d in df["date"].unique()})
    print(f"unique trade dates: {len(dates)}", flush=True)
    dates = dates[: args.max_dates]

    trade_buckets = {pf: {tau: [] for tau in thresholds} for pf in pred_files}
    t0_total = time.time()
    for di, d in enumerate(dates):
        df_d = read_day(d)
        if df_d is None:
            continue
        day_df = filter_rth(df_d)
        day_ts = day_df["timestamp"].to_numpy(dtype=np.float64)
        day_px = day_df["price"].to_numpy(dtype=np.float64)
        for pf, full_signals in preds.items():
            d_signals = full_signals.loc[full_signals["date"] == d]
            for tau in thresholds:
                sigs = d_signals.loc[d_signals[THRESHOLD_FIELD] >= tau]
                if sigs.empty:
                    continue
                for row in sigs.itertuples(index=False):
                    if args.fade:
                        is_call = (row.direction == "DOWN")  # flip
                    else:
                        is_call = (row.direction == "UP")
                    chain = lookup_eodhd(eodhd, d, row.price, is_call)
                    if chain is None:
                        iv, K, spread_bps = 0.50, round(row.price), SPREAD_FALLBACK_BPS
                    else:
                        iv, K, spread_bps = chain["iv"], chain["K"], chain["spread_bps"]
                    trade = simulate_trade_fast(
                        row.timestamp, int(row.et_minute_of_day), row.price, is_call,
                        iv, K, spread_bps, day_ts, day_px,
                    )
                    if trade is None:
                        continue
                    trade["date"] = d.isoformat()
                    trade["fold"] = row.fold
                    trade["grid"] = row.grid
                    trade["threshold"] = tau
                    trade["trigger_family"] = row.trigger_family
                    trade["direction"] = row.direction
                    trade["traded_call"] = is_call
                    trade["p_continuation"] = float(row.p_continuation)
                    trade_buckets[pf][tau].append(trade)
        if (di + 1) % 10 == 0 or di == len(dates) - 1:
            elapsed = time.time() - t0_total
            rate = (di + 1) / max(elapsed, 1e-3)
            eta = (len(dates) - di - 1) / max(rate, 1e-6)
            print(f"  [{di+1:3d}/{len(dates)}] {d}  elapsed={elapsed:.0f}s  "
                  f"rate={rate:.1f} d/s  ETA={eta:.0f}s", flush=True)

    # Aggregate + save
    print("\n=== Backtest summary ===", flush=True)
    all_summary = []
    suffix = "_fade" if args.fade else ""
    for pf in pred_files:
        for tau in thresholds:
            td = pd.DataFrame(trade_buckets[pf][tau])
            parts = pf.stem.split("__")
            fold, grid = parts[1], parts[2]
            if td.empty:
                continue
            pl = td["pl_pct"].to_numpy()
            wr = float((pl > 0).mean())
            avg = float(pl.mean())
            pf_metric = pl[pl > 0].sum() / (abs(pl[pl < 0].sum()) + 1e-9)
            daily = td.groupby("date")["pl_dollars"].sum()
            sh = float(daily.mean() / (daily.std(ddof=0) or 1e-9) * np.sqrt(252))
            eq = (1 + td["pl_pct"]).cumprod()
            dd = float((eq / eq.cummax() - 1).min())
            row = dict(
                fold=fold, grid=grid, threshold=tau, fade=args.fade,
                trades=int(len(td)), win_rate=wr, avg_pl_pct=avg,
                med_pl_pct=float(np.median(pl)),
                profit_factor=float(pf_metric), sharpe_daily=sh, max_dd=dd,
                total_pl_dollars=float(td["pl_dollars"].sum()),
                avg_hold_s=float(td["hold_seconds"].mean()),
            )
            all_summary.append(row)
            outp = RESULT_DIR / f"bt{suffix}__{fold}__{grid}__tau{int(tau*100):02d}.parquet"
            td.to_parquet(outp, index=False)
            print(
                f"  {fold:>10s} {grid:<28s} τ={tau:.2f}  "
                f"n={row['trades']:>5}  WR={wr*100:5.1f}%  "
                f"avg={avg*100:+6.2f}%  PF={pf_metric:.2f}  "
                f"Sh={sh:+6.2f}  DD={dd*100:+6.1f}%  "
                f"${row['total_pl_dollars']:+,.0f}",
                flush=True,
            )

    summary = pd.DataFrame(all_summary)
    out_path = RESULT_DIR / f"bt_summary{suffix}.parquet"
    summary.to_parquet(out_path, index=False)
    print(f"\nSummary → {out_path}", flush=True)


if __name__ == "__main__":
    main()
