"""Option order open/close invariant — a single chokepoint that every
option order in the codebase MUST pass through.

Why this module exists: on 2026-05-13 a missing `openClose='C'` flag
on a SELL order let IBKR auto-cancel it as an ambiguous naked short
(forbidden on cash accounts), leaving us holding the position. The
fix was conceptually simple — always set the flag — but operationally
hard because dozens of call sites in `broker/services.py`, `app.py`,
and `data/l2_stream.py` each constructed their own orders.

The fix that stuck: route every option placeOrder through this helper
which validates the invariant BEFORE the network call. If a developer
forgets the flag, the call raises immediately and tests fail loudly.

Rules:
  - BUY  → order.openClose MUST be 'O' (opening a long)
  - SELL → order.openClose MUST be 'C' (closing the existing long)
  - We do not short. Ever.

Pinned by tests in tests/test_place_option_order.py.
"""
from __future__ import annotations


def place_option_order(ib, contract, order):
    """Validate the option open/close invariant, then place.

    Raises ValueError BEFORE touching IBKR if the order would be
    rejected. Local-and-loud beats silent-and-late.
    """
    secType = getattr(contract, "secType", "")
    if secType != "OPT":
        raise ValueError(
            f"place_option_order called on non-OPT contract "
            f"(secType={secType!r}). Use ib.placeOrder directly for "
            f"non-option orders."
        )
    action = (getattr(order, "action", "") or "").upper()
    open_close = getattr(order, "openClose", "") or ""
    if action == "BUY" and open_close != "O":
        raise ValueError(
            f"option BUY must have openClose='O', got {open_close!r} "
            f"(contract={getattr(contract, 'localSymbol', '?')!r}). "
            f"Set order.openClose='O' before placing."
        )
    if action == "SELL" and open_close != "C":
        raise ValueError(
            f"option SELL must have openClose='C', got {open_close!r} "
            f"(contract={getattr(contract, 'localSymbol', '?')!r}). "
            f"Set order.openClose='C' before placing. We do not short."
        )
    return ib.placeOrder(contract, order)


# Underscored alias for backward compatibility with existing imports.
# Many callers `from project003.broker.services import _place_option_order`;
# services.py re-exports this so those imports keep working.
_place_option_order = place_option_order
