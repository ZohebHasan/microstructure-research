"""m013 v2 preprocessing — Databento mbp-10 → 16-feature, 1000-event sequences.

Same two-stage design as v1 (per-day cache + fold assembly), but the v2 output
shape is (N, 1000, 16) per sample, and sampling is at every ~100 events
instead of every 30 s of wall clock — gives ~4× more training samples per day
and richer features per event.

Stage 1 (per-day cache):
  raw parquet → ~2500 samples × (1000, 16) → cached .npz at
  ~/data/preprocessed/m013_v2/per_day/YYYY-MM-DD.npz

Stage 2 (fold assembly):
  concat per-day files per fold-config → ~/data/preprocessed/m013_v2/foldN_{split}.npz

The 16-feature event schema is the IBKR-recoverable subset documented in
`ibkr_adapter.py`. All derived features (mid_velocity, cumulative signed
size, depth imbalances at multiple levels, spread bps) use information
the IBKR live stream can produce.

Per-sample memory: 1000 × 16 × 4 bytes = 64 KB. ~2500 samples/day → 160 MB/day
uncompressed, ~20 MB/day compressed in .npz.

Estimated total disk for v2 cache: 931 days × 20 MB ≈ 18 GB.

Usage:
  # Stage 1: per-day cache (parallel)
  python preprocess.py --stage per_day \\
                       --raw-dir ~/data2/raw_l2/tsla/mbp-10 \\
                       --per-day-dir ~/data/preprocessed/m013_v2/per_day \\
                       --workers 6

  # Stage 2: fold assembly
  python preprocess.py --stage assemble \\
                       --per-day-dir ~/data/preprocessed/m013_v2/per_day \\
                       --out-dir ~/data/preprocessed/m013_v2 \\
                       --fold-config configs/folds.json
"""
from __future__ import annotations

import argparse
import gc
import json
import logging
import multiprocessing as mp
import sys
import time
from datetime import time as dtime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from project003.models.series_01.m013.ibkr_adapter import (  # noqa: E402
    NUM_FEATURES,
    OP_INSERT, OP_UPDATE, OP_DELETE, OP_TRADE,
    SIDE_ASK, SIDE_BID, SIDE_NA,
    AGG_BUY, AGG_SELL, AGG_NA,
    TRADE_DEPTH_SENTINEL,
    MID_VELOCITY_LAG, CUM_SIGNED_LAG,
)

log = logging.getLogger("m013.preprocess")

# Session sampling window
SAMPLE_START_ET = dtime(10, 0)
SAMPLE_END_ET   = dtime(15, 30)
WINDOW_EVENTS = 500           # v2: 2.5× longer than v1; tuned to fit batch 32 in 12 GB VRAM
SAMPLE_EVERY_N_EVENTS = 1000  # ~2300 samples/day × 931 days = ~2.1M total (~3.5× v1)
HORIZON_5S_NS   =   5 * 1_000_000_000
HORIZON_30S_NS  =  30 * 1_000_000_000
HORIZON_2MIN_NS = 120 * 1_000_000_000
HORIZON_10MIN_NS= 600 * 1_000_000_000

# read only the columns we need (top 10 levels for v2 richer feature set)
_PARQUET_COLS = [
    'ts_event', 'action', 'side', 'depth', 'price', 'size',
    'bid_px_00', 'ask_px_00',
] + [f'bid_sz_{i:02d}' for i in range(10)] + [f'ask_sz_{i:02d}' for i in range(10)]


def _zscore_safe(arr: np.ndarray) -> np.ndarray:
    """NaN/Inf-safe z-score that always returns finite float32."""
    a = arr.astype(np.float32, copy=False)
    if np.isfinite(a).any():
        m = float(np.nanmean(a))
        s = max(float(np.nanstd(a)), 1e-6)
    else:
        m, s = 0.0, 1.0
    out = (a - m) / s
    return np.nan_to_num(out, nan=0.0, posinf=10.0, neginf=-10.0).astype(np.float32)


def _vectorized_events_to_X(
    ts_ns: np.ndarray,
    actions: np.ndarray,
    sides: np.ndarray,
    depths: np.ndarray,
    prices: np.ndarray,
    sizes: np.ndarray,
    bid_px: np.ndarray,
    ask_px: np.ndarray,
    bid_sz_per_level: list[np.ndarray],  # len 10
    ask_sz_per_level: list[np.ndarray],  # len 10
) -> tuple[np.ndarray, np.ndarray]:
    """Build the v2 16-column normalized X plus a valid-mask.

    Returns (X[N,16] float32, valid_mask[N] bool).
    """
    n = len(ts_ns)

    # ── op_id ─────────────────────────────────────────────────
    a = actions.astype('U1') if actions.dtype.kind in ('O', 'U', 'S') else actions.astype('U1')
    op_id = np.full(n, -1, dtype=np.int8)
    op_id[a == 'A'] = OP_INSERT
    op_id[a == 'M'] = OP_UPDATE
    op_id[a == 'C'] = OP_DELETE
    op_id[a == 'T'] = OP_TRADE
    op_id[a == 'F'] = OP_TRADE
    op_id[a == 'R'] = OP_DELETE
    valid = op_id >= 0

    # ── side_id ───────────────────────────────────────────────
    s = sides.astype('U1') if sides.dtype.kind in ('O', 'U', 'S') else sides.astype('U1')
    side_id = np.full(n, SIDE_NA, dtype=np.int8)
    side_id[s == 'B'] = SIDE_BID
    side_id[s == 'A'] = SIDE_ASK

    # ── depth: trades use sentinel ────────────────────────────
    depth_out = depths.astype(np.int8, copy=True)
    is_trade = op_id == OP_TRADE
    depth_out[is_trade] = TRADE_DEPTH_SENTINEL

    # ── aggressor inference for trades ────────────────────────
    aggr = np.full(n, AGG_NA, dtype=np.int8)
    valid_quote = (bid_px > 0) & (ask_px > 0)
    mid = np.where(valid_quote, (bid_px + ask_px) * 0.5, prices.astype(np.float64))

    buy_mask = is_trade & valid_quote & (prices >= ask_px)
    sell_mask = is_trade & valid_quote & (prices <= bid_px)
    # at-mid trades (between bid and ask): use lee-ready quote rule (above mid = buy, below = sell)
    between = is_trade & valid_quote & ~(buy_mask | sell_mask)
    buy_mid = between & (prices > mid)
    sell_mid = between & (prices < mid)
    aggr[buy_mask | buy_mid] = AGG_BUY
    aggr[sell_mask | sell_mid] = AGG_SELL

    # ── continuous features ───────────────────────────────────
    prices_f = prices.astype(np.float32)
    bid_px_f = bid_px.astype(np.float32)
    ask_px_f = ask_px.astype(np.float32)
    mid_f = mid.astype(np.float32)
    sizes_f = sizes.astype(np.float32)

    # cumulative top-5 and top-10 depth per side
    top5_bid = bid_sz_per_level[0].astype(np.float32, copy=True)
    top5_ask = ask_sz_per_level[0].astype(np.float32, copy=True)
    for i in range(1, 5):
        top5_bid += bid_sz_per_level[i].astype(np.float32, copy=False)
        top5_ask += ask_sz_per_level[i].astype(np.float32, copy=False)
    top10_bid = top5_bid.copy()
    top10_ask = top5_ask.copy()
    for i in range(5, 10):
        top10_bid += bid_sz_per_level[i].astype(np.float32, copy=False)
        top10_ask += ask_sz_per_level[i].astype(np.float32, copy=False)

    # price relative to mid
    price_rel = prices_f - mid_f
    price_rel_z = _zscore_safe(price_rel)

    # log-size
    log_size_z = _zscore_safe(np.log1p(np.maximum(sizes_f, 0.0)))

    # log-dt-ms
    dt_ms = np.zeros(n, dtype=np.float32)
    dt_ms[1:] = (ts_ns[1:] - ts_ns[:-1]).astype(np.float32) / 1e6
    np.maximum(dt_ms, 0.0, out=dt_ms)
    log_dt_z = _zscore_safe(np.log1p(dt_ms))

    # cumulative depth z-scores
    top5_b_z = _zscore_safe(top5_bid)
    top5_a_z = _zscore_safe(top5_ask)
    top10_b_z = _zscore_safe(top10_bid)
    top10_a_z = _zscore_safe(top10_ask)

    # depth imbalance (no normalization needed — already in [-1, +1])
    eps = 1e-6
    depth_imb_top5 = ((top5_bid - top5_ask) / np.maximum(top5_bid + top5_ask, eps)).astype(np.float32)
    depth_imb_top10 = ((top10_bid - top10_ask) / np.maximum(top10_bid + top10_ask, eps)).astype(np.float32)

    # spread in bps
    spread_abs = ask_px_f - bid_px_f
    spread_bps_raw = np.where(mid_f > 0, spread_abs / mid_f * 10000.0, 0.0).astype(np.float32)
    spread_bps_z = _zscore_safe(spread_bps_raw)

    # mid velocity = mid - mid(lag events ago), normalized by mid
    mid_lag = np.empty_like(mid_f)
    mid_lag[:MID_VELOCITY_LAG] = mid_f[:MID_VELOCITY_LAG]
    mid_lag[MID_VELOCITY_LAG:] = mid_f[:-MID_VELOCITY_LAG]
    mid_vel_raw = np.where(mid_f > 0, (mid_f - mid_lag) / mid_f, 0.0).astype(np.float32)
    mid_velocity_z = _zscore_safe(mid_vel_raw)

    # cumulative signed size over rolling CUM_SIGNED_LAG window
    # signed by side: +size if bid-side insert/update, -size if ask-side
    # (delete events: -size of magnitude shrinkage, but we approximate as 0 for now since depth doesn't carry pre/post delta cleanly)
    signed_size = np.zeros(n, dtype=np.float32)
    bid_mask = (side_id == SIDE_BID) & ((op_id == OP_INSERT) | (op_id == OP_UPDATE))
    ask_mask = (side_id == SIDE_ASK) & ((op_id == OP_INSERT) | (op_id == OP_UPDATE))
    signed_size[bid_mask] = sizes_f[bid_mask]
    signed_size[ask_mask] = -sizes_f[ask_mask]
    # add trade aggressor contribution
    trade_buy = is_trade & (aggr == AGG_BUY)
    trade_sell = is_trade & (aggr == AGG_SELL)
    signed_size[trade_buy] += sizes_f[trade_buy]
    signed_size[trade_sell] -= sizes_f[trade_sell]
    # rolling sum over CUM_SIGNED_LAG events
    csum = np.cumsum(signed_size, dtype=np.float64)
    csum_lag = np.empty_like(csum)
    csum_lag[:CUM_SIGNED_LAG] = 0.0
    csum_lag[CUM_SIGNED_LAG:] = csum[:-CUM_SIGNED_LAG]
    rolling_signed = (csum - csum_lag).astype(np.float32)
    cum_signed_z = _zscore_safe(rolling_signed)

    # ── assemble (n, 16) float32 ──────────────────────────────
    X = np.empty((n, NUM_FEATURES), dtype=np.float32)
    X[:, 0] = op_id.astype(np.float32)
    X[:, 1] = side_id.astype(np.float32)
    X[:, 2] = depth_out.astype(np.float32)
    X[:, 3] = aggr.astype(np.float32)
    X[:, 4] = price_rel_z
    X[:, 5] = log_size_z
    X[:, 6] = log_dt_z
    X[:, 7] = top5_b_z
    X[:, 8] = top5_a_z
    X[:, 9] = top10_b_z
    X[:, 10] = top10_a_z
    X[:, 11] = depth_imb_top5
    X[:, 12] = depth_imb_top10
    X[:, 13] = spread_bps_z
    X[:, 14] = mid_velocity_z
    X[:, 15] = cum_signed_z

    np.nan_to_num(X, nan=0.0, posinf=10.0, neginf=-10.0, copy=False)
    return X, valid


def preprocess_day(parquet_path: Path) -> tuple[np.ndarray, dict[str, np.ndarray], np.ndarray]:
    """Preprocess one day's mbp-10 parquet.

    Returns:
        X        (N, WINDOW_EVENTS, NUM_FEATURES) float32
        labels   dict of horizon name → (N,) int8 (5s, 30s, 2min, 10min, trade_aggr_30s)
        decision_ts (N,) int64
    """
    log.info("loading %s", parquet_path.name)
    table = pq.read_table(parquet_path, columns=_PARQUET_COLS)
    if table.num_rows == 0:
        log.warning("empty parquet: %s", parquet_path.name)
        return _empty_outputs()

    ts_ns = table['ts_event'].to_numpy(zero_copy_only=False).astype('datetime64[ns]').view('int64').copy()
    actions = table['action'].to_numpy(zero_copy_only=False)
    sides = table['side'].to_numpy(zero_copy_only=False)
    depths = np.asarray(table['depth'].to_numpy(zero_copy_only=False))
    prices = np.asarray(table['price'].to_numpy(zero_copy_only=False)).astype(np.float32)
    sizes = np.asarray(table['size'].to_numpy(zero_copy_only=False)).astype(np.float32)
    bid_px = np.asarray(table['bid_px_00'].to_numpy(zero_copy_only=False)).astype(np.float32)
    ask_px = np.asarray(table['ask_px_00'].to_numpy(zero_copy_only=False)).astype(np.float32)
    bid_sz_per_level = [np.asarray(table[f'bid_sz_{i:02d}'].to_numpy(zero_copy_only=False)).astype(np.float32) for i in range(10)]
    ask_sz_per_level = [np.asarray(table[f'ask_sz_{i:02d}'].to_numpy(zero_copy_only=False)).astype(np.float32) for i in range(10)]
    del table
    gc.collect()

    # ensure sorted
    order = np.argsort(ts_ns, kind='stable')
    if not np.array_equal(order, np.arange(len(ts_ns))):
        ts_ns = ts_ns[order]
        actions = actions[order]
        sides = sides[order]
        depths = depths[order]
        prices = prices[order]
        sizes = sizes[order]
        bid_px = bid_px[order]
        ask_px = ask_px[order]
        bid_sz_per_level = [a[order] for a in bid_sz_per_level]
        ask_sz_per_level = [a[order] for a in ask_sz_per_level]
    del order

    # ── vectorized features ──────────────────────────────────
    X_full, valid = _vectorized_events_to_X(
        ts_ns, actions, sides, depths, prices, sizes,
        bid_px, ask_px, bid_sz_per_level, ask_sz_per_level,
    )
    if valid.sum() < WINDOW_EVENTS:
        log.warning("day has < %d valid events: %s (n=%d)", WINDOW_EVENTS, parquet_path.name, int(valid.sum()))
        return _empty_outputs()

    if not valid.all():
        X_full = X_full[valid]
        ts_ns = ts_ns[valid]
        bid_px = bid_px[valid]
        ask_px = ask_px[valid]
        prices = prices[valid]
        # need aggr too — recompute via classify_aggressor in trade-only subset
        # we only need trade_aggr for label generation; for now skip the next-trade-aggr target
        # and add it back once we have a clean way to derive it from X_full[..., 3]
    aggr_col = X_full[:, 3].astype(np.int8)  # column 3 in X is aggressor_id

    # mid series
    valid_q = (bid_px > 0) & (ask_px > 0)
    mids = np.where(valid_q, (bid_px + ask_px) * 0.5, prices).astype(np.float32)

    # ── session window for decision points ───────────────────
    date = pd.Timestamp(ts_ns[0], unit='ns', tz='UTC').tz_convert('US/Eastern').normalize()
    eastern = pd.Timestamp(date.date()).tz_localize('US/Eastern')
    session_start_ns = int(eastern.replace(hour=SAMPLE_START_ET.hour, minute=SAMPLE_START_ET.minute).value)
    session_end_ns = int(eastern.replace(hour=SAMPLE_END_ET.hour, minute=SAMPLE_END_ET.minute).value)

    # find event indices in the session window
    in_session = (ts_ns >= session_start_ns) & (ts_ns <= session_end_ns)
    in_session_idx = np.nonzero(in_session)[0]
    if len(in_session_idx) == 0:
        return _empty_outputs()

    # build decision points: every Nth event in the session
    dec_event_idxs = in_session_idx[::SAMPLE_EVERY_N_EVENTS]

    samples_X = []
    label_buckets = {'5s': [], '30s': [], '2min': [], '10min': [], 'trade_aggr_30s': []}
    samples_ts = []

    for idx in dec_event_idxs:
        if idx < WINDOW_EVENTS - 1:
            continue
        window = X_full[idx - WINDOW_EVENTS + 1 : idx + 1]
        if window.shape[0] != WINDOW_EVENTS:
            continue
        mid_at = mids[idx]
        if mid_at <= 0:
            continue
        d_ts = ts_ns[idx]

        # forward labels at multiple horizons
        labels_ok = True
        labels_this = {}
        for name, horizon_ns in [('5s', HORIZON_5S_NS), ('30s', HORIZON_30S_NS),
                                  ('2min', HORIZON_2MIN_NS), ('10min', HORIZON_10MIN_NS)]:
            t_target = d_ts + horizon_ns
            fwd_idx = np.searchsorted(ts_ns, t_target, side='right') - 1
            if fwd_idx < 0 or fwd_idx >= len(mids):
                labels_ok = False
                break
            mid_fwd = mids[fwd_idx]
            if mid_fwd <= 0:
                labels_ok = False
                break
            labels_this[name] = 1 if mid_fwd > mid_at else 0

        if not labels_ok:
            continue

        # next-trade-aggressor over next 30s window: fraction of buy-trades
        t_30s_end = d_ts + HORIZON_30S_NS
        wnd_end_idx = np.searchsorted(ts_ns, t_30s_end, side='right')
        # trades within (idx, wnd_end_idx)
        if wnd_end_idx > idx + 1:
            agg_window = aggr_col[idx + 1 : wnd_end_idx]
            trades_in_window = (agg_window != AGG_NA)
            if trades_in_window.sum() >= 1:
                buy_ratio = float((agg_window[trades_in_window] == AGG_BUY).mean())
                labels_this['trade_aggr_30s'] = 1 if buy_ratio > 0.5 else 0
            else:
                labels_this['trade_aggr_30s'] = -1  # unknown
        else:
            labels_this['trade_aggr_30s'] = -1

        samples_X.append(window)
        for k in ['5s', '30s', '2min', '10min', 'trade_aggr_30s']:
            label_buckets[k].append(labels_this[k])
        samples_ts.append(d_ts)

    del X_full, ts_ns, prices, sizes, bid_px, ask_px, bid_sz_per_level, ask_sz_per_level, mids, valid
    gc.collect()

    if not samples_X:
        log.warning("no valid samples produced for %s", parquet_path.name)
        return _empty_outputs()

    X = np.stack(samples_X)
    labels = {k: np.array(v, dtype=np.int8) for k, v in label_buckets.items()}
    t = np.array(samples_ts, dtype=np.int64)
    log.info("  %s: %d samples  up%% — 5s=%.1f 30s=%.1f 2m=%.1f 10m=%.1f",
             parquet_path.name, len(X),
             100 * labels['5s'].mean(), 100 * labels['30s'].mean(),
             100 * labels['2min'].mean(), 100 * labels['10min'].mean())
    return X, labels, t


def _empty_outputs():
    empty_X = np.zeros((0, WINDOW_EVENTS, NUM_FEATURES), dtype=np.float32)
    empty_labels = {k: np.zeros(0, dtype=np.int8) for k in ['5s', '30s', '2min', '10min', 'trade_aggr_30s']}
    empty_ts = np.zeros(0, dtype=np.int64)
    return empty_X, empty_labels, empty_ts


# ── Stage 1: per-day caching ────────────────────────────────────────────

def _process_one_day_to_cache(args):
    parquet_path, per_day_dir = args
    date_str = parquet_path.stem.replace('tsla_l2_raw_', '')
    out_path = per_day_dir / f'{date_str}.npz'
    if out_path.exists():
        return date_str, 'skipped_exists'
    try:
        X, labels, ts = preprocess_day(parquet_path)
        if len(X) == 0:
            return date_str, 'empty'
        np.savez_compressed(
            out_path, X=X, ts_ns=ts,
            y_5s=labels['5s'], y_30s=labels['30s'],
            y_2min=labels['2min'], y_10min=labels['10min'],
            y_trade_aggr_30s=labels['trade_aggr_30s'],
        )
        size_mb = out_path.stat().st_size / 1024 / 1024
        del X, labels, ts
        gc.collect()
        return date_str, f'ok n_size_mb={size_mb:.1f}'
    except Exception as e:
        import traceback
        return date_str, f'FAIL: {type(e).__name__}: {e}\n{traceback.format_exc()[:500]}'


def stage_per_day(raw_dir: Path, per_day_dir: Path, workers: int):
    per_day_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(raw_dir.rglob('tsla_l2_raw_*.parquet'))
    log.info("stage_per_day: %d parquets to process with %d workers", len(files), workers)
    work_args = [(f, per_day_dir) for f in files]

    t0 = time.time()
    completed = ok_count = skip_count = fail_count = 0
    ctx = mp.get_context('spawn')
    with ctx.Pool(workers) as pool:
        for date_str, status in pool.imap_unordered(_process_one_day_to_cache, work_args):
            completed += 1
            if status.startswith('ok'):
                ok_count += 1
            elif status == 'skipped_exists':
                skip_count += 1
            elif status.startswith('FAIL'):
                fail_count += 1
                log.error('FAIL %s: %s', date_str, status)
            if completed % 10 == 0:
                elapsed = time.time() - t0
                rate = completed / elapsed if elapsed > 0 else 0
                eta = (len(files) - completed) / rate if rate > 0 else 0
                log.info("progress %d/%d  rate=%.1f/s  eta=%.1f min  ok=%d skipped=%d fail=%d",
                         completed, len(files), rate, eta / 60, ok_count, skip_count, fail_count)
    log.info("DONE: %d total, %d ok, %d skipped, %d fail, %.1f min",
             len(files), ok_count, skip_count, fail_count, (time.time() - t0) / 60)


# ── Stage 2: fold assembly ─────────────────────────────────────────────

def _dates_in_range(per_day_dir: Path, start: str, end: str) -> list[Path]:
    start_d = pd.Timestamp(start)
    end_d = pd.Timestamp(end)
    out = []
    for f in sorted(per_day_dir.glob('*.npz')):
        try:
            d = pd.Timestamp(f.stem)
        except Exception:
            continue
        if start_d <= d <= end_d:
            out.append(f)
    return out


MAX_FOLD_SAMPLES = 500_000   # cap to keep RAM ≤ 8 GB at fp16


def stage_assemble(per_day_dir: Path, out_dir: Path, fold_name: str, date_range: tuple[str, str]):
    """Memory-efficient fold assembly with float16 output + streaming writes.

    Two-pass approach:
      pass 1: read each per-day file's X.shape only, sum total samples N
      pass 2: pre-allocate np.float16 X[(N or MAX_FOLD_SAMPLES), 500, 16] once,
              stream day-by-day into pre-allocated slices

    If total samples exceed MAX_FOLD_SAMPLES, deterministically subsample
    (uniform random with seed=hash(fold_name)).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    files = _dates_in_range(per_day_dir, *date_range)
    log.info("fold %s: %d cached days, %s..%s", fold_name, len(files), date_range[0], date_range[1])
    if not files:
        log.warning("no cached files in range")
        return

    # ── pass 1: count total samples + collect per-day sizes ──────────
    day_sizes = []
    for f in files:
        try:
            with np.load(f) as z:
                n = z['X'].shape[0]
        except Exception as e:
            log.warning("bad cache %s: %s — skipping", f.name, e)
            continue
        if n > 0:
            day_sizes.append((f, n))

    total = sum(n for _, n in day_sizes)
    log.info("fold %s total samples available: %d", fold_name, total)
    if total == 0:
        log.warning("no usable samples for fold %s", fold_name)
        return

    # ── decide subsample fraction if needed ──────────────────────────
    if total > MAX_FOLD_SAMPLES:
        rng = np.random.default_rng(seed=abs(hash(fold_name)) % (2**32))
        keep_frac = MAX_FOLD_SAMPLES / total
        log.info("fold %s capping to %d samples (keep_frac=%.3f, deterministic seed)",
                 fold_name, MAX_FOLD_SAMPLES, keep_frac)
    else:
        rng = None
        keep_frac = 1.0

    # ── pass 2: pre-allocate + stream copy ──────────────────────────
    # we don't know exact final N until after sampling; use a soft upper bound
    upper = min(total, MAX_FOLD_SAMPLES + 5000)
    X_out = np.zeros((upper, WINDOW_EVENTS, NUM_FEATURES), dtype=np.float16)
    ts_out = np.zeros(upper, dtype=np.int64)
    label_arrays = {k: np.zeros(upper, dtype=np.int8) for k in
                    ['5s', '30s', '2min', '10min', 'trade_aggr_30s']}
    write_pos = 0
    for f, n_day in day_sizes:
        with np.load(f) as z:
            X_day = z['X']
            ts_day = z['ts_ns']
            label_day = {k: z[f'y_{k}'] for k in label_arrays}
            if rng is not None:
                mask = rng.random(n_day) < keep_frac
                if not mask.any():
                    continue
                X_day = X_day[mask]
                ts_day = ts_day[mask]
                label_day = {k: v[mask] for k, v in label_day.items()}
                n_day = len(X_day)
            if n_day == 0:
                continue
            if write_pos + n_day > upper:
                n_day = upper - write_pos
                X_day = X_day[:n_day]
                ts_day = ts_day[:n_day]
                label_day = {k: v[:n_day] for k, v in label_day.items()}
            # downcast float32 → float16 during the copy
            X_out[write_pos:write_pos + n_day] = X_day.astype(np.float16, copy=False)
            ts_out[write_pos:write_pos + n_day] = ts_day
            for k, v in label_day.items():
                label_arrays[k][write_pos:write_pos + n_day] = v
            write_pos += n_day
            if write_pos >= upper:
                log.info("fold %s reached cap %d, stopping", fold_name, upper)
                break

    # trim
    X_out = X_out[:write_pos]
    ts_out = ts_out[:write_pos]
    label_arrays = {k: v[:write_pos] for k, v in label_arrays.items()}

    out = out_dir / f'{fold_name}.npz'
    np.savez_compressed(
        out, X=X_out, ts_ns=ts_out,
        y_5s=label_arrays['5s'], y_30s=label_arrays['30s'],
        y_2min=label_arrays['2min'], y_10min=label_arrays['10min'],
        y_trade_aggr_30s=label_arrays['trade_aggr_30s'],
    )
    log.info("WROTE %s  shape=%s  dtype=%s  size_MB=%.1f",
             out, X_out.shape, X_out.dtype, out.stat().st_size / 1024 / 1024)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--stage', choices=['per_day', 'assemble'], required=True)
    ap.add_argument('--raw-dir', type=Path, help='(per_day) mbp-10 parquets root')
    ap.add_argument('--per-day-dir', type=Path, required=True, help='per-day .npz cache directory')
    ap.add_argument('--out-dir', type=Path, help='(assemble) where to write fold .npz files')
    ap.add_argument('--workers', type=int, default=6, help='(per_day) parallel workers')
    ap.add_argument('--fold', help='(assemble) fold name from config')
    ap.add_argument('--fold-config', type=Path, help='(assemble) JSON fold ranges')
    ap.add_argument('--log-level', default='INFO')
    args = ap.parse_args()
    logging.basicConfig(level=args.log_level,
                        format='%(asctime)s %(levelname)s %(message)s')
    if args.stage == 'per_day':
        if not args.raw_dir:
            raise SystemExit('--raw-dir required for stage=per_day')
        stage_per_day(args.raw_dir, args.per_day_dir, args.workers)
    elif args.stage == 'assemble':
        if not (args.out_dir and args.fold and args.fold_config):
            raise SystemExit('--out-dir, --fold, --fold-config required for stage=assemble')
        with open(args.fold_config) as f:
            cfg = json.load(f)
        if args.fold not in cfg:
            raise SystemExit(f'fold {args.fold!r} not in {sorted(cfg.keys())}')
        stage_assemble(args.per_day_dir, args.out_dir, args.fold, tuple(cfg[args.fold]))


if __name__ == '__main__':
    main()
