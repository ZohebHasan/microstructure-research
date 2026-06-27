"""Realistic 0DTE option backtest.

Consumes per-fold OOS predictions from `train_xgb_wf.py` and simulates
ATM 0DTE call/put trades with:

  - Real EODHD bid/ask + IV + delta when date ≥ 2023-10-03
  - Black–Scholes pricing with HV-from-stk_minute fallback otherwise
  - Intraday theta evolution (BS with shrinking T)
  - Spread cost: pay half-spread + 1¢ slippage on entry AND exit
  - Cascade exit: T1 +10 %, T2 +50 %, stop −25 %, trail −10pp from peak,
    time-stop = min(t + 15 min, 15:55 ET).

Position sizing: fixed $1 000 notional per trade (linear, no compounding).
Compounded equity curve reported separately.

Output:
  results/bt__{fold}__{grid}__tau{T:02d}.parquet (trade-level)
  results/bt_summary.parquet                       (per-fold/grid/tau metrics)
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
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
STK_MINUTE_PATH = REPO / "data" / "l2_minute_features.parquet"  # not stk_minute but used for HV fallback if needed

# Cost / exit knobs ----------------------------------------------------------

SLIPPAGE_TICK = 0.01            # 1¢ extra cost per side
SPREAD_FALLBACK_BPS = 100       # 1% spread when no EODHD data
R_FREE = 0.05                   # risk-free rate (5%)

T1_TGT, T1_FRAC = 0.10, 0.50
T2_TGT, T2_FRAC = 0.50, 0.50
STOP_LOSS = -0.25
TRAIL_FROM_PEAK = -0.10
TRAIL_ARM_AT = 0.30
TIME_STOP_S = 15 * 60
SESSION_CLOSE_ET_MIN = 25 * 60  # 16:25 — we close all positions by 15:55 ET = 385 min

CASH_PER_TRADE = 1_000.0        # $ cash deployed buying option premium

# Trade-level debounce: minimum seconds between consecutive entries in the
# same direction (multiple triggers can fire near-simultaneously; real
# execution would consolidate).
TRADE_DEBOUNCE_S = 60

# Thresholds on `p_continuation` directly (model's probability the
# candidate's direction continues). With 3-class softmax under a
# reversal-heavy base rate, `signal = p_cont - p_rev` is mostly
# negative; thresholding on signal alone gives near-zero trades.
# p_continuation ≥ 0.30..0.50 catches the top 5–35% of candidates
# depending on grid base rate.
THRESHOLD_GRID = (0.30, 0.35, 0.40, 0.45, 0.50, 0.55)
THRESHOLD_FIELD = "p_continuation"


# -----------------------------------------------------------------------------
# Option pricing
# -----------------------------------------------------------------------------

def bs_price(S: float, K: float, T: float, r: float, sigma: float,
             is_call: bool) -> float:
    """Black–Scholes price. T in years. Robust to T → 0."""
    if T <= 1e-8 or sigma <= 1e-6:
        intr = max(S - K, 0.0) if is_call else max(K - S, 0.0)
        return float(intr)
    sq = sigma * np.sqrt(T)
    d1 = (np.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    if is_call:
        return float(S * norm.cdf(d1) - K * np.exp(-r * T) * norm.cdf(d2))
    return float(K * np.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1))


def bs_delta(S: float, K: float, T: float, r: float, sigma: float,
             is_call: bool) -> float:
    if T <= 1e-8 or sigma <= 1e-6:
        if is_call:
            return 1.0 if S > K else 0.0
        return -1.0 if S < K else 0.0
    sq = sigma * np.sqrt(T)
    d1 = (np.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    return float(norm.cdf(d1) if is_call else -norm.cdf(-d1))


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
    """Return {iv, mid, spread_bps, delta} for ATM 0DTE on `date`.

    Picks the row with the smallest |call_strike − spot| (or put_strike).
    If no row for that date → returns None.
    """
    if eodhd is None:
        return None
    sub = eodhd.loc[eodhd["date"] == date]
    if sub.empty:
        return None
    K_col = "call_strike" if is_call else "put_strike"
    sub = sub.assign(_d=np.abs(sub[K_col].astype(float) - spot))
    row = sub.sort_values("_d").iloc[0]
    if is_call:
        bid, ask, iv, delta = (
            float(row["call_bid"]), float(row["call_ask"]),
            float(row["call_iv"]), float(row["call_delta"]),
        )
        K = float(row["call_strike"])
    else:
        bid, ask, iv, delta = (
            float(row["put_bid"]), float(row["put_ask"]),
            float(row["put_iv"]), float(row["put_delta"]),
        )
        K = float(row["put_strike"])
    mid = 0.5 * (bid + ask)
    spread_bps = (ask - bid) / max(mid, 0.01) * 10_000
    return {
        "iv": iv, "mid": mid, "spread_bps": float(spread_bps),
        "delta": delta, "strike": K, "bid": bid, "ask": ask,
    }


# -----------------------------------------------------------------------------
# Per-trade simulator
# -----------------------------------------------------------------------------

def simulate_trade(
    entry_ts: float, entry_et_min: int, entry_spot: float,
    direction: str, day_df: pd.DataFrame,
    iv: float, K: float, spread_bps: float, mid_at_entry: float,
    side_is_call: bool,
) -> dict:
    """Walk forward through day_df from entry_ts, applying cascade exit.

    Returns a dict with entry/exit prices, PnL %, hold duration, exit reason.
    """
    # 0DTE means expiry today at 16:00 ET. Build T(t) = (16:00 − now)/year.
    seconds_to_close = max((390 - entry_et_min) * 60.0, 60.0)
    expiry_ts = entry_ts + seconds_to_close

    # Entry cost: pay half-spread + 1¢ slippage on top of mid (per share).
    half_spread = mid_at_entry * spread_bps / 2.0 / 10_000.0
    entry_cost = mid_at_entry + half_spread + SLIPPAGE_TICK

    # Sizing: deploy a fixed $CASH_PER_TRADE of premium. Contracts is
    # only used internally for the fractional-fill T1 accounting; the
    # dollar PnL = pl_pct × CASH_PER_TRADE.
    contracts = max(CASH_PER_TRADE / (entry_cost * 100.0), 0.01)

    # Walk forward through the day's price tape.
    ts = day_df["timestamp"].to_numpy(dtype=np.float64)
    px = day_df["price"].to_numpy(dtype=np.float64)
    si = int(np.searchsorted(ts, entry_ts, side="right") - 1)
    si = max(0, si)
    end_ts = entry_ts + TIME_STOP_S
    # Don't hold past 15:55 ET → that's et_min = 385.
    eod_seconds = (385 - entry_et_min) * 60.0
    end_ts = min(end_ts, entry_ts + max(eod_seconds, 60.0))

    peak_pl = 0.0
    t1_done = False
    realized_pl = 0.0
    contracts_left = contracts
    exit_reason = "TIME_STOP"
    exit_ts = end_ts
    exit_pl_pct = 0.0

    for j in range(si + 1, len(ts)):
        if ts[j] > end_ts:
            # Mark to market at end-of-window (time-stop)
            S_now = float(px[j - 1])
            T_now = max((expiry_ts - ts[j - 1]) / (365.25 * 24 * 3600), 1e-7)
            P_mid = bs_price(S_now, K, T_now, R_FREE, iv, side_is_call)
            P_exit = max(P_mid - mid_at_entry * spread_bps / 2.0 / 10_000.0 - SLIPPAGE_TICK, 0.0)
            pl = (P_exit - entry_cost) / max(entry_cost, 1e-6)
            realized_pl += pl * (contracts_left / contracts)
            exit_reason = "TIME_STOP"
            exit_ts = ts[j - 1]
            exit_pl_pct = realized_pl
            break

        S_now = float(px[j])
        T_now = max((expiry_ts - ts[j]) / (365.25 * 24 * 3600), 1e-7)
        P_mid = bs_price(S_now, K, T_now, R_FREE, iv, side_is_call)
        # Mark exit price as if we'd hit ask (selling): pay half-spread + slip
        P_sell = max(P_mid - mid_at_entry * spread_bps / 2.0 / 10_000.0 - SLIPPAGE_TICK, 0.0)
        pl = (P_sell - entry_cost) / max(entry_cost, 1e-6)
        peak_pl = max(peak_pl, pl)

        # T1 hit?
        if not t1_done and pl >= T1_TGT:
            realized_pl += pl * T1_FRAC
            contracts_left *= (1 - T1_FRAC)
            t1_done = True
        # T2 hit?
        if pl >= T2_TGT and contracts_left > 0:
            realized_pl += pl * (contracts_left / contracts)
            contracts_left = 0.0
            exit_reason = "T2"
            exit_ts = ts[j]
            exit_pl_pct = realized_pl
            break
        # Stop loss?
        if pl <= STOP_LOSS and contracts_left > 0:
            realized_pl += pl * (contracts_left / contracts)
            contracts_left = 0.0
            exit_reason = "STOP"
            exit_ts = ts[j]
            exit_pl_pct = realized_pl
            break
        # Trail (once peak ≥ TRAIL_ARM_AT)
        if peak_pl >= TRAIL_ARM_AT and pl <= peak_pl + TRAIL_FROM_PEAK and contracts_left > 0:
            realized_pl += pl * (contracts_left / contracts)
            contracts_left = 0.0
            exit_reason = "TRAIL"
            exit_ts = ts[j]
            exit_pl_pct = realized_pl
            break
    else:
        # End of day_df reached without hitting any barrier → forced close
        if contracts_left > 0:
            S_now = float(px[-1])
            T_now = max((entry_ts + seconds_to_close - ts[-1]) / (365.25 * 24 * 3600), 1e-7)
            P_mid = bs_price(S_now, K, T_now, R_FREE, iv, side_is_call)
            P_sell = max(P_mid - mid_at_entry * spread_bps / 2.0 / 10_000.0 - SLIPPAGE_TICK, 0.0)
            pl = (P_sell - entry_cost) / max(entry_cost, 1e-6)
            realized_pl += pl * (contracts_left / contracts)
            exit_reason = "EOD"
            exit_ts = ts[-1]
            exit_pl_pct = realized_pl

    return {
        "entry_ts": entry_ts, "exit_ts": exit_ts,
        "hold_seconds": float(exit_ts - entry_ts),
        "exit_reason": exit_reason,
        "pl_pct": float(exit_pl_pct),
        "pl_dollars": float(exit_pl_pct * CASH_PER_TRADE),
        "entry_premium": float(entry_cost),
        "strike": K,
        "iv": iv,
        "spread_bps": spread_bps,
    }


# -----------------------------------------------------------------------------
# Per-prediction-file driver
# -----------------------------------------------------------------------------

def _add_date_column(signals: pd.DataFrame) -> pd.DataFrame:
    signals = signals.copy()
    signals["date"] = pd.to_datetime(signals["timestamp"], unit="s", utc=True)\
        .dt.tz_convert("America/New_York").dt.date
    return signals


def _debounce_signals(signals: pd.DataFrame) -> pd.DataFrame:
    """Drop signals < TRADE_DEBOUNCE_S apart in the same (date, direction)."""
    if signals.empty:
        return signals
    signals = signals.sort_values("timestamp").reset_index(drop=True)
    keep_mask = np.ones(len(signals), dtype=bool)
    last_ts: dict = {}
    for i, row in enumerate(signals.itertuples(index=False)):
        key = (row.date, row.direction)
        if key in last_ts and row.timestamp - last_ts[key] < TRADE_DEBOUNCE_S:
            keep_mask[i] = False
            continue
        last_ts[key] = row.timestamp
    return signals.loc[keep_mask].reset_index(drop=True)


def backtest_predictions(
    pred_path: Path, threshold: float, eodhd: pd.DataFrame,
    day_df_provider=None,
) -> pd.DataFrame:
    """Backtest one fold × grid prediction file at one threshold.

    `day_df_provider(d)` returns the RTH-filtered day DataFrame. When
    provided by the caller (the main loop), a single in-memory day is
    shared across all (grid × tau) combinations — keeps memory bounded.
    """
    pred = pd.read_parquet(pred_path)
    signals = pred.loc[pred[THRESHOLD_FIELD] >= threshold].copy()
    if signals.empty:
        return pd.DataFrame()
    signals = _add_date_column(signals)
    signals = _debounce_signals(signals)

    trades = []
    cur_date = None
    day_df = None
    for row in signals.itertuples(index=False):
        d = row.date
        if d != cur_date:
            cur_date = d
            day_df = day_df_provider(d) if day_df_provider else None
            if day_df is None:
                df = read_day(d, columns=["timestamp", "price"])  # prune for S3 speed
                day_df = filter_rth(df) if df is not None else None
        if day_df is None:
            continue

        is_call = (row.direction == "UP")
        # IV / strike / spread from EODHD if available; else BS+HV fallback.
        chain = lookup_eodhd(eodhd, d, row.price, is_call)
        if chain is None:
            # BS fallback: use a TSLA-typical IV when chain absent.
            iv = 0.50
            K = round(row.price)  # ATM strike, $1 increments
            spread_bps = SPREAD_FALLBACK_BPS
        else:
            iv = chain["iv"]
            K = chain["strike"]
            spread_bps = chain["spread_bps"]

        # Compute entry mid via BS at the entry spot — this keeps entry and
        # exit pricing on the same scale. The EODHD chain mid is at the
        # snapshot spot, which differs from entry-time spot; using it as
        # entry cost produced phantom PnL on the first tick.
        seconds_to_close = max((390 - row.et_minute_of_day) * 60.0, 60.0)
        T0 = seconds_to_close / (365.25 * 24 * 3600)
        mid = bs_price(row.price, K, T0, R_FREE, iv, is_call)
        # IV sanity clip: TSLA 0DTE IVs above 2.0 are usually chain-stale
        # garbage; cap to avoid blow-ups.
        if iv > 2.0:
            iv = min(iv, 2.0)

        if mid <= 0.05:  # absurdly cheap → skip
            continue

        trade = simulate_trade(
            entry_ts=row.timestamp, entry_et_min=int(row.et_minute_of_day),
            entry_spot=row.price, direction=row.direction,
            day_df=day_df, iv=iv, K=K, spread_bps=spread_bps,
            mid_at_entry=mid, side_is_call=is_call,
        )
        trade["date"] = d.isoformat()
        trade["fold"] = row.fold
        trade["grid"] = row.grid
        trade["threshold"] = threshold
        trade["trigger_family"] = row.trigger_family
        trade["direction"] = row.direction
        trade["p_continuation"] = float(row.p_continuation)
        trade["signal"] = float(row.signal)
        trades.append(trade)

    return pd.DataFrame(trades)


def metrics_for_trades(td: pd.DataFrame) -> dict:
    if td.empty:
        return {"trades": 0}
    pl = td["pl_pct"].to_numpy()
    pf = pl[pl > 0].sum() / abs(pl[pl < 0].sum() or 1e-9)
    daily = td.groupby("date")["pl_dollars"].sum()
    sharpe = daily.mean() / (daily.std(ddof=0) or 1e-9) * np.sqrt(252)
    eq = (1 + td["pl_pct"]).cumprod()
    dd = (eq / eq.cummax() - 1).min()
    return {
        "trades": int(len(td)),
        "win_rate": float((pl > 0).mean()),
        "avg_pl_pct": float(pl.mean()),
        "med_pl_pct": float(np.median(pl)),
        "total_pl_dollars": float(td["pl_dollars"].sum()),
        "profit_factor": float(pf),
        "sharpe_daily": float(sharpe),
        "max_dd": float(dd),
        "avg_hold_s": float(td["hold_seconds"].mean()),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--thresholds", type=str, default=",".join(
        f"{t:.2f}" for t in THRESHOLD_GRID
    ))
    args = ap.parse_args()
    thresholds = [float(x) for x in args.thresholds.split(",")]

    eodhd = load_eodhd()
    if eodhd is None:
        print("⚠ No EODHD chain — all trades use BS+HV fallback.")
    else:
        print(f"EODHD chain loaded: {len(eodhd):,} rows  "
              f"{eodhd.date.min()} → {eodhd.date.max()}")

    pred_files = sorted(RESULT_DIR.glob("pred__*.parquet"))
    if not pred_files:
        print(f"No pred__*.parquet in {RESULT_DIR}. Run train_xgb_wf.py first.")
        return

    # PER-DATE OUTER LOOP — keeps at most one day_df in RAM at any time.
    # All (pred_file × tau) backtests reuse the same in-memory day for
    # their per-day slice of signals. Cuts I/O 24× vs the naive nested-
    # loop version and bounds RAM to one parquet (~100MB).
    preds: dict = {}
    for pf in pred_files:
        df = pd.read_parquet(pf)
        df = _add_date_column(df)
        df = _debounce_signals(df)
        preds[pf] = df

    # Union of all dates across all signal files at all thresholds.
    dates = set()
    for pf, df in preds.items():
        for tau in thresholds:
            sub = df.loc[df[THRESHOLD_FIELD] >= tau]
            dates.update(sub["date"].unique())
    dates = sorted(dates)
    print(f"  unique trade dates across all (file × tau): {len(dates)}")

    trade_buckets: dict = {pf: {tau: [] for tau in thresholds} for pf in pred_files}
    for di, d in enumerate(dates):
        df_d = read_day(d, columns=["timestamp", "price"])  # prune for S3 speed
        if df_d is None:
            continue
        day_df = filter_rth(df_d)
        for pf, full_signals in preds.items():
            d_signals = full_signals.loc[full_signals["date"] == d]
            for tau in thresholds:
                sigs = d_signals.loc[d_signals[THRESHOLD_FIELD] >= tau]
                if sigs.empty:
                    continue
                for row in sigs.itertuples(index=False):
                    is_call = (row.direction == "UP")
                    chain = lookup_eodhd(eodhd, d, row.price, is_call)
                    if chain is None:
                        iv = 0.50
                        K = round(row.price)
                        spread_bps = SPREAD_FALLBACK_BPS
                    else:
                        iv = min(chain["iv"], 2.0)
                        K = chain["strike"]
                        spread_bps = chain["spread_bps"]
                    seconds_to_close = max((390 - row.et_minute_of_day) * 60.0, 60.0)
                    T0 = seconds_to_close / (365.25 * 24 * 3600)
                    mid = bs_price(row.price, K, T0, R_FREE, iv, is_call)
                    if mid <= 0.05:
                        continue
                    trade = simulate_trade(
                        entry_ts=row.timestamp, entry_et_min=int(row.et_minute_of_day),
                        entry_spot=row.price, direction=row.direction,
                        day_df=day_df, iv=iv, K=K, spread_bps=spread_bps,
                        mid_at_entry=mid, side_is_call=is_call,
                    )
                    trade["date"] = d.isoformat()
                    trade["fold"] = row.fold
                    trade["grid"] = row.grid
                    trade["threshold"] = tau
                    trade["trigger_family"] = row.trigger_family
                    trade["direction"] = row.direction
                    trade["p_continuation"] = float(row.p_continuation)
                    trade["signal"] = float(row.signal)
                    trade_buckets[pf][tau].append(trade)
        # Release day memory
        del df_d, day_df
        if (di + 1) % 5 == 0:
            print(f"  date {di+1}/{len(dates)}  {d}")

    all_summary = []
    for pf in pred_files:
        for tau in thresholds:
            td = pd.DataFrame(trade_buckets[pf][tau])
            m = metrics_for_trades(td)
            parts = pf.stem.split("__")
            fold = parts[1]; grid = parts[2]
            m.update(fold=fold, grid=grid, threshold=tau)
            all_summary.append(m)
            print(f"  {fold}  {grid}  τ={tau:.2f}  "
                  f"n={m['trades']:>5}  WR={m.get('win_rate',0)*100:5.1f}%  "
                  f"avg={m.get('avg_pl_pct',0)*100:+.2f}%  "
                  f"PF={m.get('profit_factor',0):.2f}  "
                  f"Sharpe={m.get('sharpe_daily',0):+.2f}  "
                  f"DD={m.get('max_dd',0)*100:+.1f}%")
            if not td.empty:
                outp = RESULT_DIR / f"bt__{fold}__{grid}__tau{int(tau*100):02d}.parquet"
                td.to_parquet(outp, index=False)

    summary = pd.DataFrame(all_summary)
    summary.to_parquet(RESULT_DIR / "bt_summary.parquet", index=False)
    print(f"\nSummary → {RESULT_DIR / 'bt_summary.parquet'}")


if __name__ == "__main__":
    main()
