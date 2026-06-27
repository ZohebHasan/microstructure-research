"""Option-contract construction.

The L2 stream pre-qualifies contracts during chain build-out and caches
them by OSI symbol. We prefer the cached version (already has the IBKR
conId set, so no qualification round-trip). Fall back to building a
fresh `Option(...)` from OSI parameters if the cache is cold.
"""
from __future__ import annotations


def _make_option_contract(osi_symbol: str):
    """Return a pre-qualified contract from the L2 cache, or build one."""
    try:
        from project003.data.l2_stream import get_l2_stream
        l2 = get_l2_stream()
        cached = l2._option_contracts.get(osi_symbol)
        if cached and cached.conId > 0:
            return cached
    except Exception:
        pass
    from ib_insync import Option
    from project003.data.l2_stream import osi_to_ibkr_params
    params = osi_to_ibkr_params(osi_symbol)
    return Option(
        params["symbol"], params["expiry"], params["strike"],
        params["right"], "SMART",
    )


def _contract_to_osi(contract) -> str:
    """ib_insync `Option` contract → OSI symbol string. Used when
    scanning live IBKR positions back into our registry shape."""
    sym = contract.symbol.ljust(4)[:4]
    exp = contract.lastTradeDateOrContractMonth
    if len(exp) == 8:
        exp = exp[2:]
    right = contract.right
    strike_int = int(contract.strike * 1000)
    return f"{sym}{exp}{right}{strike_int:08d}"
