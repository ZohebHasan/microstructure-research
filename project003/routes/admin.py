"""Admin / live-test endpoints.

Owns the operator-driven "fire one real trade" path used to validate
broker connectivity outside of the test harness. Distinct from the
test harness because it uses a synthetic `live_test` owner registered
in the allocator, so it doesn't share book state with m001/m002.

Every endpoint here is gated on session auth (via AuthMiddleware) AND
the env flag MH_ALLOW_LIVE_TEST=1. Both gates are required — the env
flag alone is NOT a bypass. See auth.py F-AUT-001 for rationale.
"""
from __future__ import annotations

import logging
import os
import time
import traceback

from fastapi import APIRouter

router = APIRouter(prefix="/api/admin", tags=["admin"])
log = logging.getLogger("admin_live_test")


def _env_gated_error() -> dict | None:
    if os.getenv("MH_ALLOW_LIVE_TEST") != "1":
        return {"error": "endpoint disabled — set MH_ALLOW_LIVE_TEST=1 in env"}
    return None


@router.post("/live-test-entry")
async def live_test_entry(payload: dict = None):
    """Submit an explicit OSI entry via the allocator using a
    synthetic `live_test` owner. Body: osi_symbol/bid/ask/qty."""
    err = _env_gated_error()
    if err:
        return err
    payload = payload or {}
    try:
        osi = str(payload["osi_symbol"]).strip()
        bid = float(payload["bid"])
        ask = float(payload["ask"])
        qty = int(payload.get("qty", 1))
    except (KeyError, ValueError, TypeError) as e:
        return {"error": f"bad payload: {e}"}
    if not osi or bid <= 0 or ask <= 0 or qty <= 0:
        return {"error": "invalid osi/bid/ask/qty"}
    log.critical("[LIVE-TEST] ENTRY request: osi=%s qty=%d bid=%.4f ask=%.4f",
                 osi, qty, bid, ask)
    print(f"[LIVE-TEST] ENTRY request: osi={osi} qty={qty} bid={bid} ask={ask}")
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        if "live_test" not in a._owners:
            a.register_owner(
                "live_test", want_pct=0.05, min_pct=0.0,
                expected_daily_entries=1, contracts_cap=qty,
            )
        trade_id = f"live_test_{int(time.time())}"
        result = a.submit_entry(
            owner="live_test", direction="long",
            trade_id=trade_id,
            osi_symbol=osi, bid=bid, ask=ask,
            contracts_cap=qty,
        )
        return {
            "success": result.success,
            "trade_id": trade_id,
            "contracts_filled": result.contracts_filled,
            "avg_fill_price": result.avg_fill_price,
            "claimed_dollars": result.claimed_dollars,
            "approved_pct": result.approved_pct,
            "osi_symbol": result.osi_symbol,
            "error": result.error,
            "pool_at_request": result.pool_at_request,
            "available_at_request": result.available_at_request,
        }
    except Exception as e:
        traceback.print_exc()
        return {"error": f"exception: {e}"}


@router.post("/live-test-exit")
async def live_test_exit(payload: dict = None):
    """Close the `live_test` position via allocator. Body:
    osi_symbol/bid/ask + optional entry_price for P&L attribution."""
    err = _env_gated_error()
    if err:
        return err
    payload = payload or {}
    try:
        osi = str(payload["osi_symbol"]).strip()
        bid = float(payload["bid"])
        ask = float(payload["ask"])
        entry_price = float(payload.get("entry_price", 0.0))
    except (KeyError, ValueError, TypeError) as e:
        return {"error": f"bad payload: {e}"}
    log.critical("[LIVE-TEST] EXIT request: osi=%s bid=%.4f ask=%.4f",
                 osi, bid, ask)
    print(f"[LIVE-TEST] EXIT request: osi={osi} bid={bid} ask={ask}")
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        result = a.submit_exit(
            owner="live_test", osi_symbol=osi,
            bid=bid, ask=ask,
            exit_reason="live_test_close",
            entry_price=entry_price,
        )
        return {
            "success": result.success,
            "contracts_filled": result.contracts_filled,
            "avg_fill_price": result.avg_fill_price,
            "realized_pnl_dollars": result.realized_pnl_dollars,
            "error": result.error,
        }
    except Exception as e:
        traceback.print_exc()
        return {"error": f"exception: {e}"}


@router.get("/live-test-state")
async def live_test_state():
    """Read-only inspection of the live_test owner's state. Not env-gated."""
    try:
        from project003.allocator import get_capital_allocator
        a = get_capital_allocator()
        claims = a.status().get("claims", {})
        return {
            "registered": "live_test" in a._owners,
            "active_claim": claims.get("live_test"),
            "available_for_test": (
                a.available_for("live_test") if "live_test" in a._owners else None
            ),
            "env_enabled": (os.getenv("MH_ALLOW_LIVE_TEST") == "1"),
        }
    except Exception as e:
        return {"error": str(e)}
