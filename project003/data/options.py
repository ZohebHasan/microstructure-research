"""
Option chain fetcher and candidate builder.

Uses IBKR TWS API via the L2 stream's IB connection for all market data.
Builds OptionCandidate objects for the scoring engine.
"""
import datetime
from zoneinfo import ZoneInfo

from project003.config import SYMBOL
from project003.shared.scoring import OptionCandidate

ET = ZoneInfo("America/New_York")


def _get_l2():
    from project003.data.l2_stream import get_l2_stream
    return get_l2_stream()


def get_tsla_price() -> dict:
    """Get current TSLA bid/ask/mid from IBKR L1 (cached in market_stream)."""
    try:
        from project003.data import market_stream
        with market_stream._lock:
            bid = market_stream.state.get("tsla_bid") or 0
            ask = market_stream.state.get("tsla_ask") or 0
        if bid > 0 and ask > 0:
            return {"bid": float(bid), "ask": float(ask), "mid": (bid + ask) / 2}
    except Exception:
        pass
    return {"bid": 0, "ask": 0, "mid": 0}


def _yahoo_closes() -> tuple[float, float]:
    """Fetch last two completed regular-session closes from Yahoo Finance.
    Returns (prev_close, regular_close) where:
    - After 4 PM: prev_close = yesterday, regular_close = today
    - Before 4 PM: prev_close = yesterday, regular_close = 0 (session not done)
    """
    import urllib.request
    import json
    url = "https://query1.finance.yahoo.com/v8/finance/chart/TSLA?range=5d&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    resp = urllib.request.urlopen(req, timeout=10)
    data = json.loads(resp.read())
    result = data["chart"]["result"][0]
    timestamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    now_et = datetime.datetime.now(ET)
    today = now_et.date()
    market_closed = now_et.hour >= 16
    completed = []
    for ts, c in zip(timestamps, closes):
        if c is None:
            continue
        bar_date = datetime.datetime.fromtimestamp(ts, tz=ET).date()
        if bar_date < today or (bar_date == today and market_closed):
            completed.append(float(c))
    # Before 4 PM ET: completed[-1] is the most recent completed session
    # (yesterday). After 4 PM ET: completed[-1] is today's close,
    # completed[-2] is yesterday.
    if market_closed and len(completed) >= 2:
        return completed[-2], completed[-1]
    if len(completed) >= 1:
        return completed[-1], 0.0
    return 0.0, 0.0


# Module-level flag the rest of the system uses to know whether the live
# prev_close came from IBKR (primary) or Yahoo (fallback). Surfaced via the
# /api/stream endpoint so the UI can render a banner when source == "yahoo".
prev_close_source: str = "none"


def get_previous_close() -> float:
    """Get most recent completed regular-session close.

    IBKR primary. Yahoo is a fallback for transient IBKR outages — when
    it fires, we raise a WARN alert (surfaced on the UI via /api/alerts)
    AND set `prev_close_source = "yahoo"`. This keeps the system resilient
    to brief IBKR hiccups while making the fallback impossible to miss.
    """
    global prev_close_source
    try:
        ibkr = _get_l2().request_previous_close()
        if ibkr > 0:
            print(f"[PREV_CLOSE] IBKR: ${ibkr:.2f}")
            prev_close_source = "ibkr"
            return ibkr
        print("[PREV_CLOSE] IBKR returned 0 — trying Yahoo fallback")
    except Exception as e:
        print(f"[PREV_CLOSE] IBKR failed: {e}")

    try:
        prev, _ = _yahoo_closes()
        if prev > 0:
            try:
                from project003 import reliability
                reliability.alert(
                    "WARN",
                    "prev_close",
                    "IBKR unavailable — prev_close served from Yahoo fallback",
                    prev_close=round(prev, 2),
                )
            except Exception:
                pass
            prev_close_source = "yahoo"
            return prev
    except Exception as e:
        print(f"[PREV_CLOSE] Yahoo fallback failed: {e}")

    prev_close_source = "none"
    return 0.0


def _ibkr_session_closes() -> tuple[float, float]:
    """Get (prev_close, regular_close) from IBKR historical bars.
    Uses the L2 stream's request queue (waits for connection)."""
    import queue
    ibkr = _get_l2()
    if not ibkr._wait_connected(20):
        return 0.0, 0.0
    result_q = queue.Queue()
    ibkr._pending_requests.append(("session_closes", {}, result_q))
    try:
        return result_q.get(timeout=15)
    except queue.Empty:
        print("[SESSION] IBKR: timed out")
        return 0.0, 0.0


def get_session_closes() -> tuple[float, float]:
    """Get (prev_close, regular_close) for session change display.
    After 4 PM: prev = day before today, regular = today's close.
    Before 4 PM: prev = yesterday's close, regular = 0.
    Mirrors get_previous_close: IBKR primary, Yahoo fallback with WARN alert.
    """
    try:
        prev, regular = _ibkr_session_closes()
        if prev > 0:
            print(f"[SESSION] IBKR: prev=${prev:.2f}, regular=${regular:.2f}")
            return prev, regular
        print("[SESSION] IBKR returned 0 — trying Yahoo fallback")
    except Exception as e:
        print(f"[SESSION] IBKR failed: {e}")

    try:
        prev, regular = _yahoo_closes()
        if prev > 0:
            try:
                from project003 import reliability
                reliability.alert(
                    "WARN",
                    "session_closes",
                    "IBKR unavailable — session_closes served from Yahoo fallback",
                    prev_close=round(prev, 2),
                    regular_close=round(regular, 2),
                )
            except Exception:
                pass
            return prev, regular
    except Exception as e:
        print(f"[SESSION] Yahoo fallback failed: {e}")
    return 0.0, 0.0


def detect_direction(current_mid: float, prev_close: float) -> str:
    gap_pct = ((current_mid - prev_close) / prev_close) * 100
    return "long" if gap_pct >= 0 else "short"


def _parse_osi_strike(osi_symbol: str) -> float:
    return int(osi_symbol[-8:]) / 1000


def _parse_osi_type(osi_symbol: str) -> str:
    return "call" if osi_symbol[-9] == "C" else "put"


def _parse_osi_expiry(osi_symbol: str) -> str:
    i = 0
    while i < len(osi_symbol) and osi_symbol[i].isalpha():
        i += 1
    date_str = osi_symbol[i : i + 6]
    yy, mm, dd = date_str[:2], date_str[2:4], date_str[4:6]
    return f"20{yy}-{mm}-{dd}"


def get_expiration_date() -> datetime.date:
    """Get the right expiration via L2 stream's IB connection."""
    result = _get_l2().request_expiration_date()
    if result is None:
        raise RuntimeError("No TSLA option expirations found within 5 days")
    return result


def fetch_candidates(
    direction: str,
    expiration: datetime.date,
    tsla_mid: float,
    num_strikes: int = 3,
) -> list[OptionCandidate]:
    """Fetch near-ATM/OTM option candidates from IBKR via L2 stream."""
    opt_type = "call" if direction == "long" else "put"
    chain = _get_l2().request_option_chain(expiration, opt_type)

    if not chain:
        return []

    raw = []
    for contract in chain:
        strike = float(contract.strike)
        if direction == "long":
            distance = strike - tsla_mid
        else:
            distance = tsla_mid - strike
        if -2 <= distance <= 5:
            raw.append((contract, strike, distance))

    raw.sort(key=lambda x: abs(x[2]))
    selected = raw[:num_strikes]

    if not selected:
        return []

    candidates = []
    for contract, strike, _dist in selected:
        right = contract.right
        exp_str = contract.lastTradeDateOrContractMonth
        if len(exp_str) == 8:
            exp_short = exp_str[2:]
        else:
            exp_short = exp_str
        strike_int = int(contract.strike * 1000)
        osi_symbol = f"{SYMBOL}{exp_short}{right}{strike_int:08d}"

        # Use cached live quotes if available
        bid = ask = 0
        try:
            from project003.data import market_stream
            with market_stream._option_quotes_lock:
                q = market_stream._option_quotes.get(osi_symbol)
            if q:
                bid = q["bid"]
                ask = q["ask"]
        except Exception:
            pass

        if ask <= 0:
            continue

        mid = (bid + ask) / 2
        spread = ask - bid

        candidates.append(
            OptionCandidate(
                osi_symbol=osi_symbol,
                strike=strike,
                option_type=opt_type,
                expiration=str(expiration),
                bid=bid,
                ask=ask,
                mid=mid,
                spread=spread,
                spread_pct=(spread / mid * 100) if mid > 0 else 999,
                volume=0,
                open_interest=0,
                delta=None,
                gamma=None,
                theta=None,
                iv=None,
            )
        )

    return candidates
