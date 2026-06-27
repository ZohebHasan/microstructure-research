"""Parallel-prefetch raw book_features_v3 parquets from S3 → data/v3_cache/.

For the backtest's trade simulator we need the per-day price tape. Local
v3 has only 162 days; the test folds (2024-H1 → 2026-H1) live on S3.
Sequential reads are ~7 s/day; with 8 concurrent ThreadPoolExecutor
workers, the same 600 days drops to ~5 min.

Files are dropped in `data/v3_cache/`. `data_io.read_day` already falls
back to S3 if not local, so the cache only needs to be present for
the dates we care about.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import pyarrow.fs as pafs
import pyarrow.parquet as pq

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from data_io import S3_BUCKET, S3_PREFIX, S3_REGION, LOCAL_V3, read_day  # noqa

CACHE = LOCAL_V3.parent / "v3_cache"
CACHE.mkdir(parents=True, exist_ok=True)


def _need(date: dt.date) -> Path | None:
    """Return the cache path if this date isn't already present."""
    fname = f"tsla_book_{date.isoformat()}.parquet"
    if (LOCAL_V3 / fname).exists():
        return None
    cache_path = CACHE / fname
    if cache_path.exists() and cache_path.stat().st_size > 0:
        return None
    return cache_path


def fetch_one(date: dt.date) -> tuple[dt.date, str, int]:
    target = _need(date)
    if target is None:
        return date, "skip", 0
    s3 = pafs.S3FileSystem(region=S3_REGION)
    key = f"{S3_BUCKET}/{S3_PREFIX}/tsla_book_{date.isoformat()}.parquet"
    try:
        table = pq.read_table(key, filesystem=s3)
        # Save through pyarrow to preserve schema
        pq.write_table(table, target)
        return date, "ok", target.stat().st_size
    except Exception as e:  # noqa: BLE001
        if "No such file" in str(e):
            return date, "missing", 0
        return date, "error: " + str(e)[:60], 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", type=str,
                    help="Comma-list of YYYY-MM-DD, or file path with one per line")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    dates: list[dt.date] = []
    if Path(args.dates).exists():
        with open(args.dates) as f:
            for line in f:
                line = line.strip()
                if line:
                    dates.append(dt.date.fromisoformat(line))
    else:
        for s in args.dates.split(","):
            dates.append(dt.date.fromisoformat(s.strip()))
    print(f"Prefetch: {len(dates)} dates, {args.workers} workers", flush=True)

    t0 = time.time()
    ok = miss = err = skip = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fetch_one, d): d for d in dates}
        for i, fut in enumerate(as_completed(futs)):
            d, status, size = fut.result()
            if status == "ok":
                ok += 1
            elif status == "missing":
                miss += 1
            elif status == "skip":
                skip += 1
            else:
                err += 1
            if (i + 1) % 25 == 0 or i == len(dates) - 1:
                el = time.time() - t0
                print(f"  [{i+1:3d}/{len(dates)}] ok={ok} miss={miss} err={err} skip={skip} elapsed={el:.0f}s", flush=True)
    el = time.time() - t0
    print(f"Done in {el:.0f}s. ok={ok} miss={miss} err={err} skip={skip}", flush=True)


if __name__ == "__main__":
    main()
