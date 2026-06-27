"""Broker handoff.

The allocator coordinator decides "yes, this trade is approved";
this module is the bridge that hands the order to
`broker.services.execute_entry` / `execute_exit` and translates
exceptions into a clean `(fills, error)` return.

There is no paper/live split here. The broker layer connects to
whichever gateway the active mode selects (paper port 4002 / live
4001 — see `broker.ib_client`); the order itself is identical.

Why a separate file: keeps the coordinator focused on capital math.
The broker call itself is a network operation with its own retry
semantics; isolating it makes the failure modes explicit.
"""
from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger("allocator.executor")


def execute_entry(
    *,
    osi_symbol: str,
    contracts: int,
    bid: float,
    ask: float,
    owner: str,
    trade_id: str,
) -> tuple[list, Optional[str]]:
    """Submit an entry order to the broker layer.

    Returns `(fills, error_string_or_none)`. On exception, returns
    `([], "broker_raised:...")` so the coordinator can release the
    claim and surface a clean refusal to the model.
    """
    try:
        from project003.broker.services import execute_entry as _broker_execute_entry
        fills = _broker_execute_entry(
            osi_symbol=osi_symbol, contracts=contracts,
            bid=bid, ask=ask, owner=owner, trade_id=trade_id,
        )
        return fills, None
    except Exception as e:
        log.exception("broker entry raised for %s", osi_symbol)
        return [], f"broker_raised:{e}"


def execute_exit(
    *,
    osi_symbol: str,
    contracts: int,
    bid: float,
    ask: float,
    exit_pct: float,
    execution_style: str,
    exit_reason: str,
    owner: str,
) -> tuple[list, Optional[str]]:
    """Submit an exit order to the broker layer.

    Returns `(fills, error_string_or_none)`. The broker layer handles
    its own limit-chase + market-fallback; we just route the call and
    catch any raise."""
    try:
        from project003.broker.services import execute_exit as _broker_execute_exit
        fills = _broker_execute_exit(
            osi_symbol=osi_symbol, contracts=contracts,
            bid=bid, ask=ask, exit_pct=exit_pct,
            execution_style=execution_style,
            exit_reason=exit_reason, owner=owner,
        )
        return fills, None
    except Exception as e:
        log.exception("broker exit raised for %s", osi_symbol)
        return [], f"broker_raised:{e}"
