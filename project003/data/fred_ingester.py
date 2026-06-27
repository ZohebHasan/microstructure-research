"""FRED (St. Louis Fed) data ingester for m011 macro voters.

Pulls a small set of free public macro series used by:
  - m011-151 (yield curve: DGS2, DGS10)
  - m011-152 (credit spreads: BAMLH0A0HYM2, BAMLC0A0CM)
  - m011-153 (financial conditions: NFCI)
  - m011-154 (economic surprise proxy: optional FRED leading indicators)
  - m011-155 (manufacturing PMI proxy: NAPM where available)

FRED has two access modes:
  - Authenticated JSON API (api.stlouisfed.org/fred/...) — needs a free
    API key for production use; falls back to anonymous quota.
  - Public CSV endpoint (fred.stlouisfed.org/graph/fredgraph.csv) —
    no key required. Used as a fallback.

We use stdlib only (urllib.request, json, csv, datetime). Results are
cached in-memory for one hour to keep request volume polite.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

log = logging.getLogger(__name__)


class FredIngester:
    """Pulls the FRED series m011 macro voters depend on.

    Usage:
        ing = FredIngester()  # optionally pass api_key
        feats = ing.features()
        # feats contains keys like 'treasury_2s10s_spread_bps',
        # 'hy_ig_credit_spread_bps', 'nfci_value', etc.
    """

    SERIES_IDS = {
        "yield_2y":   "DGS2",
        "yield_10y":  "DGS10",
        "yield_30y":  "DGS30",
        "nfci":       "NFCI",
        "hy_oas":     "BAMLH0A0HYM2",
        "ig_oas":     "BAMLC0A0CM",
        "vix":        "VIXCLS",
    }

    JSON_BASE = "https://api.stlouisfed.org/fred/series/observations"
    CSV_BASE = "https://fred.stlouisfed.org/graph/fredgraph.csv"

    def __init__(
        self,
        api_key: Optional[str] = None,
        cache_ttl_seconds: float = 3600.0,
        request_timeout: float = 10.0,
        start: str = "2020-01-01",
    ):
        self.api_key = api_key or os.environ.get("FRED_API_KEY")
        self.cache_ttl_seconds = cache_ttl_seconds
        self.request_timeout = request_timeout
        self.start = start
        self._cache: dict[str, tuple[float, list[tuple[dt.date, float]]]] = {}
        self._lock = threading.Lock()

    # ---- low-level HTTP -------------------------------------------------

    def _fetch_json(self, series_id: str) -> Optional[list[tuple[dt.date, float]]]:
        if not self.api_key:
            return None
        params = {
            "series_id": series_id,
            "api_key": self.api_key,
            "file_type": "json",
            "observation_start": self.start,
        }
        url = f"{self.JSON_BASE}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=self.request_timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            obs = payload.get("observations", [])
            out: list[tuple[dt.date, float]] = []
            for row in obs:
                v = row.get("value")
                if v in (None, ".", ""):
                    continue
                try:
                    out.append((dt.date.fromisoformat(row["date"]), float(v)))
                except (ValueError, KeyError):
                    continue
            return out or None
        except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as exc:
            log.warning("FRED JSON fetch failed for %s: %s", series_id, exc)
            return None

    def _fetch_csv(self, series_id: str) -> Optional[list[tuple[dt.date, float]]]:
        params = {"id": series_id, "cosd": self.start}
        url = f"{self.CSV_BASE}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=self.request_timeout) as resp:
                text = resp.read().decode("utf-8")
            reader = csv.reader(io.StringIO(text))
            header = next(reader, None)
            if not header:
                return None
            out: list[tuple[dt.date, float]] = []
            for row in reader:
                if len(row) < 2:
                    continue
                d_str, v_str = row[0], row[1]
                if v_str in (".", "", None):
                    continue
                try:
                    out.append((dt.date.fromisoformat(d_str), float(v_str)))
                except ValueError:
                    continue
            return out or None
        except (urllib.error.URLError, TimeoutError) as exc:
            log.warning("FRED CSV fetch failed for %s: %s", series_id, exc)
            return None

    # ---- caching --------------------------------------------------------

    def fetch_series(
        self,
        series_id: str,
        start: Optional[str] = None,
    ) -> list[tuple[dt.date, float]]:
        """Return [(date, value), ...] for the series. Cached for cache_ttl."""
        # 'start' is informational only — cache key is the series.
        now = time.time()
        with self._lock:
            cached = self._cache.get(series_id)
            if cached and (now - cached[0]) < self.cache_ttl_seconds:
                return cached[1]

        data = self._fetch_json(series_id) or self._fetch_csv(series_id) or []
        with self._lock:
            self._cache[series_id] = (now, data)
        return data

    def latest_value(self, series_id: str) -> Optional[tuple[dt.date, float]]:
        data = self.fetch_series(series_id)
        return data[-1] if data else None

    # ---- feature derivation --------------------------------------------

    def _delta(
        self,
        data: list[tuple[dt.date, float]],
        days_back: int,
    ) -> Optional[float]:
        if not data:
            return None
        latest_date, latest_value = data[-1]
        target = latest_date - dt.timedelta(days=days_back)
        # Find the last observation on/before target
        prev = None
        for d, v in reversed(data):
            if d <= target:
                prev = (d, v)
                break
        if prev is None:
            return None
        return latest_value - prev[1]

    def features(self) -> dict:
        """Derived dict consumed by macro voters."""
        out: dict = {}

        y2 = self.fetch_series(self.SERIES_IDS["yield_2y"])
        y10 = self.fetch_series(self.SERIES_IDS["yield_10y"])
        if y2 and y10:
            y2_latest = y2[-1][1]
            y10_latest = y10[-1][1]
            spread_pp = y10_latest - y2_latest
            out["treasury_2s10s_spread_bps"] = spread_pp * 100.0
            d2_1d = self._delta(y2, 1) or 0.0
            d10_1d = self._delta(y10, 1) or 0.0
            out["treasury_2s10s_change_1d_bps"] = (d10_1d - d2_1d) * 100.0

        hy = self.fetch_series(self.SERIES_IDS["hy_oas"])
        ig = self.fetch_series(self.SERIES_IDS["ig_oas"])
        if hy and ig:
            spread_pp = hy[-1][1] - ig[-1][1]
            out["hy_ig_credit_spread_bps"] = spread_pp * 100.0
            # 60-day z-score on the spread series
            recent = [
                (h[1] - i[1])
                for h, i in zip(hy[-60:], ig[-60:])
                if h and i
            ]
            if len(recent) >= 10:
                mean = sum(recent) / len(recent)
                var = sum((x - mean) ** 2 for x in recent) / len(recent)
                sd = var ** 0.5
                if sd > 0:
                    out["hy_ig_credit_spread_zscore"] = (recent[-1] - mean) / sd

        nfci = self.fetch_series(self.SERIES_IDS["nfci"])
        if nfci:
            out["nfci_value"] = nfci[-1][1]
            chg = self._delta(nfci, 7)
            if chg is not None:
                out["nfci_change_1w"] = chg

        vix = self.fetch_series(self.SERIES_IDS["vix"])
        if vix:
            out["vix_current"] = vix[-1][1]

        return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    ing = FredIngester()
    print(json.dumps(ing.features(), indent=2, default=str))
