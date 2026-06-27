"""OSI ↔ IBKR option-contract parameter conversion.

OSI (Options Symbology Initiative) is the canonical string format used
across our position registry, P&L logs, and broker integrations:

    TSLA260406C00370000
    ^^^^                — root symbol (left-aligned, up to 6 chars)
        ^^^^^^          — expiry yymmdd
              ^         — right (C/P)
               ^^^^^^^^ — strike × 1000 (so 0037.000 = $370.00)

ib_insync wants those fields as a dict of native types.
"""
from __future__ import annotations


def osi_to_ibkr_params(osi: str) -> dict:
    """Convert OSI symbol to IBKR option params.

    Example: `TSLA260406C00370000` →
        `{symbol: "TSLA", expiry: "20260406", strike: 370.0, right: "C"}`

    Note: TSLA root is 4 chars; standard OSI pads to 6 with spaces, but
    our internal format is unpadded — `osi[:4].rstrip()` handles both.
    """
    symbol = osi[:4].rstrip()
    date_str = osi[4:10]
    right = osi[10]
    strike_raw = osi[11:]
    strike = int(strike_raw) / 1000.0
    expiry = f"20{date_str}"
    return {"symbol": symbol, "expiry": expiry,
            "strike": strike, "right": right}
