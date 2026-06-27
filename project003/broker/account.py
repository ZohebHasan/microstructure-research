"""IBKR account-state queries.

Buying power, settled cash, account summary, individual + aggregate
option positions. Every function marshalls through `_ib_call` so the
worker thread owns the asyncio loop AND the circuit breaker covers
account queries the same way it covers order placement.

`get_settled_cash` is the single source of truth for "what can the
allocator deploy today" — must NEVER fall back to BuyingPower /
AvailableFunds, which on a margin account is 4× cash and on a cash
account silently includes unsettled proceeds (Good Faith Violation
trigger).
"""
from __future__ import annotations

import logging

from project003.broker.contracts import _contract_to_osi
from project003.broker.ib_call import _ib_call
from project003.broker.ib_client import _get_ib_client

log = logging.getLogger("project003.services")


def get_buying_power() -> dict:
    def _inner():
        ib = _get_ib_client()
        acct = ib.accountSummary()
        for item in acct:
            if item.tag == "BuyingPower":
                return {"ibkr": float(item.value)}
        for item in acct:
            if item.tag == "AvailableFunds":
                return {"ibkr": float(item.value)}
        return {"ibkr": 0.0}
    try:
        return _ib_call(_inner)
    except Exception as e:
        log.error("Failed to get buying power: %s", e)
    return {"ibkr": 0.0}


def get_ibkr_buying_power() -> float:
    bp = get_buying_power()
    return bp.get("ibkr", 0.0) if bp else 0.0


def get_settled_cash() -> float:
    """Deployable cash that won't trigger a Good Faith Violation if
    used to open a position closed the same day.

    Live mode: returns SettledCash from IBKR; refuses (0.0) if absent.
    Paper mode: SettledCash is not reported for paper accounts, so we
    fall back to BuyingPower — there's no GFV risk against simulated
    money. The F-GTW-006 hard-refuse guard remains for LIVE accounts.

    Why the asymmetry: live cash accounts spending unsettled proceeds
    accumulate Good Faith Violations (3 in 12 months → 90-day cash-only
    restriction). Margin accounts inflate BuyingPower 4× and would 4×
    our sizing — also refuse-and-alert there. Paper accounts have
    neither problem, so the hard guard is overkill.

    NEVER NetLiquidation — includes unsettled proceeds + position
    market value that we can't spend twice."""
    def _inner():
        ib = _get_ib_client()
        # F46 fix (2026-05-14 audit): IBKR's accountSummary() is a
        # CACHED snapshot it refreshes every ~3s. Within ~3s of a fill,
        # it still shows PRE-fill cash → the next position-size gate
        # would oversize. If a fill happened recently, force a fresh
        # reqAccountUpdates round-trip and give IBKR a beat to publish.
        try:
            from project003.broker import services as _svc
            last_fill = float(getattr(_svc, "_last_fill_ts", 0.0) or 0.0)
        except Exception:
            last_fill = 0.0
        import time as _t
        if last_fill > 0 and (_t.time() - last_fill) < 5.0:
            try:
                ib.reqAccountSummary()
                ib.sleep(1.0)
            except Exception:
                pass
        acct = ib.accountSummary()
        account_type = None
        buying_power = None
        settled_cash = None
        for item in acct:
            if item.tag == "AccountType":
                account_type = str(item.value or "")
            elif item.tag == "SettledCash":
                try:
                    settled_cash = float(item.value)
                except (TypeError, ValueError):
                    pass
            elif item.tag == "BuyingPower":
                try:
                    buying_power = float(item.value)
                except (TypeError, ValueError):
                    pass
        if settled_cash is not None:
            return settled_cash

        # ── No SettledCash reported. ───────────────────────────────
        # Paper accounts genuinely don't report SettledCash — fall
        # back to BuyingPower (no GFV risk in paper). Live accounts
        # MUST refuse to avoid GFV / margin-inflation footguns.
        import project003.config as _cfg
        is_live = bool(getattr(_cfg, "IBKR_LIVE", False))
        if not is_live and buying_power is not None:
            log.info("paper mode: SettledCash absent, using BuyingPower "
                     "= $%.2f (no GFV risk in paper)", buying_power)
            return buying_power

        try:
            from project003 import reliability as _rel
            _rel.alert(
                "CRIT", "settled_cash_unavailable",
                "IBKR did not return SettledCash; refusing to size trades. "
                "Falling back to BuyingPower risks Good Faith Violations on "
                "a cash account.",
                account_type=account_type,
            )
        except Exception:
            pass
        log.error("SettledCash unavailable from IBKR (account_type=%s); "
                  "refusing to fall back. F-GTW-006.", account_type)
        return 0.0
    try:
        return _ib_call(_inner)
    except Exception:
        log.exception("get_settled_cash failed")
        return 0.0


def get_account_summary() -> dict:
    def _inner():
        ib = _get_ib_client()
        acct = ib.accountSummary()
        vals = {}
        for item in acct:
            try:
                vals[item.tag] = float(item.value) if item.value else 0.0
            except (ValueError, TypeError):
                pass
        equity = vals.get("NetLiquidation",
                          vals.get("EquityWithLoanValue", 0.0))
        # IBKR's accountSummary doesn't include
        # PreviousDayEquityWithLoanValue for individual cash accounts,
        # so derive yesterday's close from today's NetLiq minus today's
        # realized/unrealized PnL. Works mid-session and after-close —
        # at the open with no PnL accrued yet, equals current NetLiq.
        realized = vals.get("RealizedPnL", 0.0)
        unrealized = vals.get("UnrealizedPnL", 0.0)
        prev_equity = vals.get("PreviousDayEquityWithLoanValue", 0.0)
        if prev_equity <= 0 and equity > 0:
            prev_equity = round(equity - realized - unrealized, 2)
        today_pnl = round(realized + unrealized, 2) if prev_equity > 0 else 0.0
        change_pct = ((today_pnl / prev_equity * 100.0)
                      if prev_equity > 0 else 0.0)
        return {
            "portfolio_value": round(equity, 2),
            "today_pnl": round(today_pnl, 2),
            "today_change_pct": round(change_pct, 2),
            "start_equity": round(prev_equity, 2),
        }
    try:
        return _ib_call(_inner)
    except Exception as e:
        log.error("Failed to get account summary: %s", e)
        return {"portfolio_value": 0.0, "today_pnl": 0.0,
                "today_change_pct": 0.0, "start_equity": 0.0}


def get_effective_account_summary() -> dict:
    summary = get_account_summary()
    if not summary:
        summary = {"portfolio_value": 0.0, "today_pnl": 0.0,
                   "today_change_pct": 0.0, "start_equity": 0.0}
    return {
        "portfolio_value": summary["portfolio_value"],
        "today_pnl": summary["today_pnl"],
        "today_change_pct": summary["today_change_pct"],
        "ibkr": summary,
    }


def get_option_position(osi_symbol: str) -> dict:
    """Return the current IBKR option position snapshot for a symbol.

    The "qty" field PRESERVES SIGN — positive means long, negative means
    short. Stripping the sign with abs() previously caused a critical
    bug where short positions looked like long positions to the rest of
    the system; "exit" would then issue more SELLs that grew the short
    rather than closing it. Callers that want a magnitude should use
    abs(qty) explicitly.
    """
    def _inner():
        ib = _get_ib_client()
        positions = ib.positions()
        for pos in positions:
            contract = pos.contract
            if contract.secType != "OPT":
                continue
            pos_osi = _contract_to_osi(contract)
            if pos_osi == osi_symbol:
                avg_cost = (float(pos.avgCost) / 100.0
                            if pos.avgCost else 0.0)
                return {
                    "qty": int(pos.position),
                    "avg_price": avg_cost,
                    "last_price": avg_cost,
                }
        return {"qty": 0, "avg_price": 0.0, "last_price": 0.0}
    try:
        return _ib_call(_inner)
    except Exception as e:
        log.error("Failed to get position for %s: %s", osi_symbol, e)
    return {"qty": 0, "avg_price": 0.0, "last_price": 0.0}


def get_all_broker_option_positions() -> list[dict]:
    """Scan IBKR for all open option positions. Preserves position sign
    so the caller can distinguish longs (positive) from shorts
    (negative). Zero-qty rows are excluded.

    MUST be marshalled to the ib-worker thread (same fix as
    `get_option_position`). Without `_ib_call`, the orphan-scan timer
    thread calls `ib.positions()` from a non-loop-owning thread →
    silent asyncio failure → returns [] → app falsely concludes "broker
    is flat" while real positions are open.
    """
    def _inner():
        positions: list[dict] = []
        ib = _get_ib_client()
        for pos in ib.positions():
            contract = pos.contract
            if contract.secType != "OPT":
                continue
            qty = int(pos.position)
            if qty == 0:
                continue
            osi = _contract_to_osi(contract)
            avg_cost = (float(pos.avgCost) / 100.0
                        if pos.avgCost else 0.0)
            positions.append({
                "osi_symbol": osi,
                "broker": "ibkr",
                "qty": qty,
                "avg_price": avg_cost,
                "last_price": avg_cost,
            })
        return positions

    try:
        positions = _ib_call(_inner)
    except Exception:
        log.error("IBKR position scan failed", exc_info=True)
        positions = []
    log.info("[ORPHAN SCAN] Total positions found: %d", len(positions))
    return positions
