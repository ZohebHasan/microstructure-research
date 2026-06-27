#!/usr/bin/env python3
"""Emergency manual close — bypasses the model layer entirely and
sends a sell order directly through ib_insync to close a known
position. Use only when the normal exit path is stuck."""
from __future__ import annotations
import sys
import time

OSI = "TSLA260515P00425000"
QTY = 1


def main():
    # Force LIVE mode + a fresh clientId so we don't collide with the
    # running trading-server (which holds port 4001 + a low clientId).
    import project003.config as cfg
    cfg.IBKR_LIVE = True
    cfg.IBKR_CLIENT_ID_TRADING_LIVE = 77  # standalone, won't collide
    cfg.IBKR_CLIENT_ID_TRADING = 77
    cfg.IBKR_CLIENT_ID_STREAM = 78
    from project003.broker.services import _ib_call, _get_ib_client
    from ib_insync import Option, MarketOrder, LimitOrder

    def _close():
        ib = _get_ib_client()
        # First: get a fresh look at positions to confirm we're closing
        # the right thing.
        positions = list(ib.positions())
        target = None
        for p in positions:
            c = p.contract
            local = (getattr(c, "localSymbol", "") or "").replace(" ", "")
            if local == OSI and int(p.position) > 0:
                target = p
                break
        if target is None:
            print(f"  ✗ position {OSI} not found at IBKR")
            return False
        print(f"  ✓ confirmed position: {OSI} qty={int(target.position)}")

        # Cancel ALL working orders on this contract first so we don't
        # collide with a stale unfilled exit.
        for trade in list(ib.openTrades()):
            tc = trade.contract
            tlocal = (getattr(tc, "localSymbol", "") or "").replace(" ", "")
            if tlocal == OSI:
                try:
                    ib.cancelOrder(trade.order)
                    print(f"  cancelled order {trade.order.orderId} on {OSI}")
                except Exception as e:
                    print(f"  cancel failed: {e}")
        ib.sleep(1.5)

        # Place marketable limit at well-below-bid to ensure fill.
        # Probe current bid/ask first.
        contract = target.contract
        ib.qualifyContracts(contract)
        ticker = ib.reqMktData(contract, "", False, False)
        ib.sleep(2.0)
        bid = float(ticker.bid or 0)
        ask = float(ticker.ask or 0)
        last = float(ticker.last or 0)
        print(f"  market: bid={bid} ask={ask} last={last}")

        # SELL at the bid — most aggressive marketable limit. If bid is
        # 0 / nan, fall back to half of the previously observed mid.
        if bid > 0:
            limit_px = round(bid * 0.9, 2)  # 10% below bid → instant fill
        else:
            limit_px = 0.05
        print(f"  placing SELL LMT {QTY} @ ${limit_px}")
        order = LimitOrder("SELL", QTY, limit_px, tif="DAY",
                            outsideRth=False)
        trade = ib.placeOrder(contract, order)

        # Wait up to 20s for the fill.
        deadline = time.time() + 20
        while time.time() < deadline:
            ib.sleep(0.5)
            status = trade.orderStatus.status
            filled = trade.orderStatus.filled
            print(f"    status={status} filled={filled}")
            if status == "Filled":
                print(f"  ✓ FILLED {filled} @ avg ${trade.orderStatus.avgFillPrice}")
                return True
            if status in ("Cancelled", "ApiCancelled", "Inactive"):
                print(f"  ✗ order ended {status}")
                return False
        print("  ✗ timeout waiting for fill")
        return False

    try:
        ok = _ib_call(_close, _timeout=60.0)
        if ok:
            # Re-verify
            time.sleep(2)
            def _verify():
                ib = _get_ib_client()
                for p in ib.positions():
                    local = (getattr(p.contract, "localSymbol", "") or "").replace(" ", "")
                    if local == OSI and int(p.position) != 0:
                        return int(p.position)
                return 0
            remaining = _ib_call(_verify, _timeout=10.0)
            print(f"\nPOST-CLOSE: remaining qty at IBKR = {remaining}")
            return 0 if remaining == 0 else 1
        return 1
    except Exception as e:
        print(f"emergency_close raised: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
