"""Broker-native StopOrder manager that tracks a moving trail floor.

One manager instance per active trade. Each subsystem (manual / algo) creates
its own manager on entry, syncs the stop price on every tick to follow the
trail floor (ratchet — never lowers), and cancels on exit.

When the broker stop fires, the registered fill callback runs the owner's
bookkeeping path (registry decrement, P&L recorded, journal finalized).

Trade-off note: the broker stop is faster (~10–50 ms vs Python's ~50–300 ms)
and survives Python crashes, but only catches catastrophic moves at or below
the trail floor. The Python-side trail engine still fires for normal exits;
the broker stop is the safety net.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional

log = logging.getLogger(__name__)

# Don't replace the broker stop on tiny floor changes — IBKR's modify rate
# limits + the cancel+replace round-trip cost mean we batch micro-moves.
_MIN_PRICE_DELTA = 0.05  # dollars; 5 cents


# F29 persistence (2026-05-14 audit): journal of active broker stops.
# Written on creation + on every successful sync + cleared on cancel.
# Allows post-restart visibility into what was active at IBKR.
import json as _json
from pathlib import Path as _Path
_JOURNAL_LOCK = threading.Lock()


def _journal_path() -> _Path:
    from project003 import state_paths
    p = state_paths._RUNTIME / "broker_stops_journal.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _journal_load() -> dict:
    try:
        p = _journal_path()
        if not p.exists():
            return {}
        return _json.loads(p.read_text())
    except Exception:
        return {}


def _journal_save_locked(data: dict) -> None:
    p = _journal_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(_json.dumps(data, indent=2))
    import os as _os
    _os.replace(str(tmp), str(p))


def _journal_record(mgr) -> None:
    """Record a manager's existence + current state in the journal."""
    with _JOURNAL_LOCK:
        data = _journal_load()
        data[mgr.trade_id] = {
            "owner": mgr.owner,
            "trade_id": mgr.trade_id,
            "osi": mgr.osi,
            "qty": int(mgr.qty),
            "stop_price": mgr._stop_price,
            "cancelled": mgr._cancelled,
        }
        _journal_save_locked(data)


def _journal_delete(trade_id: str) -> None:
    with _JOURNAL_LOCK:
        data = _journal_load()
        if trade_id in data:
            del data[trade_id]
            _journal_save_locked(data)


def get_journaled_stops_at_boot() -> dict:
    """Public helper for operator dashboards: list every broker stop
    that was active in the previous process incarnation."""
    return _journal_load()


class BrokerStopManager:
    """Per-trade IBKR StopOrder manager.

    Lifecycle:
        mgr = BrokerStopManager(owner="manual", trade_id=..., osi=..., qty=...,
                                on_fill=callback)
        mgr.sync(target_stop_price=1.71)   # places initial stop
        mgr.sync(target_stop_price=1.85)   # ratchets up
        mgr.sync(target_stop_price=1.80)   # NO-OP — never lowers
        mgr.cancel()                         # called on exit (any path)

    The on_fill callback is invoked when IBKR fires the stop and fills it.
    It receives a dict: {qty, price, stop_price, order_id}. The callback is
    responsible for routing through the owner's bookkeeping path.
    """

    def __init__(
        self,
        *,
        owner: str,
        trade_id: str,
        osi: str,
        qty: int,
        on_fill: Callable[[dict], None],
    ):
        self.owner = owner
        self.trade_id = trade_id
        self.osi = osi
        self.qty = int(qty)
        self._on_fill_callback = on_fill
        self._lock = threading.Lock()
        self._stop_price: Optional[float] = None  # current stop on IBKR
        self._ib_trade = None                      # ib_insync Trade obj
        self._cancelled = False
        self._fill_dispatched = False              # idempotency
        # F29 fix (2026-05-14 audit): persist the active manager to a
        # journal so a process restart can list what existed at IBKR
        # before death. Full reconnection (re-binding the existing
        # IBKR StopOrder to a new manager) requires querying open
        # orders + matching by orderId — operator-driven for now.
        try:
            _journal_record(self)
        except Exception:
            pass

    # ──────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────

    def sync(self, target_stop_price: float) -> None:
        """Move the broker stop to `target_stop_price`. Ratchet only — never
        lowers an existing stop. No-op if change is below _MIN_PRICE_DELTA.

        Safe to call from any tick handler (own internal locking).
        """
        if target_stop_price is None or target_stop_price <= 0:
            return
        target = round(float(target_stop_price), 2)

        with self._lock:
            if self._cancelled:
                return
            if self._stop_price is None:
                # First placement.
                self._place_locked(target)
                return
            # Ratchet up only.
            if target <= self._stop_price + _MIN_PRICE_DELTA:
                return
            # Replace with a tighter stop.
            self._cancel_locked()
            self._place_locked(target)

    def cancel(self, *, wait: bool = False, timeout_s: float = 0.5) -> bool:
        """Cancel any active broker stop. Called on Python-side exit so the
        broker doesn't fire after we've already closed the position.

        When wait=True, poll the Trade's orderStatus until IBKR confirms the
        cancel (status flips to Cancelled / ApiCancelled / Inactive / Filled)
        or `timeout_s` elapses. Returns True iff the cancel was confirmed.
        Required when the caller is about to submit a different closing order
        for the same position — IBKR rejects a SELL openClose='C' if there's
        already a working SELL openClose='C' against the long (the exact
        failure mode of 2026-05-12 10:38 ET cascade exit). Polling the cached
        Trade object is thread-safe: ib_insync mutates orderStatus from the
        IB worker thread, we only read it here.
        """
        import time as _t
        with self._lock:
            self._cancelled = True
            trade_to_wait = self._ib_trade
            had_active = self._stop_price is not None
            if had_active:
                self._cancel_locked()
                self._stop_price = None
                self._ib_trade = None
        # F29: remove from journal once cancelled.
        try:
            _journal_delete(self.trade_id)
        except Exception:
            pass

        if not wait or not had_active or trade_to_wait is None:
            # Nothing to wait for: either caller didn't ask to wait, or
            # there was no active stop to begin with, or we never got a
            # Trade handle. Treat as success.
            return True
        deadline = _t.perf_counter() + max(timeout_s, 0.05)
        while _t.perf_counter() < deadline:
            try:
                status = str(trade_to_wait.orderStatus.status or "")
                if status in ("Cancelled", "ApiCancelled", "Inactive", "Filled"):
                    return True
            except Exception:
                break
            _t.sleep(0.005)
        log.warning(
            "[STOP] cancel-wait timeout for %s/%s after %.0fms",
            self.owner, self.trade_id[:8], timeout_s * 1000,
        )
        return False

    # ──────────────────────────────────────────────────────────────────
    # Internals
    # ──────────────────────────────────────────────────────────────────

    def _place_locked(self, stop_price: float) -> None:
        """Place a new IBKR StopOrder at `stop_price`. Caller holds _lock."""
        try:
            from project003.broker.services import place_disaster_stop
            trade = place_disaster_stop(
                osi_symbol=self.osi,
                qty=self.qty,
                stop_price=stop_price,
                client_order_id=(
                    f"p003-{self.owner[:6]}-{self.trade_id[:12]}-"
                    f"{int(stop_price * 100)}"
                ),
            )
            self._stop_price = stop_price
            self._ib_trade = trade
            # Subscribe to fill events on the Trade object.
            try:
                if trade is not None and hasattr(trade, "fillEvent"):
                    trade.fillEvent += self._on_ib_fill
            except Exception:
                log.exception("failed to subscribe fillEvent for %s", self.osi)
            log.info(
                "[STOP] placed %s/%s/%s qty=%d stop=$%.2f",
                self.owner, self.trade_id[:8], self.osi, self.qty, stop_price,
            )
        except Exception:
            log.exception(
                "[STOP] place failed for %s/%s/%s @ $%.2f",
                self.owner, self.trade_id[:8], self.osi, stop_price,
            )
            self._stop_price = None
            self._ib_trade = None

    def _cancel_locked(self) -> None:
        """Cancel the active stop on IBKR. Caller holds _lock."""
        if self._ib_trade is None:
            return
        try:
            order_id = str(self._ib_trade.order.orderId)
            from project003.broker.services import cancel_order
            cancel_order(order_id)
            log.info(
                "[STOP] cancelled %s/%s order=%s",
                self.owner, self.trade_id[:8], order_id,
            )
        except Exception:
            log.exception(
                "[STOP] cancel failed for %s/%s",
                self.owner, self.trade_id[:8],
            )

    def _on_ib_fill(self, trade, fill) -> None:
        """ib_insync fill event handler. Called from the IB worker thread.

        Idempotency: ib_insync may fire fillEvent multiple times for partials.
        We dispatch the bookkeeping callback exactly once for the FIRST fill,
        then ignore subsequent fillEvents on the same Trade.
        """
        with self._lock:
            if self._fill_dispatched:
                return
            self._fill_dispatched = True
        try:
            ev = fill.execution
            payload = {
                "owner": self.owner,
                "trade_id": self.trade_id,
                "osi": self.osi,
                "qty": int(ev.shares),
                "price": float(ev.price),
                "stop_price": self._stop_price,
                "order_id": str(ev.orderId),
                "perm_id": int(ev.permId),
                "fill_time": str(ev.time),
            }
            log.info(
                "[STOP] fired %s/%s/%s qty=%d @ $%.2f (stop=$%.2f)",
                self.owner, self.trade_id[:8], self.osi,
                payload["qty"], payload["price"], self._stop_price or 0.0,
            )
            self._on_fill_callback(payload)
        except Exception:
            log.exception(
                "[STOP] fill callback failed for %s/%s",
                self.owner, self.trade_id[:8],
            )
