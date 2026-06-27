"""Build the candidate-level dataset for the continuation model.

For each trading day 2022-09-01 → 2026-05-19:
  1. Read v3 parquet (local if present, S3 otherwise).
  2. Filter to RTH.
  3. Generate multi-trigger candidates.
  4. Attach leak-free features.
  5. Triple-barrier label across all (Y, Z, T) grids.
  6. Write `cand_YYYY-MM-DD.parquet` (~few KB to MB per day).

Run modes:
  --local-only       just process days present in data/book_features_v3/
  --s3-fill          process all 969 business days, reading S3 for missing
  --dry-run          print expected work, don't write

After building, an `index.parquet` is written summarising per-day stats.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from data_io import (
    all_v3_dates, local_dates, read_day, filter_rth,
)
from triggers import generate_candidates
from labels import label_all_grids, GRIDS
from features import attach_features, feature_columns

OUT_DIR = Path(__file__).parent.parent / "data" / "candidates"
OUT_DIR.mkdir(parents=True, exist_ok=True)
INDEX_PATH = OUT_DIR.parent / "candidates_index.parquet"


def process_day(date: dt.date, prefer_s3: bool = False) -> dict:
    """Return a stats dict for the day. Empty dict on failure."""
    out_path = OUT_DIR / f"cand_{date.isoformat()}.parquet"

    t0 = time.time()
    df = read_day(date, prefer_s3=prefer_s3)
    if df is None:
        return {"date": date.isoformat(), "status": "missing"}
    t_read = time.time() - t0

    df = filter_rth(df)
    if len(df) < 5000:  # too sparse
        return {"date": date.isoformat(), "status": "thin", "rows": len(df)}

    t1 = time.time()
    cands = generate_candidates(df)
    t_cand = time.time() - t1

    if len(cands) == 0:
        # Write an empty marker so we don't re-scan this day
        out_path.write_bytes(b"")
        return {
            "date": date.isoformat(), "status": "no_candidates",
            "rows": len(df), "t_read": t_read, "t_cand": t_cand,
        }

    t2 = time.time()
    feat = attach_features(cands, df)
    t_feat = time.time() - t2

    t3 = time.time()
    feat = label_all_grids(feat, df)
    t_label = time.time() - t3

    # Verify our feature column set passes the leakage guard.
    _ = feature_columns(feat)

    # Persist
    feat.to_parquet(out_path, index=False)

    # Stats
    base_rate_cont = {}
    for g in GRIDS:
        col = f"label__{g.name}"
        if col in feat.columns:
            base_rate_cont[g.name] = float((feat[col] == 1).mean())

    return {
        "date": date.isoformat(),
        "status": "ok",
        "rows": int(len(df)),
        "candidates": int(len(feat)),
        "by_family": json.dumps({
            f"{fam}__{dir_}": int(n)
            for (fam, dir_), n in feat.groupby(
                ["trigger_family", "direction"]
            ).size().items()
        }),
        "base_rate_cont": json.dumps(
            {k: round(v, 4) for k, v in base_rate_cont.items()}
        ),
        "t_read": round(t_read, 3),
        "t_cand": round(t_cand, 3),
        "t_feat": round(t_feat, 3),
        "t_label": round(t_label, 3),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--local-only", action="store_true")
    ap.add_argument("--s3-fill", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--start", type=str, default=None,
                    help="YYYY-MM-DD; skip days before this")
    ap.add_argument("--end", type=str, default=None,
                    help="YYYY-MM-DD; skip days after this")
    ap.add_argument("--max-days", type=int, default=10000)
    ap.add_argument("--skip-existing", action="store_true")
    ap.add_argument("--workers", type=int, default=1,
                    help="parallel worker processes (1 = sequential)")
    args = ap.parse_args()

    if args.s3_fill:
        dates = all_v3_dates()
        prefer_s3 = False  # use local when available, S3 fallback
    elif args.local_only:
        dates = local_dates()
        prefer_s3 = False
    else:
        # Default: local + S3-fill anything missing locally
        dates = all_v3_dates()
        prefer_s3 = False

    if args.start:
        s = dt.date.fromisoformat(args.start)
        dates = [d for d in dates if d >= s]
    if args.end:
        e = dt.date.fromisoformat(args.end)
        dates = [d for d in dates if d <= e]

    dates = dates[: args.max_days]
    print(f"Processing {len(dates)} days "
          f"({dates[0]} → {dates[-1]})")
    if args.dry_run:
        return

    results = []
    skipped = 0
    t0_total = time.time()

    # Filter out already-done days first
    todo: list[dt.date] = []
    for d in dates:
        out_path = OUT_DIR / f"cand_{d.isoformat()}.parquet"
        if args.skip_existing and out_path.exists():
            skipped += 1
            continue
        todo.append(d)

    def _heartbeat(i, total, d, stats):
        elapsed = time.time() - t0_total
        rate = (i + 1) / max(elapsed, 1e-3)
        eta = max(total - i - 1, 0) / max(rate, 1e-6)
        ok = sum(1 for r in results if r.get("status") == "ok")
        total_c = sum(r.get("candidates", 0) for r in results)
        print(
            f"  [{i+1:4d}/{total}] {d}  "
            f"status={stats.get('status','-'):<12s} "
            f"cand={stats.get('candidates','-'):>5}  "
            f"ok={ok}  total_cand={total_c:,}  "
            f"rate={rate:.2f} d/s  ETA={eta/60:.1f} min",
            flush=True,
        )

    if args.workers <= 1:
        for i, d in enumerate(todo):
            try:
                stats = process_day(d, prefer_s3=prefer_s3)
            except Exception as e:  # noqa: BLE001
                stats = {"date": d.isoformat(), "status": "error",
                         "error": str(e),
                         "traceback": traceback.format_exc()[-500:]}
            results.append(stats)
            if (i + 1) % 10 == 0 or i == len(todo) - 1:
                _heartbeat(i, len(todo), d, stats)
    else:
        # Parallel: each worker reads its own S3 / local file and returns
        # the stats dict. We DO NOT share large state — each process is
        # self-contained.
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futures = {ex.submit(process_day, d, prefer_s3): d for d in todo}
            for i, fut in enumerate(as_completed(futures)):
                d = futures[fut]
                try:
                    stats = fut.result()
                except Exception as e:  # noqa: BLE001
                    stats = {"date": d.isoformat(), "status": "error",
                             "error": str(e)}
                results.append(stats)
                if (i + 1) % 25 == 0 or i == len(todo) - 1:
                    _heartbeat(i, len(todo), d, stats)

    # Write index
    idx = pd.DataFrame(results)
    idx.to_parquet(INDEX_PATH, index=False)
    elapsed = time.time() - t0_total
    print(f"\nDone in {elapsed/60:.1f} min — skipped existing: {skipped}")
    print(f"Index → {INDEX_PATH}")
    if "status" in idx.columns:
        print(idx.status.value_counts().to_string())


if __name__ == "__main__":
    main()
