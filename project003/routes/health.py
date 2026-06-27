"""Health endpoints — liveness + readiness probes.

`/healthz` returns 200 if the process is up at all.
`/readyz` returns 200 only when every must-have subsystem is healthy:
  - IBKR Gateway connected (broker reads work)
  - market_stream alive (TSLA tick fresh within 60s)
  - position registry queryable
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz():
    """Liveness — process is up. Always 200."""
    return {"ok": True}


@router.get("/readyz")
async def readyz():
    """Readiness — 200 only when every must-have subsystem is healthy.
    503 with a structured failure list otherwise. (F-OBS-005.)"""
    failures: list[str] = []
    info: dict = {}
    # IBKR connection
    try:
        from project003.data.l2_stream import get_l2_stream
        ib = get_l2_stream()
        connected = bool(getattr(ib, "_connected", False))
        read_only = bool(getattr(ib, "_read_only_mode", False))
        info["ibkr_connected"] = connected
        info["ibkr_read_only"] = read_only
        if not connected:
            failures.append("ibkr_gateway_disconnected")
        if read_only:
            failures.append("ibkr_gateway_read_only")
    except Exception as e:
        failures.append(f"ibkr_check_failed:{e!r}")
    # market_stream tick freshness
    try:
        from project003.data import market_stream
        state = market_stream.get_state()
        info["tsla_mid"] = state.get("tsla_mid")
        l2h = market_stream.get_l2_health()
        info["l2_healthy"] = l2h.get("l2_healthy")
        info["l2_last_update_ago_s"] = l2h.get("l2_last_update_ago_s")
        if l2h.get("l2_last_update_ago_s") is not None \
                and l2h["l2_last_update_ago_s"] > 60:
            failures.append("market_stream_stale_60s")
    except Exception as e:
        failures.append(f"stream_check_failed:{e!r}")
    # Registry queryable
    try:
        from project003.positions import get_open_positions
        info["open_positions"] = len(get_open_positions() or [])
    except Exception as e:
        failures.append(f"registry_query_failed:{e!r}")
    # Halt state (informational)
    try:
        from project003.models.series_00.model001 import config as _m1cfg
        info["trading_halted"] = bool(getattr(_m1cfg, "TRADING_HALTED", False))
    except Exception:
        pass
    ready = not failures
    return JSONResponse(
        {"ready": ready, "failures": failures, "info": info},
        status_code=200 if ready else 503,
    )
