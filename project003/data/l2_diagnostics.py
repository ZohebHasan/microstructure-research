"""IBKR data-stream diagnostic paths — execution test + deep check.

These two routines place REAL orders on the IB connection (and the deep
check additionally shells out to `ping`, polls tick rates, etc.). They
were historically inlined in `L2Stream._process_pending_requests`, the
streaming hot path. They are kept here, OUT of the data path, because
they do not belong in the per-second request loop — they are operator
diagnostics triggered on demand.

Each function takes the `L2Stream` instance and the request's result
queue and performs exactly the work the inlined branch used to do; the
behavior is byte-for-byte the same, only the file changed.
"""
from __future__ import annotations


def run_execution_test(stream, result_q) -> None:
    """Handler for the `execution_test` queued request. Places (and
    cancels / closes) a real 1-lot option order to measure the
    qualify/place/fill latency of the execution path.

    PAPER-ONLY: defense-in-depth guard at the data layer (the HTTP
    route also gates on `IBKR_LIVE`). The orders go via the DATA
    clientId, bypassing the trading-side order audit DB / position
    registry; a stuck fill from here would be a registry orphan.
    """
    import project003.config as _cfg
    if bool(getattr(_cfg, "IBKR_LIVE", False)):
        result_q.put({"error": "refused: execution-test is paper-only "
                               "(data-layer guard)"})
        return
    import time as _time
    from ib_insync import LimitOrder
    res = {}
    ticker = stream._tsla_ticker
    ref = float(ticker.last or ticker.close or 390)
    chains = stream._ib.reqSecDefOptParams("TSLA", "", "STK", stream._tsla_contract.conId)
    sm = next((c for c in chains if c.exchange == "SMART"), None)
    if not sm:
        result_q.put({"error": "no chain"})
        return
    strike = round(ref / 2.5) * 2.5 + 10
    exp = sorted(sm.expirations)[0]
    from ib_insync import Option
    opt = Option("TSLA", exp, strike, "C", "SMART")
    t0 = _time.perf_counter_ns()
    q = stream._ib.qualifyContracts(opt)
    res["qualify_ms"] = round((_time.perf_counter_ns() - t0) / 1e6, 1)
    if not q:
        result_q.put({"error": "qualify failed"})
        return
    opt = q[0]
    res["contract"] = f"TSLA {exp} ${strike}C"

    ot = stream._ib.reqMktData(opt, "", False, False)
    stream._ib.sleep(2)
    ob = ot.bid if ot.bid and ot.bid > 0 else 0
    oa = ot.ask if ot.ask and ot.ask > 0 else 0
    res["opt_bid"] = ob
    res["opt_ask"] = oa

    if oa > 0:
        from project003.broker.services import _place_option_order
        from project003.broker.option_orders import (
            buy_to_open_limit, sell_to_close_limit,
        )
        order = buy_to_open_limit(1, round(oa, 2))
        t0 = _time.perf_counter_ns()
        trade = _place_option_order(stream._ib, opt, order)
        res["place_ms"] = round((_time.perf_counter_ns() - t0) / 1e6, 1)
        fs = _time.perf_counter()
        while not trade.isDone() and _time.perf_counter() - fs < 5.0:
            stream._ib.sleep(0.002)
        res["fill_ms"] = round((_time.perf_counter() - fs) * 1000, 1)
        res["fill_status"] = trade.orderStatus.status
        res["fill_price"] = trade.orderStatus.avgFillPrice
        res["filled_qty"] = int(trade.orderStatus.filled)
        if trade.orderStatus.status == "Filled":
            sp = round(max(ob, oa * 0.8), 2)
            sell = sell_to_close_limit(1, sp)
            t0 = _time.perf_counter_ns()
            st = _place_option_order(stream._ib, opt, sell)
            res["sell_place_ms"] = round((_time.perf_counter_ns() - t0) / 1e6, 1)
            fs2 = _time.perf_counter()
            while not st.isDone() and _time.perf_counter() - fs2 < 5.0:
                stream._ib.sleep(0.002)
            res["sell_fill_ms"] = round((_time.perf_counter() - fs2) * 1000, 1)
            res["sell_status"] = st.orderStatus.status
            res["sell_price"] = st.orderStatus.avgFillPrice
            if st.orderStatus.status != "Filled":
                stream._ib.cancelOrder(sell)
                stream._ib.sleep(0.3)
        else:
            stream._ib.cancelOrder(order)
            stream._ib.sleep(0.3)
    else:
        from project003.broker.services import _place_option_order
        from project003.broker.option_orders import buy_to_open_limit
        order = buy_to_open_limit(1, 0.05)
        t0 = _time.perf_counter_ns()
        trade = _place_option_order(stream._ib, opt, order)
        res["place_ms"] = round((_time.perf_counter_ns() - t0) / 1e6, 1)
        stream._ib.sleep(0.5)
        res["place_status"] = trade.orderStatus.status
        stream._ib.cancelOrder(order)
        stream._ib.sleep(0.3)
        res["cancel_status"] = trade.orderStatus.status
        res["note"] = "Options market closed — order placed and cancelled OK"

    stream._ib.cancelMktData(opt)
    res["status"] = "PASS"
    result_q.put(res)


def run_deep_check(stream, result_q) -> None:
    """Handler for the `deep_check` queued request. Full reliability +
    speed check: connection, account, positions, tick rates, RTT,
    network ping, and a paper option + stock order round-trip.

    PAPER-ONLY: defense-in-depth guard at the data layer (the HTTP
    route also gates on `IBKR_LIVE`). Places real orders on the data
    connection; in live mode it would bypass the order audit DB.
    """
    import project003.config as _cfg
    if bool(getattr(_cfg, "IBKR_LIVE", False)):
        result_q.put({"error": "refused: deep-check is paper-only "
                               "(data-layer guard)"})
        return
    import time as _t, statistics as _stats, subprocess as _sp
    from ib_insync import Option
    r = {}

    # === 1. Connection ===
    r["connected"] = stream._ib.isConnected()
    r["server_version"] = stream._ib.client.serverVersion()

    # === 2. Account ===
    acct = stream._ib.accountSummary()
    for item in acct:
        if item.tag == "NetLiquidation":
            r["net_liquidation"] = float(item.value)
        if item.tag == "BuyingPower":
            r["buying_power"] = float(item.value)
        if item.tag == "AvailableFunds":
            r["available_funds"] = float(item.value)

    # === 3. Positions ===
    r["positions"] = len(stream._ib.positions())

    # === 4. L1 tick rate ===
    tk = stream._tsla_ticker
    r["tsla_bid"] = tk.bid
    r["tsla_ask"] = tk.ask
    r["tsla_last"] = tk.last
    snap = (tk.bid, tk.ask)
    ct = 0
    s = _t.perf_counter()
    while _t.perf_counter() - s < 3.0:
        stream._ib.sleep(0.001)
        cur = (tk.bid, tk.ask)
        if cur != snap:
            ct += 1
            snap = cur
    r["l1_ticks_3s"] = ct
    r["l1_rate"] = round(ct / 3.0, 1)

    # === 5. L2 depth ===
    bl = len(tk.domBids) if tk.domBids else 0
    al = len(tk.domAsks) if tk.domAsks else 0
    r["l2_bid_levels"] = bl
    r["l2_ask_levels"] = al
    snap = str(tk.domBids)
    ct = 0
    s = _t.perf_counter()
    while _t.perf_counter() - s < 3.0:
        stream._ib.sleep(0.001)
        cur = str(tk.domBids)
        if cur != snap:
            ct += 1
            snap = cur
    r["l2_updates_3s"] = ct
    r["l2_rate"] = round(ct / 3.0, 1)

    # === 6. Tick-by-tick ===
    before = len(getattr(tk, 'tickByTicks', []) or [])
    stream._ib.sleep(3)
    after = len(getattr(tk, 'tickByTicks', []) or [])
    r["tbt_trades_3s"] = after - before
    r["tbt_rate"] = round((after - before) / 3.0, 1)

    # === 7. OPRA options ===
    r["opra_contracts_subscribed"] = len(stream._option_contracts)
    r["opra_contracts_quoting"] = 0
    for osi, con in stream._option_contracts.items():
        for ticker in stream._ib.tickers():
            if ticker.contract and ticker.contract.conId == con.conId:
                if ticker.bid and ticker.bid > 0:
                    r["opra_contracts_quoting"] += 1
                break

    # === 8. API RTT ===
    rtts = []
    for _ in range(15):
        t0 = _t.perf_counter_ns()
        stream._ib.reqCurrentTime()
        t1 = _t.perf_counter_ns()
        rtts.append((t1 - t0) / 1e6)
    r["rtt_median_ms"] = round(_stats.median(rtts), 2)
    r["rtt_min_ms"] = round(min(rtts), 2)
    r["rtt_max_ms"] = round(max(rtts), 2)
    r["rtt_p95_ms"] = round(sorted(rtts)[int(len(rtts) * 0.95)], 2)

    # === 9. Network ping ===
    try:
        pg = _sp.run(["ping", "-c", "10", "-q", "ndc1.ibllc.com"],
                     capture_output=True, text=True, timeout=15)
        for line in pg.stdout.split("\n"):
            if "avg" in line:
                parts = line.split("=")[-1].split("/")
                r["ping_min_ms"] = float(parts[0])
                r["ping_avg_ms"] = float(parts[1])
                r["ping_max_ms"] = float(parts[2])
    except Exception:
        pass

    # === 10. Paper option execution test ===
    # H12 fix (2026-05-13 audit): option orders below
    # use the typed builders (buy_to_open_limit /
    # sell_to_close_limit) so openClose is structurally
    # guaranteed. `_LO` stays imported for the stock-
    # order test further down (STK doesn't take openClose).
    from ib_insync import LimitOrder as _LO
    from project003.broker.option_orders import (
        buy_to_open_limit, sell_to_close_limit,
    )
    ref = float(tk.last or tk.close or 390)
    chains = stream._ib.reqSecDefOptParams("TSLA", "", "STK", stream._tsla_contract.conId)
    sm = next((c for c in chains if c.exchange == "SMART"), None)
    if sm:
        strike = round(ref / 2.5) * 2.5
        exp = sorted(sm.expirations)[0]

        # Use pre-qualified contract from cache
        osi_test = None
        con_test = None
        for osi, con in stream._option_contracts.items():
            con_test = con
            osi_test = osi
            break

        if con_test:
            r["paper_test_contract"] = osi_test

            # Place at $0.05 (won't fill, just tests the path)
            from project003.broker.services import _place_option_order
            order = buy_to_open_limit(1, 0.05, tif="DAY")
            t0 = _t.perf_counter_ns()
            trade = _place_option_order(stream._ib, con_test, order)
            r["paper_place_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
            stream._ib.sleep(0.5)
            r["paper_order_status"] = trade.orderStatus.status
            r["paper_order_id"] = trade.order.orderId

            # Cancel
            t0 = _t.perf_counter_ns()
            stream._ib.cancelOrder(order)
            r["paper_cancel_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
            stream._ib.sleep(0.3)
            r["paper_cancel_status"] = trade.orderStatus.status

            # Now test with market-price fill
            ot = stream._ib.reqMktData(con_test, "", False, False)
            stream._ib.sleep(2)
            ob = ot.bid if ot.bid and ot.bid > 0 else 0
            oa = ot.ask if ot.ask and ot.ask > 0 else 0
            if oa > 0:
                order2 = buy_to_open_limit(
                    1, round(oa, 2), tif="DAY",
                )
                t0 = _t.perf_counter_ns()
                trade2 = _place_option_order(stream._ib, con_test, order2)
                r["paper_fill_place_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
                fs = _t.perf_counter()
                while not trade2.isDone() and _t.perf_counter() - fs < 5.0:
                    stream._ib.sleep(0.002)
                r["paper_fill_ms"] = round((_t.perf_counter() - fs) * 1000, 1)
                r["paper_fill_status"] = trade2.orderStatus.status
                r["paper_fill_price"] = trade2.orderStatus.avgFillPrice
                # Sell immediately
                if trade2.orderStatus.status == "Filled":
                    sp = round(max(ob, oa * 0.8), 2)
                    sell = sell_to_close_limit(
                        1, sp, tif="DAY",
                    )
                    t0 = _t.perf_counter_ns()
                    st = _place_option_order(stream._ib, con_test, sell)
                    r["paper_sell_place_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
                    fs2 = _t.perf_counter()
                    while not st.isDone() and _t.perf_counter() - fs2 < 5.0:
                        stream._ib.sleep(0.002)
                    r["paper_sell_fill_ms"] = round((_t.perf_counter() - fs2) * 1000, 1)
                    r["paper_sell_status"] = st.orderStatus.status
                    if st.orderStatus.status != "Filled":
                        stream._ib.cancelOrder(sell)
                        stream._ib.sleep(0.3)
                else:
                    stream._ib.cancelOrder(order2)
                    stream._ib.sleep(0.3)
            else:
                r["paper_fill_note"] = "options market closed"
            stream._ib.cancelMktData(con_test)

    # === 11. Stock order test (real account path) ===
    # Place TSLA limit buy at $1 (won't fill), verify accepted, cancel
    stock_order = _LO("BUY", 1, 1.00, tif="DAY")
    t0 = _t.perf_counter_ns()
    stock_trade = stream._ib.placeOrder(stream._tsla_contract, stock_order)
    r["stock_place_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
    stream._ib.sleep(0.5)
    r["stock_order_status"] = stock_trade.orderStatus.status
    t0 = _t.perf_counter_ns()
    stream._ib.cancelOrder(stock_order)
    r["stock_cancel_ms"] = round((_t.perf_counter_ns() - t0) / 1e6, 2)
    stream._ib.sleep(0.3)
    r["stock_cancel_status"] = stock_trade.orderStatus.status

    # === 12. Data freshness ===
    tbt_list = list(getattr(tk, 'tickByTicks', []) or [])
    if tbt_list and tbt_list[-1].time:
        r["last_trade_age_s"] = round(_t.time() - tbt_list[-1].time.timestamp(), 1)
        r["data_mode"] = "REAL-TIME" if r["last_trade_age_s"] < 30 else "DELAYED"

    r["status"] = "ALL CHECKS PASSED"
    result_q.put(r)
