"""Shared pytest fixtures for the microstructure-research test suite.

Anything that touches the runtime engine (SQLite, broker, market data,
L2 book) should pull its dependencies from one of the fixtures defined
here so that tests stay hermetic and deterministic. None of these
fixtures touch real broker or market-data sockets.

Fixtures provided
-----------------
tmp_runtime_dir     — a fresh, mode-aware runtime directory (per test)
                      with every SQLite database initialised from
                      `project003/oms/schema.sql`. Yields a `Path`.

mock_broker         — an in-memory IB client stub. Records every
                      `place_order` / `cancel_order` / `request_*`
                      call without touching a real socket. Yields an
                      object exposing `.calls`, `.orders`,
                      `.set_next_fill(...)` and `.fire_status(...)`.

mock_l2_stream      — a deterministic synthetic Level-2 order book.
                      Lets a test push bids/asks and emit book ticks
                      to any subscribed callback. Yields an object
                      with `.push(side, price, size)`, `.tick()`,
                      `.subscribe(cb)`.

mock_market_data    — deterministic synthetic top-of-book + option
                      tape. Yields an object with
                      `.set_stock(mid, bid, ask)`,
                      `.set_option(osi, bid, ask)`,
                      `.fire_trade(size, signed)` and a list of
                      registered callbacks per channel.

All fixtures are function-scoped by default so state cannot leak
between tests. Bump to `scope="module"` only for fixtures that are
genuinely expensive AND read-only.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

import pytest


# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_SQL = REPO_ROOT / "project003" / "oms" / "schema.sql"

# Make `project003` importable regardless of how pytest was invoked.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# tmp_runtime_dir — fresh runtime tree with all SQLite DBs initialised
# ---------------------------------------------------------------------------

# The runtime DB layout (see project003/state_paths.py) is mode-aware:
# every DB filename is suffixed `_paper` or `_live`. For tests we
# initialise the paper-side files only — tests should never assume
# live mode unless they explicitly opt in.
_PAPER_DB_FILES = (
    "accounting_paper.db",
    "trade_log_paper.db",
    "oms_paper.db",
    "order_audit_paper.db",
    "positions_paper.db",
    "shadow_paper.db",
)


def _apply_schema(db_path: Path) -> None:
    """Apply the consolidated schema to an empty SQLite file.

    The schema is idempotent (every statement uses IF NOT EXISTS), so
    it's safe to apply to every DB even though each runtime DB only
    uses a subset of the tables. Tests that care about strict per-DB
    isolation can introspect via PRAGMA after the fact.
    """
    sql = SCHEMA_SQL.read_text()
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executescript(sql)
        con.commit()
    finally:
        con.close()


@pytest.fixture
def tmp_runtime_dir(tmp_path: Path) -> Path:
    """Yield a fresh runtime directory with SQLite DBs pre-initialised.

    Returns a `Path` pointing to a directory that mimics
    `project003/runtime/` for the paper mode. Each SQLite database is
    created and the full schema from `project003/oms/schema.sql` is
    applied.

    Use this fixture instead of building the runtime tree by hand —
    schema drift is otherwise impossible to keep in sync across tests.

    Notes
    -----
    * `manual/runtime/` and `broker/runtime/` subdirs are also created
      (empty) so code that writes JSON state files there does not blow
      up on a missing parent.
    * Nothing here monkeypatches `project003.state_paths` — that's the
      individual test's job, since some tests want the real paths.
    """
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (tmp_path / "manual" / "runtime").mkdir(parents=True, exist_ok=True)
    (tmp_path / "broker" / "runtime").mkdir(parents=True, exist_ok=True)

    if not SCHEMA_SQL.exists():
        raise RuntimeError(
            f"schema.sql not found at {SCHEMA_SQL} — "
            "tests cannot initialise SQLite fixtures"
        )

    for fname in _PAPER_DB_FILES:
        _apply_schema(runtime / fname)

    return runtime


# ---------------------------------------------------------------------------
# mock_broker — in-memory IB client stub
# ---------------------------------------------------------------------------

@dataclass
class _RecordedCall:
    method: str
    args: tuple
    kwargs: dict
    ts: float


@dataclass
class _MockOrder:
    order_id: str
    osi_symbol: str
    side: str
    qty: int
    order_type: str
    limit_price: Optional[float]
    stop_price: Optional[float]
    state: str = "SUBMITTED"
    filled_qty: int = 0
    avg_fill_price: Optional[float] = None


class MockBroker:
    """Stub IB client. Records every call without hitting a real socket.

    The real `project003.broker.services` module fronts `ib_insync`.
    This stub intentionally exposes a narrow surface: just enough for
    OMS / lifecycle tests to exercise their state machines without
    touching IB. Tests can:

      * inspect `.calls` to assert which broker methods were invoked
      * inspect `.orders` to see the (in-memory) order book
      * call `.set_next_fill(price, qty=None)` to script the next fill
      * call `.fire_status(order_id, status, ...)` to push a status
        update to any registered callback
    """

    def __init__(self) -> None:
        self.connected: bool = True
        self.calls: list[_RecordedCall] = []
        self.orders: dict[str, _MockOrder] = {}
        self._next_order_id: int = 1
        self._status_callbacks: list[Callable[..., None]] = []
        self._next_fill: Optional[dict[str, Any]] = None

    # ------------------------------------------------------------------
    # Bookkeeping
    # ------------------------------------------------------------------
    def _record(self, method: str, *args, **kwargs) -> None:
        self.calls.append(
            _RecordedCall(method=method, args=args, kwargs=kwargs, ts=time.time())
        )

    # ------------------------------------------------------------------
    # Broker surface (narrow — extend as tests demand)
    # ------------------------------------------------------------------
    def is_connected(self) -> bool:
        self._record("is_connected")
        return self.connected

    def place_order(
        self,
        osi_symbol: str,
        side: str,
        qty: int,
        order_type: str = "LMT",
        limit_price: Optional[float] = None,
        stop_price: Optional[float] = None,
        **kwargs: Any,
    ) -> str:
        self._record(
            "place_order",
            osi_symbol=osi_symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            **kwargs,
        )
        order_id = f"MOCK-{self._next_order_id}"
        self._next_order_id += 1
        self.orders[order_id] = _MockOrder(
            order_id=order_id,
            osi_symbol=osi_symbol,
            side=side,
            qty=qty,
            order_type=order_type,
            limit_price=limit_price,
            stop_price=stop_price,
        )
        # If the test scripted a fill, apply it immediately.
        if self._next_fill is not None:
            fill = self._next_fill
            self._next_fill = None
            self._apply_fill(order_id, fill.get("price"), fill.get("qty", qty))
        return order_id

    def cancel_order(self, order_id: str) -> None:
        self._record("cancel_order", order_id=order_id)
        o = self.orders.get(order_id)
        if o is None:
            return
        o.state = "CANCELLED"
        self._fire_status(order_id, "Cancelled")

    def request_market_data(self, osi_symbol: str) -> None:
        self._record("request_market_data", osi_symbol=osi_symbol)

    def cancel_market_data(self, osi_symbol: str) -> None:
        self._record("cancel_market_data", osi_symbol=osi_symbol)

    # ------------------------------------------------------------------
    # Test-driver helpers (NOT part of the real broker API)
    # ------------------------------------------------------------------
    def set_next_fill(self, price: float, qty: Optional[int] = None) -> None:
        """Script the fill that the next `place_order` call will receive."""
        self._next_fill = {"price": price, "qty": qty}

    def fire_status(self, order_id: str, status: str, **kwargs: Any) -> None:
        """Push a status update for an existing order to all subscribers."""
        o = self.orders.get(order_id)
        if o is not None:
            o.state = status.upper()
        self._fire_status(order_id, status, **kwargs)

    def register_status_callback(self, cb: Callable[..., None]) -> None:
        self._status_callbacks.append(cb)

    def disconnect(self) -> None:
        self._record("disconnect")
        self.connected = False

    # ------------------------------------------------------------------
    def _apply_fill(self, order_id: str, price: float, qty: int) -> None:
        o = self.orders[order_id]
        o.filled_qty = qty
        o.avg_fill_price = price
        o.state = "FILLED"
        self._fire_status(
            order_id, "Filled", filled=qty, avg_price=price
        )

    def _fire_status(self, order_id: str, status: str, **kwargs: Any) -> None:
        for cb in list(self._status_callbacks):
            cb(order_id, status, **kwargs)


@pytest.fixture
def mock_broker() -> MockBroker:
    """Yield a fresh `MockBroker` for the test."""
    return MockBroker()


# ---------------------------------------------------------------------------
# mock_l2_stream — deterministic synthetic L2 feed
# ---------------------------------------------------------------------------

@dataclass
class _L2Level:
    price: float
    size: int


@dataclass
class _L2Book:
    bids: list[_L2Level] = field(default_factory=list)
    asks: list[_L2Level] = field(default_factory=list)

    def top_bid(self) -> Optional[_L2Level]:
        return self.bids[0] if self.bids else None

    def top_ask(self) -> Optional[_L2Level]:
        return self.asks[0] if self.asks else None


class MockL2Stream:
    """Synthetic Level-2 book the test can drive tick-by-tick.

    Real L2 wiring (`project003/data/l2_stream.py`) fans incoming
    Databento / IBKR depth updates out to subscribed feature trackers.
    This stub mimics that fan-out:

        stream = MockL2Stream()
        stream.subscribe(my_tracker.on_book)
        stream.push("bid", 250.10, 100)
        stream.push("ask", 250.12, 80)
        stream.tick()       # fires (book,) -> my_tracker.on_book(book)

    Levels are kept sorted (bids high→low, asks low→high). Pushing
    duplicate prices adds size, pushing size=0 removes the level.
    """

    def __init__(self) -> None:
        self.book = _L2Book()
        self._callbacks: list[Callable[[_L2Book], None]] = []
        self.ticks_emitted: int = 0

    def subscribe(self, cb: Callable[[_L2Book], None]) -> None:
        self._callbacks.append(cb)

    def push(self, side: str, price: float, size: int) -> None:
        if side not in ("bid", "ask"):
            raise ValueError(f"side must be 'bid' or 'ask', got {side!r}")
        levels = self.book.bids if side == "bid" else self.book.asks
        # Replace-or-add-or-delete semantics on price key.
        for i, lvl in enumerate(levels):
            if lvl.price == price:
                if size == 0:
                    levels.pop(i)
                else:
                    levels[i] = _L2Level(price, size)
                break
        else:
            if size > 0:
                levels.append(_L2Level(price, size))
        # Re-sort: bids descending, asks ascending.
        levels.sort(key=lambda l: l.price, reverse=(side == "bid"))

    def clear(self) -> None:
        self.book = _L2Book()

    def tick(self) -> None:
        """Fire the current book snapshot to every subscriber."""
        self.ticks_emitted += 1
        for cb in list(self._callbacks):
            cb(self.book)


@pytest.fixture
def mock_l2_stream() -> MockL2Stream:
    return MockL2Stream()


# ---------------------------------------------------------------------------
# mock_market_data — deterministic synthetic top-of-book / option / trade
# ---------------------------------------------------------------------------

class MockMarketData:
    """Synthetic top-of-book stock + option + trade tape.

    Mirrors the callback registration surface of
    `project003.data.market_stream`:

        md.register_stock_callback("my_test", on_stock)
        md.register_option_callback("my_test", on_option)
        md.register_trade_callback("my_test", on_trade)

        md.set_stock(mid=250.10, bid=250.09, ask=250.11)   # fires stock cb
        md.set_option("TSLA  20260620C00250000",
                      bid=1.20, ask=1.25)                  # fires option cb
        md.fire_trade(size=100, signed=+1)                 # fires trade cb

    All emissions are synchronous and deterministic. The `ts` argument
    on every callback is `time.time()` by default; tests can override
    with the `ts` keyword argument on `set_stock` / `set_option` /
    `fire_trade` for clock-sensitive logic.
    """

    def __init__(self) -> None:
        self.stock_callbacks: dict[str, Callable[..., None]] = {}
        self.option_callbacks: dict[str, Callable[..., None]] = {}
        self.trade_callbacks: dict[str, Callable[..., None]] = {}
        self.last_stock: dict[str, float] = {}
        self.last_option: dict[str, dict[str, float]] = {}
        self.trades_fired: int = 0

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------
    def register_stock_callback(self, name: str, fn: Callable[..., None]) -> None:
        self.stock_callbacks[name] = fn

    def register_option_callback(self, name: str, fn: Callable[..., None]) -> None:
        self.option_callbacks[name] = fn

    def register_trade_callback(self, name: str, fn: Callable[..., None]) -> None:
        self.trade_callbacks[name] = fn

    # ------------------------------------------------------------------
    # Drive
    # ------------------------------------------------------------------
    def set_stock(
        self,
        mid: float,
        bid: Optional[float] = None,
        ask: Optional[float] = None,
        ts: Optional[float] = None,
    ) -> None:
        if bid is None:
            bid = mid - 0.01
        if ask is None:
            ask = mid + 0.01
        ts = ts if ts is not None else time.time()
        self.last_stock = {"mid": mid, "bid": bid, "ask": ask, "ts": ts}
        for fn in list(self.stock_callbacks.values()):
            fn(mid, bid, ask, ts)

    def set_option(
        self,
        osi: str,
        bid: float,
        ask: float,
        ts: Optional[float] = None,
    ) -> None:
        ts = ts if ts is not None else time.time()
        self.last_option[osi] = {"bid": bid, "ask": ask, "ts": ts}
        for fn in list(self.option_callbacks.values()):
            fn(osi, bid, ask, ts)

    def fire_trade(
        self,
        size: int,
        signed: int,
        ts: Optional[float] = None,
    ) -> None:
        ts = ts if ts is not None else time.time()
        self.trades_fired += 1
        for fn in list(self.trade_callbacks.values()):
            fn(size, signed, ts)


@pytest.fixture
def mock_market_data() -> MockMarketData:
    return MockMarketData()
