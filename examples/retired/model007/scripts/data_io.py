"""Data IO — read book_features_v3 parquets from S3 or local, never
import os
materialise raw files to disk in bulk.

The local clone has 162 of 969 trading days (2022-09-01 → 2024-02-14).
The remaining 807 days are pulled from S3 on-demand. Disk has 11 GB
free vs 48 GB raw — so we stream per-day, build candidate-level features
in memory, and write only the compact dataset.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd
import pyarrow.fs as pafs
import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parents[3]
LOCAL_V3 = REPO / "data" / "book_features_v3"
LOCAL_V3_CACHE = REPO / "data" / "v3_cache"  # populated by prefetch_v3.py
S3_BUCKET = os.environ.get("S3_BUCKET", "your-bucket")
S3_PREFIX = "book_features_v3"
S3_REGION = "us-east-1"

_S3_FS: pafs.S3FileSystem | None = None


def _s3() -> pafs.S3FileSystem:
    global _S3_FS
    if _S3_FS is None:
        _S3_FS = pafs.S3FileSystem(region=S3_REGION)
    return _S3_FS


def local_dates() -> list[dt.date]:
    """Return the sorted set of dates present in the local v3 dir."""
    out: list[dt.date] = []
    for p in sorted(LOCAL_V3.glob("tsla_book_*.parquet")):
        try:
            d = dt.date.fromisoformat(p.stem.replace("tsla_book_", ""))
            out.append(d)
        except ValueError:
            continue
    return out


def all_v3_dates() -> list[dt.date]:
    """Business-day list 2022-09-01 → 2026-05-19 (matches data.md)."""
    out: list[dt.date] = []
    d = dt.date(2022, 9, 1)
    end = dt.date(2026, 5, 19)
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def read_day(
    date: dt.date,
    columns: Sequence[str] | None = None,
    prefer_s3: bool = False,
) -> pd.DataFrame | None:
    """Read one day's parquet. Local first (faster) unless `prefer_s3`.

    Returns None if the file is missing in both places. `columns` is
    passed to pyarrow for column-pruning.
    """
    fname = f"tsla_book_{date.isoformat()}.parquet"
    local = LOCAL_V3 / fname
    cache = LOCAL_V3_CACHE / fname
    if not prefer_s3:
        if local.exists():
            return pd.read_parquet(local, columns=list(columns) if columns else None)
        if cache.exists() and cache.stat().st_size > 0:
            return pd.read_parquet(cache, columns=list(columns) if columns else None)
    # S3 fallback
    s3_key = f"{S3_BUCKET}/{S3_PREFIX}/{fname}"
    try:
        table = pq.read_table(
            s3_key,
            filesystem=_s3(),
            columns=list(columns) if columns else None,
        )
        return table.to_pandas()
    except FileNotFoundError:
        return None
    except OSError as e:
        # pyarrow raises OSError("No such file") for missing S3 keys
        if "No such file" in str(e) or "AWS Error" in str(e):
            return None
        raise


def iter_days(
    dates: Iterable[dt.date],
    columns: Sequence[str] | None = None,
    skip_missing: bool = True,
):
    """Yield (date, df) for each day, streaming. df is None if missing
    when skip_missing is False, else missing days are silently skipped.
    """
    for d in dates:
        df = read_day(d, columns=columns)
        if df is None:
            if not skip_missing:
                yield d, None
            continue
        yield d, df


# -----------------------------------------------------------------------------
# Convenience: filter rows to RTH (regular trading hours) in ET.
# v3 timestamps are epoch seconds UTC; RTH = 09:30–16:00 ET.
# ET is UTC-5 (EST) or UTC-4 (EDT); we use America/New_York via pandas tz.
# -----------------------------------------------------------------------------

def filter_rth(df: pd.DataFrame, ts_col: str = "timestamp") -> pd.DataFrame:
    """Keep only rows during regular NYSE 09:30–16:00 ET hours."""
    ts = pd.to_datetime(df[ts_col].to_numpy(), unit="s", utc=True)
    et = ts.tz_convert("America/New_York")
    mask = (
        (et.hour > 9)
        | ((et.hour == 9) & (et.minute >= 30))
    ) & (et.hour < 16)
    return df.loc[mask].reset_index(drop=True)


def add_session_clock(df: pd.DataFrame, ts_col: str = "timestamp") -> pd.DataFrame:
    """Add `et_minute_of_day` (0–959 inside RTH) and `et_date` columns.

    `et_minute_of_day` = 0 at 09:30:00 ET, 389 at 15:59:00 ET.
    Useful for time-of-day features and intraday windowing.
    """
    ts = pd.to_datetime(df[ts_col].to_numpy(), unit="s", utc=True).tz_convert(
        "America/New_York"
    )
    df = df.copy()
    df["et_minute_of_day"] = (
        (ts.hour - 9) * 60 + ts.minute - 30
    ).astype("int32")
    df["et_date"] = ts.date
    return df


if __name__ == "__main__":
    # Quick self-test.
    dates = local_dates()
    print(f"local v3 dates: {len(dates)}  first={dates[0]}  last={dates[-1]}")
    df = read_day(dt.date(2025, 1, 2), columns=["timestamp", "price"])
    print(f"S3 read 2025-01-02: rows={len(df) if df is not None else 'MISSING'}")
    df_local = read_day(dates[-1], columns=["timestamp", "price"])
    print(f"local read {dates[-1]}: rows={len(df_local)}")
    df_rth = filter_rth(df_local)
    print(f"  RTH only: {len(df_rth)} rows ({len(df_rth)/len(df_local)*100:.1f}%)")
