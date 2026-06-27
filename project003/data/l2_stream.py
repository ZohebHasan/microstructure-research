"""IBKR data stream — L1 quotes, L2 depth, and options via IB Gateway.

Replaces Alpaca SIP/OPRA WebSocket for all market data. Provides:
  1. TSLA L1 — real-time bid/ask/last from NASDAQ direct feed
  2. TSLA L2 — 20-level order book depth (NASDAQ TotalView)
  3. TSLA trades — tick-by-tick for volume classification
  4. Option quotes — real-time bid/ask for active option chain
  5. Book Pressure Score — computed from L2 depth

IBKR is the sole data and execution provider — no Alpaca dependency.

Requires: IB Gateway running on port 4001 (live) or 4002 (paper)
"""
from __future__ import annotations

import math
import threading
import time
import traceback
from collections import defaultdict, deque
from typing import Optional, Callable

# Re-exported so existing call-sites continue to resolve.
from project003.data.book import BookLevel, OrderBook  # noqa: F401
from project003.data.osi import osi_to_ibkr_params  # noqa: F401

# ── Configuration ────────────────────────────────────────────

IB_HOST = "127.0.0.1"
IB_PORT_PAPER = 4002
IB_PORT_LIVE = 4001
# Per-mode clientIds — paper and live data feeds register as separate
# IB clients so the broker tracks them independently.
def _resolved_client_id() -> int:
    try:
        import project003.config as _cfg
        if bool(getattr(_cfg, "IBKR_LIVE", False)):
            return int(getattr(_cfg, "IBKR_CLIENT_ID_STREAM_LIVE", 11))
        return int(getattr(_cfg, "IBKR_CLIENT_ID_STREAM_PAPER", 10))
    except Exception:
        return 10
# Backwards-compat: any code still reading the module-level constant gets
# the paper-mode default. The streaming connect path always re-resolves.
IB_CLIENT_ID = 10


# ── IBKR Data Stream ────────────────────────────────────────

class L2Stream:
    """Full IBKR data provider: L1 quotes, L2 depth, option quotes.

    Callbacks:
      - stock_callbacks:  fn(price, bid, ask, ts)     — every TSLA quote update
      - trade_callbacks:  fn(price, size, ts)          — every TSLA trade print
      - option_callbacks: fn(osi, bid, ask, last, ts)  — every option quote update
      - l2_callbacks:     fn(book_snapshot)             — every L2 depth update
    """

    def __init__(self, paper: bool = False):
        # Note: `paper` is the boot-time hint; the actual port is re-read from
        # project003.config.IBKR_LIVE on every reconnect so that the runtime
        # mode toggle (/api/system/mode) takes effect without restarting.
        self._paper = paper
        self._ib = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._connected = False
        self._read_only_mode = False  # set True by IBKR Error 321
        self._book = OrderBook()
        self._lock = threading.Lock()
        self._status = "disconnected"

        # ── Callbacks ──
        self._l2_callbacks: list[Callable] = []
        self._stock_callbacks: list[Callable] = []
        self._trade_callbacks: list[Callable] = []
        self._option_callbacks: list[Callable] = []

        # ── Pressure engine state ──
        self._pressure_score: float = 0.0
        self._pressure_details: dict = {}
        self._depth_history: deque = deque(maxlen=60)
        self._absorption_bid: float = 0.0
        self._absorption_ask: float = 0.0
        self._last_best_bid: float = 0.0
        self._last_best_ask: float = 0.0
        self._last_bid_size: int = 0
        self._last_ask_size: int = 0
        self._absorption_decay_ts: float = 0.0
        self._level_first_seen: dict[float, float] = {}
        self._level_sizes: dict[float, deque] = defaultdict(lambda: deque(maxlen=10))
        self._session_volume: int = 0
        self._volume_window: deque = deque(maxlen=300)
        self._spread_history: deque = deque(maxlen=30)

        # ── Option subscription state ──
        self._option_contracts: dict = {}       # osi → qualified IB Contract
        self._option_tickers: dict = {}         # conId → osi (reverse map)
        self._pending_option_symbols: list = [] # symbols to subscribe on next cycle
        self._option_sub_lock = threading.Lock()

        # ── L1 state ──
        self._tsla_contract = None
        self._tsla_depth_contract = None
        self._tsla_ticker = None

        # ── Queued requests (processed on IB thread) ──
        self._pending_requests: list = []

        # ── L2 auto-recovery signal ──
        # Set True by services.l2_recovery (stage 1) when L2 ticks stop
        # flowing despite a healthy gateway. The streaming loop sees the
        # flag and cancels+re-issues reqMktDepth on the IB thread, where
        # it's safe.
        self._pending_resubscribe_depth: bool = False

    # ── Public API ───────────────────────────────────────────

    @property
    def book(self) -> OrderBook:
        with self._lock:
            return self._book

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def status(self) -> str:
        return self._status

    def register_callback(self, fn: Callable) -> None:
        """L2 depth callback: fn(book_snapshot)."""
        self._l2_callbacks.append(fn)

    def register_stock_callback(self, fn: Callable) -> None:
        """TSLA quote callback: fn(price, bid, ask, ts)."""
        self._stock_callbacks.append(fn)

    def register_trade_callback(self, fn: Callable) -> None:
        """TSLA trade callback: fn(price, size, ts)."""
        self._trade_callbacks.append(fn)

    def register_option_callback(self, fn: Callable) -> None:
        """Option quote callback: fn(osi, bid, ask, last, ts)."""
        self._option_callbacks.append(fn)

    def snapshot(self) -> dict:
        with self._lock:
            snap = self._book.snapshot()
        snap["pressure"] = round(self._pressure_score, 1)
        snap["pressure_details"] = self._pressure_details
        return snap

    def add_trade_volume(self, size: int) -> None:
        now = time.time()
        self._volume_window.append((now, size))
        self._session_volume += size

    def subscribe_options(self, osi_symbols: list[str]) -> None:
        """Queue option symbols for subscription. Called from market_stream."""
        with self._option_sub_lock:
            self._pending_option_symbols = list(osi_symbols)

    def unsubscribe_all_options(self) -> None:
        """Cancel all option data subscriptions."""
        with self._option_sub_lock:
            self._pending_option_symbols = []
        if self._ib and self._connected:
            try:
                for contract in self._option_contracts.values():
                    try:
                        self._ib.cancelMktData(contract)
                    except Exception:
                        pass
            except Exception:
                pass
        self._option_contracts.clear()
        self._option_tickers.clear()

    # ── Pressure computation (unchanged) ─────────────────────

    def _compute_pressure(self) -> tuple[float, dict]:
        book = self._book
        if not book.bids or not book.asks:
            return 0.0, {}

        bb, ba = book.best_bid(), book.best_ask()
        if not bb or not ba or bb.price <= 0:
            return 0.0, {}

        mid = (bb.price + ba.price) / 2
        now = time.time()

        # 1. Distance-weighted imbalance
        weighted_bid = 0.0
        weighted_ask = 0.0
        for price, level in book.bids.items():
            dist_pct = abs(mid - price) / mid * 100
            weight = math.exp(-3.0 * dist_pct)
            persistence = self._level_persistence_factor(price, now)
            weighted_bid += level.size * weight * persistence
        for price, level in book.asks.items():
            dist_pct = abs(price - mid) / mid * 100
            weight = math.exp(-3.0 * dist_pct)
            persistence = self._level_persistence_factor(price, now)
            weighted_ask += level.size * weight * persistence

        total_weighted = weighted_bid + weighted_ask
        if total_weighted == 0:
            return 0.0, {}
        imb_score = (weighted_bid / total_weighted - 0.5) * 200

        # 2. Absorption
        absorption_score = self._compute_absorption(bb, ba, now)

        # 3. Walls
        wall_score = self._compute_wall_score(book, mid, now)

        # 4. Velocity
        self._depth_history.append((now, weighted_bid, weighted_ask))
        vel_score = self._compute_velocity(now, weighted_bid, weighted_ask)

        # 5. Spread
        spread_bps = book.spread_bps()
        self._spread_history.append((now, spread_bps))
        spread_score = self._compute_spread_score(spread_bps, now)

        score = (
            imb_score * 0.35 +
            absorption_score * 0.25 +
            wall_score * 0.15 +
            vel_score * 0.15 +
            spread_score * 0.10
        )
        score = max(min(score, 100), -100)

        details = {
            "imbalance": round(imb_score, 1),
            "absorption": round(absorption_score, 1),
            "walls": round(wall_score, 1),
            "velocity": round(vel_score, 1),
            "spread": round(spread_score, 1),
            "spread_bps": round(spread_bps, 1),
            "bid_wall": None,
            "ask_wall": None,
        }
        threshold = self._adaptive_wall_threshold()
        bw = self._find_wall(book.bids, threshold)
        aw = self._find_wall(book.asks, threshold)
        if bw:
            details["bid_wall"] = {"price": bw.price, "size": bw.size}
        if aw:
            details["ask_wall"] = {"price": aw.price, "size": aw.size}

        return score, details

    def _level_persistence_factor(self, price: float, now: float) -> float:
        first_seen = self._level_first_seen.get(price)
        if first_seen is None:
            return 0.3
        age = now - first_seen
        if age >= 5.0:
            return 1.0
        if age <= 0.5:
            return 0.3
        return 0.3 + 0.7 * (age - 0.5) / 4.5

    def _compute_absorption(self, bb: BookLevel, ba: BookLevel, now: float) -> float:
        if now - self._absorption_decay_ts > 1.0:
            self._absorption_bid *= 0.8
            self._absorption_ask *= 0.8
            self._absorption_decay_ts = now

        if bb.price == self._last_best_bid and bb.price > 0:
            if self._last_bid_size > 0 and bb.size >= self._last_bid_size * 0.8:
                if max(self._last_bid_size - bb.size, 0) == 0 and self._last_bid_size > 50:
                    self._absorption_bid += self._last_bid_size * 0.1
        else:
            self._absorption_bid *= 0.5

        if ba.price == self._last_best_ask and ba.price > 0:
            if self._last_ask_size > 0 and ba.size >= self._last_ask_size * 0.8:
                if max(self._last_ask_size - ba.size, 0) == 0 and self._last_ask_size > 50:
                    self._absorption_ask += self._last_ask_size * 0.1
        else:
            self._absorption_ask *= 0.5

        self._last_best_bid = bb.price
        self._last_best_ask = ba.price
        self._last_bid_size = bb.size
        self._last_ask_size = ba.size

        bid_abs = min(self._absorption_bid, 5000)
        ask_abs = min(self._absorption_ask, 5000)
        total = bid_abs + ask_abs
        if total > 0:
            return max(min((bid_abs / total - 0.5) * 200, 100), -100)
        return 0.0

    def _adaptive_wall_threshold(self) -> int:
        now = time.time()
        cutoff = now - 60
        recent_vol = sum(sz for ts, sz in self._volume_window if ts > cutoff)
        if recent_vol < 10_000:
            return 300
        elif recent_vol < 100_000:
            return 500
        elif recent_vol < 500_000:
            return 1000
        return 2000

    def _find_wall(self, levels: dict, min_size: int) -> Optional[BookLevel]:
        walls = [l for l in levels.values() if l.size >= min_size]
        return max(walls, key=lambda l: l.size) if walls else None

    def _compute_wall_score(self, book: OrderBook, mid: float, now: float) -> float:
        threshold = self._adaptive_wall_threshold()
        score = 0.0
        bw = self._find_wall(book.bids, threshold)
        if bw and mid > 0:
            dist_pct = (mid - bw.price) / mid * 100
            if dist_pct < 1.0:
                score += max(0, 1.0 - dist_pct) * min(bw.size / threshold, 5.0) * self._level_persistence_factor(bw.price, now) * 20
        aw = self._find_wall(book.asks, threshold)
        if aw and mid > 0:
            dist_pct = (aw.price - mid) / mid * 100
            if dist_pct < 1.0:
                score -= max(0, 1.0 - dist_pct) * min(aw.size / threshold, 5.0) * self._level_persistence_factor(aw.price, now) * 20
        return max(min(score, 100), -100)

    def _compute_velocity(self, now: float, w_bid: float, w_ask: float) -> float:
        if len(self._depth_history) < 5:
            return 0.0
        total_now = w_bid + w_ask
        if total_now == 0:
            return 0.0
        ratio_now = w_bid / total_now
        score = 0.0
        for target, scale in [(now - 5.0, 300), (now - 10.0, 200)]:
            for ts, hb, ha in self._depth_history:
                ht = hb + ha
                if ht > 0 and ts <= target:
                    score += (ratio_now - hb / ht) * scale
                    break
        return max(min(score, 100), -100)

    def _compute_spread_score(self, spread_bps: float, now: float) -> float:
        if spread_bps <= 3:
            base = 30
        elif spread_bps <= 10:
            base = 0
        elif spread_bps <= 30:
            base = -30
        else:
            base = -60
        direction = 0.0
        if len(self._spread_history) >= 5:
            for ts, sp in self._spread_history:
                if ts <= now - 10.0 and sp > 0:
                    direction = -(spread_bps - sp) / sp * 100
                    break
        return max(min(base * 0.6 + max(min(direction, 40), -40) * 0.4, 100), -100)

    def _update_level_tracking(self, now: float) -> None:
        current = set(self._book.bids.keys()) | set(self._book.asks.keys())
        for price in current:
            if price not in self._level_first_seen:
                self._level_first_seen[price] = now
            level = self._book.bids.get(price) or self._book.asks.get(price)
            if level:
                self._level_sizes[price].append((now, level.size))
        for p in [p for p in self._level_first_seen if p not in current]:
            del self._level_first_seen[p]
            self._level_sizes.pop(p, None)

    # ── Connection / streaming ───────────────────────────────

    @staticmethod
    def _resolved_port() -> int:
        """Resolve the IBKR Gateway port from project003.config.IBKR_LIVE
        at call time. Live → 4001, paper → 4002."""
        try:
            import project003.config as _cfg
            return IB_PORT_LIVE if bool(getattr(_cfg, "IBKR_LIVE", False)) else IB_PORT_PAPER
        except Exception:
            return IB_PORT_PAPER

    @property
    def _port(self) -> int:
        # Backwards-compat shim — historical code reads self._port directly.
        return self._resolved_port()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="ibkr-stream")
        self._thread.start()
        print(f"[IBKR] Stream starting (port {self._port})")

    def request_reconnect(self) -> None:
        """Tear down the current IB connection. The streaming loop will see
        `_connected = False` and re-connect on the next iteration, picking up
        the current cfg.IBKR_LIVE → port mapping. Used by /api/system/mode to
        force the data feed onto the new gateway after a paper↔live swap."""
        try:
            self._disconnect()
        except Exception:
            pass

    def request_resubscribe_depth(self) -> None:
        """Signal the streaming loop to cancel+re-issue reqMktDepth on
        the IB thread. Used by the L2 auto-recovery watchdog when depth
        ticks have stopped flowing despite a healthy gateway (zombie
        subscription scenario — IBKR accepted the subscribe but isn't
        delivering ticks). See services/l2_recovery.py."""
        self._pending_resubscribe_depth = True

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._disconnect()
        print("[IBKR] Stream stopped")

    def _run(self) -> None:
        import asyncio
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            while not self._stop.is_set():
                try:
                    if not self._connected:
                        self._connect()
                    if self._connected:
                        self._process_pending_options()
                        self._process_pending_requests()
                        self._handle_pending_resubscribe_depth()
                        # Belt-and-suspenders: poll all subscribed option
                        # tickers each iteration to catch any quotes that
                        # pendingTickersEvent missed (it has been observed
                        # to drop updates for slow-quoted strikes, leaving
                        # half the chain invisible to the model).
                        self._poll_option_tickers()
                        self._ib.sleep(1)
                    else:
                        self._stop.wait(30)
                except Exception as e:
                    print(f"[IBKR] Stream error: {e}")
                    self._connected = False
                    self._status = "error"
                    self._stop.wait(30)
        finally:
            loop.close()

    def _handle_pending_resubscribe_depth(self) -> None:
        """Process a pending resubscribe-depth request (set by
        services.l2_recovery stage 1). Runs on the IB thread because
        ib_insync's cancelMktDepth + reqMktDepth must be called from
        the same thread as the rest of the IB API."""
        if not self._pending_resubscribe_depth:
            return
        self._pending_resubscribe_depth = False
        if not (self._ib and self._connected and self._tsla_depth_contract):
            print("[L2 RECOVERY] Stage 1: skipped — IB not connected or "
                  "TSLA contract not qualified")
            return
        try:
            self._ib.cancelMktDepth(self._tsla_depth_contract, isSmartDepth=False)
            self._ib.sleep(1.0)  # let IBKR fully release the cancelled subscription
            self._ib.reqMktDepth(self._tsla_depth_contract, numRows=20,
                                 isSmartDepth=False)
            print("[L2 RECOVERY] Stage 1: cancelled + re-issued reqMktDepth")
        except Exception as e:
            print(f"[L2 RECOVERY] Stage 1: depth re-subscribe failed: {e}")

    def _poll_option_tickers(self) -> None:
        """Read every subscribed option ticker's cached bid/ask and fire
        the option callbacks. Complements pendingTickersEvent which only
        fires on freshly-changed tickers — this catches the ones whose
        initial snapshot arrived but pendingTickers never re-fired them."""
        if not self._ib or not self._connected:
            return
        try:
            tickers = self._ib.tickers()
        except Exception:
            return
        now = time.time()
        for ticker in tickers:
            try:
                contract = ticker.contract
                if not contract or contract.secType != "OPT":
                    continue
                osi = self._option_tickers.get(contract.conId)
                if not osi:
                    continue
                bid = float(ticker.bid) if ticker.bid and ticker.bid > 0 else 0
                ask = float(ticker.ask) if ticker.ask and ticker.ask > 0 else 0
                if bid > 0 or ask > 0:
                    for fn in self._option_callbacks:
                        try:
                            fn(osi, bid, ask, 0.0, now)
                        except Exception:
                            pass
            except Exception:
                continue

    def _connect(self) -> None:
        try:
            from ib_insync import IB, Stock

            self._status = "connecting"
            port = self._resolved_port()           # re-read every reconnect
            base_client_id = _resolved_client_id()  # paper/live distinct ids

            # Try the primary clientId, then offset fallbacks. Same
            # zombie-clientId problem the trading client (`ib_client.py`)
            # hits: after a restart the gateway can keep the primary id
            # reserved for minutes (it's slow to notice the old socket
            # died), so every same-id retry fails identically. A fresh
            # clientId connects immediately; the zombie ages out on its
            # own. The `_run` loop's 30s wait is the outer retry; this
            # is the within-attempt clientId walk.
            candidate_ids = [base_client_id, base_client_id + 100,
                             base_client_id + 200]
            ib = None
            last_err = None
            used_id = base_client_id
            for i, cid in enumerate(candidate_ids):
                try:
                    ib = IB()
                    ib.connect(IB_HOST, port, clientId=cid, timeout=10)
                    used_id = cid
                    break
                except Exception as e:
                    last_err = e
                    try:
                        ib.disconnect()
                    except Exception:
                        pass
                    ib = None
                    print(f"[IBKR] Stream connect failed on clientId={cid}: "
                          f"{e!r}")
                    if i < len(candidate_ids) - 1:
                        time.sleep(2)
            if ib is None or not ib.isConnected():
                print(f"[IBKR] Stream connect FAILED on all clientIds "
                      f"{candidate_ids}: {last_err!r}")
                self._connected = False
                self._status = f"failed: {last_err}"
                return
            if used_id != base_client_id:
                print(f"[IBKR] Stream connected on FALLBACK clientId="
                      f"{used_id} (primary {base_client_id} was held by a "
                      f"zombie session)")
            self._ib = ib
            self._connected = True
            self._status = "connected"
            self._paper = (port == IB_PORT_PAPER)  # keep flag in sync
            print(f"[IBKR] Connected to IB Gateway on port {port} "
                  f"(clientId={used_id})")

            # Watch for Read-Only mode errors (Error 321) so the UI can warn
            # before the operator tries to place a live order. Issue 012.
            # Also watch for the competing-session error codes (1100, 1102,
            # 1300, 2110) and surface them via broker.services so a single
            # flag reflects "another IBKR session is logged in."
            self._read_only_mode = False
            _COMPETING = {321, 1100, 1102, 1300, 2110}
            def _on_error(reqId, errorCode, errorString, contract=None):
                if errorCode == 321 and "Read-Only" in (errorString or ""):
                    if not self._read_only_mode:
                        print(f"[IBKR] API in Read-Only mode — live orders will fail")
                    self._read_only_mode = True
                if errorCode in _COMPETING:
                    try:
                        import project003.broker.services as _bsvc
                        _bsvc._competing_session_state = {
                            "code": int(errorCode),
                            "message": str(errorString or ""),
                            "ts": time.time(),
                        }
                    except Exception:
                        pass
                    print(f"[IBKR] competing-session signal: code={errorCode} msg={errorString}")
                if errorCode == 322:
                    # "Duplicate ticker id" — a depth re-subscription collided
                    # with a subscription IBKR still tracked from a prior
                    # session (typically after a 1102 reconnect where data was
                    # "maintained"). Schedule an immediate cancel+resubscribe
                    # so L2 doesn't sit stale until the recovery watchdog's
                    # stopped-ticks threshold trips.
                    if not self._pending_resubscribe_depth:
                        print("[IBKR] Error 322 (duplicate ticker id) — "
                              "scheduling depth cancel+resubscribe")
                    self._pending_resubscribe_depth = True
            try:
                ib.errorEvent += _on_error
            except Exception as e:
                print(f"[IBKR] could not attach error listener: {e!r}")

            # ── Subscribe to TSLA L1 (quotes) ──
            contract = Stock("TSLA", "SMART", "USD")
            ib.qualifyContracts(contract)
            self._tsla_contract = contract

            # reqMktData for L1 quotes — genericTickList="" for basic quotes
            self._tsla_ticker = ib.reqMktData(contract, "", False, False)
            print("[IBKR] Subscribed to TSLA L1 quotes")

            # ── Subscribe to TSLA L2 (depth) — NASDAQ direct ──
            # NOT SMART depth: SMART is a multi-venue consolidation that
            # excludes NASDAQ entirely. The model trains on NASDAQ-only
            # book data (Databento XNAS.ITCH), so the live feed must be
            # NASDAQ-only too. Requires the "NASDAQ TotalView-OpenView
            # EDS" market-data subscription for off-platform/API access.
            depth_contract = Stock("TSLA", "NASDAQ", "USD")
            ib.qualifyContracts(depth_contract)
            self._tsla_depth_contract = depth_contract
            ib.reqMktDepth(depth_contract, numRows=20, isSmartDepth=False)
            print("[IBKR] Subscribed to TSLA L2 depth — NASDAQ direct (20 levels)")

            # ── Subscribe to TSLA tick-by-tick trades ──
            ib.reqTickByTickData(contract, "AllLast", numberOfTicks=0, ignoreSize=False)
            print("[IBKR] Subscribed to TSLA tick-by-tick trades")

            # ── Set up event handlers ──
            ib.pendingTickersEvent += self._on_ticker_update
            ib.updateEvent += lambda: self._process_all_depth()

            # Tick-by-tick trade handler
            def on_tick_by_tick(ticker, tbt):
                if tbt and hasattr(tbt, 'price') and tbt.price > 0:
                    size = int(getattr(tbt, 'size', 0) or 0)
                    if size > 0:
                        now = time.time()
                        self.add_trade_volume(size)
                        for fn in self._trade_callbacks:
                            try:
                                fn(tbt.price, size, now)
                            except Exception:
                                print(f"[IBKR] Trade callback error: {traceback.format_exc()}")

            # Register tick-by-tick handler on the ticker
            if hasattr(ib, 'pendingTickersEvent'):
                # ib_insync fires tickByTickAllLast through ticker object
                pass  # handled via pendingTickersEvent below

        except Exception as e:
            print(f"[IBKR] Failed to connect: {e}")
            self._connected = False
            self._status = f"failed: {e}"

    def _disconnect(self) -> None:
        if self._ib:
            try:
                self._ib.disconnect()
            except Exception:
                pass
        self._ib = None
        self._connected = False
        self._status = "disconnected"
        self._option_contracts.clear()
        self._option_tickers.clear()
        # H5 fix (2026-05-13 audit): clear cached depth + pressure on
        # disconnect. Without this, consumers (model001 ensemble,
        # market_stream._exit_engine, _compute_pressure) keep seeing
        # the last frame for the ~30 s reconnect window and trade
        # against frozen depth without any signal that it's stale.
        with self._lock:
            self._book = OrderBook()
        self._pressure_score = 0.0
        self._pressure_details = {}

    def _on_ticker_update(self, tickers) -> None:
        """Called on every ticker update — handles L1 quotes, L2 depth, options."""
        now = time.time()
        for ticker in tickers:
            contract = ticker.contract

            # ── TSLA L1 quote ──
            if contract and contract.symbol == "TSLA" and contract.secType == "STK":
                bid = float(ticker.bid) if ticker.bid and ticker.bid > 0 else 0
                ask = float(ticker.ask) if ticker.ask and ticker.ask > 0 else 0
                if bid > 0 and ask > 0:
                    mid = (bid + ask) / 2
                    for fn in self._stock_callbacks:
                        try:
                            fn(mid, bid, ask, now)
                        except Exception:
                            print(f"[IBKR] Stock callback error: {traceback.format_exc()}")

                # Check for tick-by-tick trade data
                if hasattr(ticker, 'tickByTicks') and ticker.tickByTicks:
                    for tbt in ticker.tickByTicks:
                        if hasattr(tbt, 'price') and tbt.price > 0:
                            size = int(getattr(tbt, 'size', 0) or 0)
                            if size > 0:
                                self.add_trade_volume(size)
                                for fn in self._trade_callbacks:
                                    try:
                                        fn(tbt.price, size, now)
                                    except Exception:
                                        pass
                    ticker.tickByTicks.clear()

                # Also fire trade from last/lastSize if they changed
                if hasattr(ticker, 'lastSize') and ticker.lastSize and ticker.lastSize > 0:
                    last_price = float(ticker.last) if ticker.last and ticker.last > 0 else 0
                    if last_price > 0:
                        size = int(ticker.lastSize)
                        self.add_trade_volume(size)
                        for fn in self._trade_callbacks:
                            try:
                                fn(last_price, size, now)
                            except Exception:
                                pass

            # ── L2 depth ──
            if hasattr(ticker, 'domBids') and hasattr(ticker, 'domAsks'):
                if ticker.domBids or ticker.domAsks:
                    self._update_book(ticker.domBids, ticker.domAsks)

            # ── Option quote ──
            if contract and contract.secType == "OPT":
                con_id = contract.conId
                osi = self._option_tickers.get(con_id)
                if osi:
                    bid = float(ticker.bid) if ticker.bid and ticker.bid > 0 else 0
                    ask = float(ticker.ask) if ticker.ask and ticker.ask > 0 else 0
                    last = float(ticker.last) if ticker.last and ticker.last > 0 else 0
                    if bid > 0 or ask > 0:
                        for fn in self._option_callbacks:
                            try:
                                fn(osi, bid, ask, last, now)
                            except Exception:
                                print(f"[IBKR] Option callback error: {traceback.format_exc()}")

    def _process_all_depth(self) -> None:
        if not self._ib:
            return
        for ticker in self._ib.tickers():
            if hasattr(ticker, 'domBids') and hasattr(ticker, 'domAsks'):
                if ticker.domBids or ticker.domAsks:
                    self._update_book(ticker.domBids, ticker.domAsks)

    def _update_book(self, dom_bids, dom_asks) -> None:
        now = time.time()
        with self._lock:
            self._book.bids.clear()
            if dom_bids:
                for level in dom_bids:
                    if level.price > 0 and level.size > 0:
                        self._book.bids[level.price] = BookLevel(
                            price=level.price, size=level.size,
                            count=getattr(level, 'marketMaker', 1) if hasattr(level, 'marketMaker') else 1,
                            timestamp=now,
                        )
            self._book.asks.clear()
            if dom_asks:
                for level in dom_asks:
                    if level.price > 0 and level.size > 0:
                        self._book.asks[level.price] = BookLevel(
                            price=level.price, size=level.size,
                            count=getattr(level, 'marketMaker', 1) if hasattr(level, 'marketMaker') else 1,
                            timestamp=now,
                        )
            self._book.last_update = now

        self._update_level_tracking(now)
        self._pressure_score, self._pressure_details = self._compute_pressure()

        snap = self._book.snapshot()
        snap["pressure"] = round(self._pressure_score, 1)
        snap["pressure_details"] = self._pressure_details
        for fn in self._l2_callbacks:
            try:
                fn(snap)
            except Exception:
                print(f"[IBKR] L2 callback error: {traceback.format_exc()}")

    def _process_pending_options(self) -> None:
        """Subscribe to any pending option symbols."""
        with self._option_sub_lock:
            pending = self._pending_option_symbols
            self._pending_option_symbols = []

        if not pending or not self._ib:
            return

        from ib_insync import Option

        # Cancel old subscriptions
        for contract in self._option_contracts.values():
            try:
                self._ib.cancelMktData(contract)
            except Exception:
                pass
        self._option_contracts.clear()
        self._option_tickers.clear()

        # Subscribe to new symbols.
        #
        # BATCH qualify. Per-option qualifyContracts() in a tight loop has
        # historically caused IBKR to silently drop most subscriptions —
        # only ~2-9 of 34 strikes ended up with live quotes, leading to
        # "Missing bracket above=None" thousands of times per session.
        # A fresh ib_insync client doing `qualifyContracts(*opts)` as one
        # call followed by per-option reqMktData succeeds at 34/34. So we
        # mirror that pattern: one batched qualify, then ungated reqMktData.
        contracts = []
        for osi in pending:
            try:
                params = osi_to_ibkr_params(osi)
                contracts.append((osi, Option(
                    params["symbol"],
                    params["expiry"],
                    params["strike"],
                    params["right"],
                    "SMART",
                )))
            except Exception:
                continue
        if not contracts:
            return

        try:
            self._ib.qualifyContracts(*[c for _, c in contracts])
        except Exception:
            import traceback as _tb
            _tb.print_exc()

        subscribed = 0
        for osi, contract in contracts:
            if contract.conId <= 0:
                continue
            try:
                self._ib.reqMktData(contract, "", False, False)
                self._option_contracts[osi] = contract
                self._option_tickers[contract.conId] = osi
                subscribed += 1
            except Exception:
                pass

        # Let IBKR send the initial snapshots for all 34 subscriptions
        # before we return to the streaming loop. Without this wait, the
        # rescore() loop runs against half-populated _option_quotes for
        # the first few seconds and logs "Missing bracket" until the rest
        # of the snapshots trickle in.
        try:
            self._ib.sleep(3.0)
        except Exception:
            pass

        if subscribed > 0:
            print(f"[IBKR] Subscribed to {subscribed} option contracts (batched)")


    # ── Queued requests (run on IB thread) ──────────────────────

    def _wait_connected(self, timeout: float = 30.0) -> bool:
        """Wait for IB connection before queuing a request."""
        import time
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._connected and self._ib:
                return True
            time.sleep(0.5)
        return False

    def request_previous_close(self) -> float:
        import queue
        if not self._wait_connected(20):
            print("[IBKR] request_previous_close: not connected")
            return 0.0
        result_q = queue.Queue()
        self._pending_requests.append(("prev_close", {}, result_q))
        try:
            return result_q.get(timeout=15)
        except queue.Empty:
            print("[IBKR] request_previous_close: timed out")
            return 0.0

    def request_expiration_date(self):
        import queue
        if not self._wait_connected(20):
            print("[IBKR] request_expiration_date: not connected")
            return None
        result_q = queue.Queue()
        self._pending_requests.append(("expiration", {}, result_q))
        try:
            return result_q.get(timeout=15)
        except queue.Empty:
            print("[IBKR] request_expiration_date: timed out")
            return None

    def request_option_chain(self, expiration, opt_type: str = "call"):
        import queue
        if not self._wait_connected(20):
            return []
        result_q = queue.Queue()
        self._pending_requests.append(("chain", {"expiration": expiration, "opt_type": opt_type}, result_q))
        try:
            return result_q.get(timeout=15)
        except queue.Empty:
            return []

    def _process_pending_requests(self) -> None:
        """Process queued requests on the IB thread.

        The data-path handlers (prev_close / session_closes / expiration
        / chain) live in `l2_requests`; the order-placing diagnostic
        paths (execution_test / deep_check) live in `l2_diagnostics` —
        kept out of this per-second loop because they place real orders.
        """
        from project003.data import l2_requests, l2_diagnostics

        pending = list(self._pending_requests)
        if not pending or not self._ib:
            return
        self._pending_requests = []
        print(f"[IBKR] Processing {len(pending)} queued requests")

        for req_type, params, result_q in pending:
            try:
                if req_type == "prev_close":
                    l2_requests.handle_prev_close(self, params, result_q)

                elif req_type == "session_closes":
                    l2_requests.handle_session_closes(self, params, result_q)

                elif req_type == "expiration":
                    l2_requests.handle_expiration(self, params, result_q)

                elif req_type == "chain":
                    l2_requests.handle_chain(self, params, result_q)

                elif req_type == "execution_test":
                    l2_diagnostics.run_execution_test(self, result_q)

                elif req_type == "deep_check":
                    l2_diagnostics.run_deep_check(self, result_q)

            except Exception as e:
                print(f"[IBKR] Request {req_type} failed: {e}")
                traceback.print_exc()
                result_q.put(None if req_type != "chain" else [])


    def request_execution_test(self) -> dict:
        """Run order placement test on the IB thread. Blocks until result."""
        import queue
        if not self._wait_connected(20):
            return {"error": "not connected"}
        result_q = queue.Queue()
        self._pending_requests.append(("execution_test", {}, result_q))
        try:
            return result_q.get(timeout=20)
        except queue.Empty:
            return {"error": "timed out"}

    def request_deep_check(self, timeout: float = 30.0) -> dict:
        """Full reliability + speed check on IB thread. Bounded so it
        cannot hang the caller indefinitely.
        """
        import queue
        if not self._wait_connected(10):
            return {"error": "not connected"}
        result_q = queue.Queue()
        self._pending_requests.append(("deep_check", {}, result_q))
        try:
            return result_q.get(timeout=timeout)
        except queue.Empty:
            return {"error": "timed out", "timeout_s": timeout}


# ── Singleton ────────────────────────────────────────────────

_l2_stream: Optional[L2Stream] = None


def get_l2_stream() -> L2Stream:
    global _l2_stream
    if _l2_stream is None:
        # The hint is informational; L2Stream re-reads cfg.IBKR_LIVE on
        # every (re)connect, so a runtime swap takes effect without restart.
        import project003.config as _cfg
        _l2_stream = L2Stream(paper=not bool(getattr(_cfg, "IBKR_LIVE", False)))
    return _l2_stream


def shutdown_l2_stream() -> None:
    """Fully tear down the L2 stream singleton — stop the streaming
    thread, disconnect from IB Gateway, drop every cached option contract
    + ticker, and null the singleton. The next get_l2_stream() returns a
    fresh instance bound to the current cfg.IBKR_LIVE.

    Used by the central paper↔cash swap orchestrator: the data stream is
    "owned" by a specific gateway connection, so a swap always destroys
    the old stream and rebuilds rather than re-using a singleton across
    accounts.
    """
    global _l2_stream
    s = _l2_stream
    _l2_stream = None
    if s is None:
        return
    try:
        s.stop()  # joins the thread, disconnects, status="disconnected"
    except Exception:
        import traceback
        traceback.print_exc()


def bootstrap_l2_stream() -> L2Stream:
    """Create a fresh L2Stream singleton against the current cfg.IBKR_LIVE
    and start its streaming thread. Idempotent — if a stream already
    exists and is running, returns it as-is."""
    s = get_l2_stream()
    s.start()
    return s


def get_l2_snapshot() -> dict:
    """Get current L2 order book snapshot. Safe to call anytime."""
    try:
        return get_l2_stream().snapshot()
    except Exception:
        return {}
