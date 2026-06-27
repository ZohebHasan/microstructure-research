"""Reliability inspection endpoints — surface watcher state so the
operator can see whether the system is reconciling cleanly without
having to read server logs.
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(prefix="/api/reliability", tags=["reliability"])


@router.get("/reconcile")
async def reconcile_snapshot():
    """Most recent state from the periodic-reconcile watcher.

    Fields:
      - last_tick_epoch          unix ts of last check
      - last_clean_epoch         unix ts of last fully-clean check
      - last_divergence          divergence detail (None if clean)
      - consecutive_divergent_ticks  drift counter
    """
    from project003.services.periodic_reconcile import snapshot
    return snapshot()


@router.get("/circuit-breaker")
async def circuit_breaker():
    """IBKR call circuit-breaker state. When `state` is 'open', all
    _ib_call invocations fail fast for up to `remaining_s` seconds —
    blocks the cascading 30s waits that otherwise stall the whole
    system when the IBKR Gateway is hung.
    """
    from project003.broker.services import circuit_breaker_state
    return circuit_breaker_state()
