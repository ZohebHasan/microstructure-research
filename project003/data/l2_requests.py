"""IBKR data-stream pending-request handlers — the data-path queries.

These four handlers (`prev_close`, `session_closes`, `expiration`,
`chain`) service the queued requests that `L2Stream` exposes via its
`request_*` methods. They run on the IB thread, inside
`_process_pending_requests`, and only read market data / contract
definitions — no orders are placed.

Each function takes the `L2Stream` instance, the request `params` dict,
and the request's result queue, and performs exactly the work the
inlined branch used to do. Behavior is unchanged; only the file moved.
"""
from __future__ import annotations


def handle_prev_close(stream, params, result_q) -> None:
    """`prev_close` request: yesterday's regular-session close from IBKR
    historical bars, with a Yahoo fallback when bars come back empty."""
    from ib_insync import Stock
    contract = Stock("TSLA", "SMART", "USD")
    stream._ib.qualifyContracts(contract)
    import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    now_et = _dt.datetime.now(_ZI("America/New_York"))
    today = now_et.date()
    market_closed = now_et.hour >= 16
    bars = stream._ib.reqHistoricalData(
        contract, endDateTime="", durationStr="10 D",
        barSizeSetting="1 day", whatToShow="TRADES", useRTH=True,
    )
    prev = 0.0
    if bars:
        for bar in reversed(bars):
            bar_date = bar.date
            if hasattr(bar_date, 'date'):
                bar_date = bar_date.date()
            if bar_date < today or (bar_date == today and market_closed):
                prev = float(bar.close)
                break
    # F44 fix (2026-05-14 audit): IBKR historical bars
    # frequently return empty during early-morning
    # gateway warmup. Without a fallback, prev_close
    # stays 0.0 → gap_pct unavailable for the whole
    # session → exit-engine gap context never set.
    # Fall back to Yahoo (IBKR-first ordering preserved).
    if prev <= 0.0:
        try:
            from project003.data.options import _yahoo_closes
            y_prev, _ = _yahoo_closes()
            if y_prev and y_prev > 0:
                prev = float(y_prev)
                print("[IBKR] prev_close: IBKR bars empty — "
                      f"Yahoo fallback served ${prev:.2f}")
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "WARN", "prev_close_yahoo_fallback",
                        "IBKR historical bars empty for "
                        "prev_close; served from Yahoo fallback",
                        prev_close=prev,
                    )
                except Exception:
                    pass
        except Exception as _e:
            print(f"[IBKR] prev_close Yahoo fallback failed: {_e}")
    result_q.put(prev)


def handle_session_closes(stream, params, result_q) -> None:
    """`session_closes` request: return (prev_close, regular_close) from
    historical bars."""
    from ib_insync import Stock
    contract = Stock("TSLA", "SMART", "USD")
    stream._ib.qualifyContracts(contract)
    import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    now_et = _dt.datetime.now(_ZI("America/New_York"))
    today = now_et.date()
    market_closed = now_et.hour >= 16
    bars = stream._ib.reqHistoricalData(
        contract, endDateTime="", durationStr="10 D",
        barSizeSetting="1 day", whatToShow="TRADES", useRTH=True,
    )
    completed = []
    for bar in bars:
        bar_date = bar.date
        if hasattr(bar_date, 'date'):
            bar_date = bar_date.date()
        if bar_date < today:
            completed.append(float(bar.close))
        elif bar_date == today and market_closed:
            completed.append(float(bar.close))
    # Same intra-day vs post-close semantics as
    # options._yahoo_closes: during RTH, completed[-1] is
    # YESTERDAY (most recent done session). Returning
    # (completed[-2], completed[-1]) here would surface
    # day-before-yesterday as prev_close on the UI.
    if market_closed and len(completed) >= 2:
        result_q.put((completed[-2], completed[-1]))
    elif len(completed) >= 1:
        result_q.put((completed[-1], 0.0))
    else:
        result_q.put((0.0, 0.0))


def handle_expiration(stream, params, result_q) -> None:
    """`expiration` request: nearest valid TSLA option expiration within
    the next 5 days."""
    import datetime
    from ib_insync import Stock
    contract = Stock("TSLA", "SMART", "USD")
    stream._ib.qualifyContracts(contract)
    chains = stream._ib.reqSecDefOptParams("TSLA", "", "STK", contract.conId)
    smart = next((c for c in chains if c.exchange == "SMART"), chains[0] if chains else None)
    if smart:
        today = datetime.date.today()
        for offset in range(0, 5):
            target = today + datetime.timedelta(days=offset)
            target_str = target.strftime("%Y%m%d")
            if target_str in smart.expirations:
                result_q.put(target)
                break
        else:
            result_q.put(None)
    else:
        result_q.put(None)


def handle_chain(stream, params, result_q) -> None:
    """`chain` request: qualified option contracts for an expiration +
    option type."""
    from ib_insync import Stock, Option
    expiration = params["expiration"]
    opt_type = params["opt_type"]
    right = "C" if opt_type == "call" else "P"
    exp_str = expiration.strftime("%Y%m%d")

    contract = Stock("TSLA", "SMART", "USD")
    stream._ib.qualifyContracts(contract)
    chains = stream._ib.reqSecDefOptParams("TSLA", "", "STK", contract.conId)
    smart = next((c for c in chains if c.exchange == "SMART"), chains[0] if chains else None)

    if smart and exp_str in smart.expirations:
        opts = []
        for strike in sorted(smart.strikes):
            opts.append(Option("TSLA", exp_str, strike, right, "SMART"))
        if opts:
            qualified = stream._ib.qualifyContracts(*opts[:30])
            result_q.put([c for c in qualified if c.conId > 0])
        else:
            result_q.put([])
    else:
        result_q.put([])
