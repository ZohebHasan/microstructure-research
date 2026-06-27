"""TSLA options-chain abstraction — single API, two backends.

This is the data layer that **m011-5** (round-number / nearest-high-OI strike
pin) and **m011-6** (dealer GEX positioning) both consume. They don't care
where the chain data comes from, only what's IN it.

Two backends ship in the box, with the same public API:

- :class:`EODHDChainProvider` — reads the historical parquet built by
  ``tools/eodhd_fetch_full_chain.py`` (EODHD Unicorn Bay Options Marketplace).
  Used for backtests and historical validation.
- :class:`IBKRChainProvider` — pulls the live TSLA chain from a running
  IBGateway via ``ib_insync.IB.reqSecDefOptParams`` + ``reqMktData``. Used
  for live and paper trading.

Both return :class:`ChainSnapshot` objects, which carry the raw per-contract
rows plus methods to derive the metrics m011-5 / m011-6 actually need:

- ``total_gex()``        — net dealer gamma exposure across the chain
- ``gex_per_strike()``   — series indexed by strike
- ``call_wall()``        — strike with largest call OI
- ``put_wall()``         — strike with largest put OI
- ``gamma_flip()``       — strike where cumulative GEX crosses zero
- ``nearest_high_oi_strike(side='auto')`` — pin attractor for m011-5

Dealer-position assumption: we follow the standard convention that *dealers
are net short the popular OI* — i.e. customers hold the OI, so each OI lot
contributes a negative gamma to the dealer side. That's the convention used
by MenthorQ / SpotGamma; we apply the same one here so the numbers are
comparable.

Greeks: we use the gamma published per contract (model-based from the
data vendor or from IBKR's pricing engine). All Greeks are per single
contract, so we multiply by 100 (shares per contract) and by spot² / 100
to get GEX in dollar-gamma units.

Sign convention for GEX (matches industry):
    gex_strike = (call_oi_at_strike - put_oi_at_strike) * gamma * 100 * spot² / 100
                = (call_oi - put_oi) * gamma * spot²
The sign is positive when dealers are LONG net gamma at that strike
(more puts than calls held by customers there). Negative when dealers are
SHORT net gamma (which is the usual TSLA regime — lots of call OI).
"""
from __future__ import annotations

import abc
import datetime as dt
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[2]
DEFAULT_EODHD_PARQUET = REPO / "data" / "eodhd_full_chain.parquet"


# ────────────────────────────────────────────────────────────────────────
# ChainSnapshot — the unit of data returned by every backend
# ────────────────────────────────────────────────────────────────────────

@dataclass
class ChainSnapshot:
    """One point-in-time TSLA option chain plus derived metrics.

    contracts must have at least these columns:
      strike (float), type ('call'|'put'), open_interest (int),
      gamma (float), delta (float), bid (float), ask (float),
      volatility (float), exp_date (date or str), dte (int).
    """
    tradetime: pd.Timestamp
    spot: float
    contracts: pd.DataFrame
    source: str = "unknown"   # "EODHD" | "IBKR"

    # ── 0DTE convenience ──────────────────────────────────────────────
    def _zero_dte_mask(self) -> pd.Series:
        """Rows whose exp_date == tradetime's date (= 0DTE)."""
        if "dte" in self.contracts.columns:
            return self.contracts["dte"].astype(int) == 0
        # fallback: parse exp_date
        td = self.tradetime.date() if hasattr(self.tradetime, "date") else self.tradetime
        return pd.to_datetime(self.contracts["exp_date"]).dt.date == td

    @property
    def zero_dte(self) -> pd.DataFrame:
        return self.contracts.loc[self._zero_dte_mask()].copy()

    # ── GEX (dealer gamma exposure, net) ──────────────────────────────
    def gex_per_strike(self, scope: str = "0dte") -> pd.Series:
        """Series indexed by strike, value = signed dealer GEX at that strike.

        scope='0dte' restricts to today-expiring contracts (default — that's
        where the gamma concentrates and what drives pin / hedging).
        scope='all' aggregates the entire chain.
        """
        df = self.zero_dte if scope == "0dte" else self.contracts
        if df.empty:
            return pd.Series(dtype=float, name="gex")
        oi_sign = df["type"].map({"call": 1, "put": -1}).astype(float)
        # gamma is per-contract; multiply by OI and the dollar-gamma factor.
        per_row = oi_sign * df["open_interest"].astype(float) * df["gamma"].astype(float) * (self.spot ** 2)
        out = per_row.groupby(df["strike"].astype(float)).sum()
        out = out.sort_index()
        out.name = "gex"
        return out

    def total_gex(self, scope: str = "0dte") -> float:
        return float(self.gex_per_strike(scope).sum())

    def gamma_flip(self, scope: str = "0dte") -> Optional[float]:
        """Strike where cumulative GEX crosses zero (= dealer net-gamma sign change).

        Returns None if GEX never crosses zero in the chain.
        """
        gex = self.gex_per_strike(scope)
        if gex.empty:
            return None
        cum = gex.cumsum()
        # find sign change
        sign = np.sign(cum.values)
        if np.all(sign >= 0) or np.all(sign <= 0):
            return None
        cross_idx = int(np.argmax(np.diff(sign) != 0)) + 1
        return float(cum.index[cross_idx])

    # ── Walls (high-OI strikes) ───────────────────────────────────────
    def call_wall(self, scope: str = "0dte") -> Optional[float]:
        df = self.zero_dte if scope == "0dte" else self.contracts
        calls = df.loc[df["type"] == "call"]
        if calls.empty:
            return None
        return float(calls.loc[calls["open_interest"].idxmax(), "strike"])

    def put_wall(self, scope: str = "0dte") -> Optional[float]:
        df = self.zero_dte if scope == "0dte" else self.contracts
        puts = df.loc[df["type"] == "put"]
        if puts.empty:
            return None
        return float(puts.loc[puts["open_interest"].idxmax(), "strike"])

    def nearest_high_oi_strike(self, side: str = "auto",
                                max_dist_pct: float = 0.05) -> Optional[tuple[float, str]]:
        """The dominant pin attractor near the current spot.

        side='auto'  — let the data decide (pick whichever wall is nearest
                        and within max_dist_pct of spot)
        side='call'  — only consider the call wall
        side='put'   — only consider the put wall

        Returns (strike, label) or None if nothing within range.
        """
        candidates: list[tuple[float, str]] = []
        cw = self.call_wall() if side in ("auto", "call") else None
        pw = self.put_wall() if side in ("auto", "put") else None
        if cw is not None:
            candidates.append((cw, "call_wall"))
        if pw is not None:
            candidates.append((pw, "put_wall"))
        if not candidates:
            return None
        max_dist = self.spot * max_dist_pct
        in_range = [(k, lab) for k, lab in candidates if abs(k - self.spot) <= max_dist]
        if not in_range:
            return None
        return min(in_range, key=lambda x: abs(x[0] - self.spot))

    # ── Round-number $10 proxy (no EODHD/Massive needed) ──────────────
    def nearest_round_strike(self, mult: float = 10.0) -> float:
        return round(self.spot / mult) * mult


# ────────────────────────────────────────────────────────────────────────
# Provider abstract base
# ────────────────────────────────────────────────────────────────────────

class OptionsChainProvider(abc.ABC):
    @abc.abstractmethod
    def get_chain(self, when: Optional[pd.Timestamp | dt.date] = None) -> ChainSnapshot:
        """Return a chain snapshot. None => "now" (live providers) or "latest" (file providers)."""


# ────────────────────────────────────────────────────────────────────────
# EODHD historical backend
# ────────────────────────────────────────────────────────────────────────

class EODHDChainProvider(OptionsChainProvider):
    """Reads the parquet built by tools/eodhd_fetch_full_chain.py."""

    def __init__(self, parquet_path: Path | str = DEFAULT_EODHD_PARQUET,
                 spot_series: Optional[pd.Series] = None):
        self.parquet_path = Path(parquet_path)
        self._df: Optional[pd.DataFrame] = None
        # Spot series: indexed by date, value = TSLA close. Can be passed in
        # (e.g. from EODHD EOD prices) or derived from the chain's
        # tsla_close_prev column row-by-row.
        self._spot_series = spot_series

    def _ensure_loaded(self) -> pd.DataFrame:
        if self._df is None:
            if not self.parquet_path.exists():
                raise FileNotFoundError(
                    f"chain parquet not found at {self.parquet_path} — "
                    "run tools/eodhd_fetch_full_chain.py first"
                )
            log.info("loading EODHD chain from %s", self.parquet_path)
            df = pd.read_parquet(self.parquet_path)
            # normalize types
            df["tradetime"] = pd.to_datetime(df["tradetime"]).dt.tz_localize(None)
            df["exp_date"] = pd.to_datetime(df["exp_date"]).dt.tz_localize(None)
            # dte may contain NaN for unstapled rows; compute from exp_date when missing
            mask = df["dte"].isna()
            if mask.any():
                df.loc[mask, "dte"] = ((df.loc[mask, "exp_date"] - df.loc[mask, "tradetime"]).dt.days).clip(lower=0)
            df["dte"] = df["dte"].fillna(0).astype(int)
            self._df = df
        return self._df

    def get_chain(self, when: Optional[pd.Timestamp | dt.date] = None) -> ChainSnapshot:
        df = self._ensure_loaded()
        if when is None:
            tt = df["tradetime"].max()
        else:
            tt = pd.Timestamp(when).normalize()
        snap_df = df.loc[df["tradetime"] == tt].copy()
        if snap_df.empty:
            # try the closest prior tradetime — EODHD uses business-day granularity
            prior = df.loc[df["tradetime"] <= tt, "tradetime"].max()
            if pd.isna(prior):
                raise KeyError(f"no chain data on or before {tt.date()}")
            tt = prior
            snap_df = df.loc[df["tradetime"] == tt].copy()

        # spot: prefer external series, else use the chain's tsla_close_prev
        # (which is yesterday's close — close enough for historical sims at day grain)
        if self._spot_series is not None and tt.date() in self._spot_series.index:
            spot = float(self._spot_series.loc[tt.date()])
        elif "tsla_close_prev" in snap_df.columns:
            spot = float(snap_df["tsla_close_prev"].iloc[0])
        else:
            # fallback: weighted-by-OI strike (rough)
            spot = float((snap_df["strike"] * snap_df["open_interest"]).sum()
                         / max(snap_df["open_interest"].sum(), 1))
        return ChainSnapshot(
            tradetime=tt,
            spot=spot,
            contracts=snap_df.reset_index(drop=True),
            source="EODHD",
        )


# ────────────────────────────────────────────────────────────────────────
# IBKR live backend (loose stub — fleshed out once we wire to live engine)
# ────────────────────────────────────────────────────────────────────────

class IBKRChainProvider(OptionsChainProvider):
    """Pulls live TSLA chain from a connected ib_insync.IB instance.

    Usage:
        from ib_insync import IB
        ib = IB(); ib.connect('127.0.0.1', 4002, clientId=NN)
        prov = IBKRChainProvider(ib)
        snap = prov.get_chain()
    """

    def __init__(self, ib, underlying_symbol: str = "TSLA",
                 underlying_exchange: str = "SMART",
                 chain_exchange: str = "SMART"):
        from ib_insync import Stock  # local import; IB API only loaded when used
        self.ib = ib
        self.underlying = Stock(underlying_symbol, underlying_exchange, "USD")
        self.chain_exchange = chain_exchange
        ib.qualifyContracts(self.underlying)
        # cache chain definition (strikes + expirations); refresh on demand
        self._chain_def = None

    def _ensure_chain_def(self):
        if self._chain_def is None:
            chains = self.ib.reqSecDefOptParams(
                self.underlying.symbol, "",
                self.underlying.secType, self.underlying.conId,
            )
            target = next((c for c in chains if c.exchange == self.chain_exchange), chains[0])
            self._chain_def = target

    def get_chain(self, when: Optional[pd.Timestamp | dt.date] = None) -> ChainSnapshot:
        if when is not None:
            raise NotImplementedError("IBKR backend is live-only; pass `when=None`.")
        import math
        from ib_insync import Option

        def _safe_float(x, default=0.0):
            if x is None: return default
            try:
                f = float(x)
                return default if math.isnan(f) else f
            except (TypeError, ValueError):
                return default

        def _safe_int(x, default=0):
            return int(_safe_float(x, default))

        self._ensure_chain_def()

        # current spot
        spot_ticker = self.ib.reqMktData(self.underlying, "", False, False)
        self.ib.sleep(1.5)
        spot = float(spot_ticker.last or spot_ticker.close or 0.0)
        if spot <= 0:
            raise RuntimeError(f"failed to read TSLA spot from IBKR; ticker={spot_ticker}")

        # pick today's expiration(s) — 0DTE focus
        today_str = dt.date.today().strftime("%Y%m%d")
        expirations = [today_str] if today_str in self._chain_def.expirations else \
                      sorted(self._chain_def.expirations)[:1]
        # strike window: ±5% around spot
        strikes = sorted([k for k in self._chain_def.strikes
                          if abs(k - spot) / spot <= 0.05])
        rows: list[dict] = []
        for expiry in expirations:
            for strike in strikes:
                for right in ("C", "P"):
                    opt = Option(self.underlying.symbol, expiry, strike, right,
                                 self.chain_exchange)
                    self.ib.qualifyContracts(opt)
                    if opt.conId == 0:
                        continue
                    tk = self.ib.reqMktData(opt, "100,101,225,233", False, False)
                    self.ib.sleep(0.4)
                    bid = _safe_float(tk.bid)
                    ask = _safe_float(tk.ask)
                    oi_raw = tk.callOpenInterest if right == "C" else tk.putOpenInterest
                    oi = _safe_int(oi_raw)
                    g = _safe_float(tk.modelGreeks.gamma if tk.modelGreeks else None)
                    d = _safe_float(tk.modelGreeks.delta if tk.modelGreeks else None)
                    iv = _safe_float(tk.modelGreeks.impliedVol if tk.modelGreeks else None)
                    rows.append({
                        "contract": f"{self.underlying.symbol}{expiry}{right}{int(strike*1000):08d}",
                        "strike": strike,
                        "type": "call" if right == "C" else "put",
                        "open_interest": oi,
                        "gamma": g,
                        "delta": d,
                        "volatility": iv,
                        "bid": bid,
                        "ask": ask,
                        "exp_date": dt.datetime.strptime(expiry, "%Y%m%d"),
                        "dte": (dt.datetime.strptime(expiry, "%Y%m%d").date() - dt.date.today()).days,
                        "underlying_symbol": self.underlying.symbol,
                    })
        if not rows:
            raise RuntimeError("no chain rows pulled from IBKR")
        return ChainSnapshot(
            tradetime=pd.Timestamp.now(),
            spot=spot,
            contracts=pd.DataFrame(rows),
            source="IBKR",
        )
