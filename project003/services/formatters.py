"""Display/format helpers used across route modules.

Pure functions — no state, no IO. Putting them here so route modules
can import without dragging in app.py's whole module load.
"""
from __future__ import annotations

import datetime
from typing import Optional


def iso_to_epoch(value: Optional[str]) -> Optional[float]:
    """Parse an ISO timestamp ("2026-05-13T14:00:00") to a unix
    epoch; returns None on bad input."""
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).timestamp()
    except Exception:
        return None


def pretty_option_name(osi_symbol: str | None) -> str:
    """Format an OSI symbol as 'TSLA 5/7 $310 C' for display.

    OSI is fixed-width: ROOT (padded to 6) + YYMMDD + C/P + STRIKE*1000
    (8d). Returns the original string if parsing fails so the UI never
    breaks on bad input."""
    if not osi_symbol:
        return ""
    try:
        from project003.data.options import (
            _parse_osi_strike, _parse_osi_type, _parse_osi_expiry,
        )
        root = osi_symbol[:6].strip()
        expiry_iso = _parse_osi_expiry(osi_symbol)
        _, mm, dd = expiry_iso.split("-")
        m_d = f"{int(mm)}/{int(dd)}"
        strike = _parse_osi_strike(osi_symbol)
        strike_s = f"${strike:g}"
        kind = "C" if _parse_osi_type(osi_symbol) == "call" else "P"
        return f"{root} {m_d} {strike_s} {kind}"
    except Exception:
        return osi_symbol


def live_option_mid(osi_symbol: str) -> float:
    """Read the current bid/ask mid for an OSI from market_stream.
    Returns 0.0 if quote missing or invalid."""
    try:
        from project003.data import market_stream
        with market_stream._option_quotes_lock:
            quote = market_stream._option_quotes.get(osi_symbol)
        if not quote:
            return 0.0
        bid = float(quote["bid"])
        ask = float(quote["ask"])
        if bid <= 0 or ask <= 0:
            return 0.0
        return round((bid + ask) / 2, 4)
    except Exception:
        return 0.0
