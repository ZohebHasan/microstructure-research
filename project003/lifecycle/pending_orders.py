"""Pending-orders state machine.

A "pending order" is a buy/sell submitted but not yet confirmed
filled. The UI shows them via SSE so the operator can see what's in
flight. State is persisted to `pending_orders.json` so a process
restart doesn't lose visibility into mid-flight orders.

Lifecycle:
  submitted → unconfirmed → filled | failed
  - submitted: handed to broker; awaiting first ack
  - unconfirmed: broker sent step events but no terminal status
  - filled: terminal success
  - failed: terminal rejection OR timed out (> PENDING_ORDER_TIMEOUT)

Persistence is best-effort: a crash mid-write leaves the prior
contents intact (we use temp-file + replace).
"""
from __future__ import annotations

import json
import time
from typing import Optional

from project003.lifecycle.state import (
    state_lock,
    pending_orders,
    PENDING_ORDERS_PATH,
    PENDING_ORDER_TIMEOUT,
)


def pending_order_id(trade_id: str, broker: str, direction: str) -> str:
    """Stable composite key for a pending order. Used when the broker
    hasn't returned a native order id yet."""
    return f"{trade_id}_{broker}_{direction}"


def _ensure_dir() -> None:
    PENDING_ORDERS_PATH.parent.mkdir(parents=True, exist_ok=True)


def save_locked() -> None:
    """Persist current pending_orders to disk. Caller MUST hold
    state_lock. Atomic via temp-file + replace."""
    _ensure_dir()
    payload = {"orders": list(pending_orders.values())}
    tmp = PENDING_ORDERS_PATH.with_suffix(PENDING_ORDERS_PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(PENDING_ORDERS_PATH)


def load() -> None:
    """Restore pending_orders from disk on startup. Tolerates a
    missing file and a couple of legacy file formats."""
    _ensure_dir()
    if not PENDING_ORDERS_PATH.exists():
        return
    try:
        raw = json.loads(PENDING_ORDERS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    if isinstance(raw, dict) and isinstance(raw.get("orders"), list):
        orders = raw["orders"]
    elif isinstance(raw, list):
        orders = raw
    else:
        orders = []
    loaded: dict[str, dict] = {}
    for order in orders:
        if not isinstance(order, dict):
            continue
        order_id = str(order.get("id") or "").strip()
        if not order_id:
            continue
        loaded[order_id] = dict(order)
    with state_lock:
        pending_orders.clear()
        pending_orders.update(loaded)


def find_key(trade_id: str, broker: str,
             direction: Optional[str] = None) -> Optional[str]:
    """Look up the most-recent pending-order key for (trade, broker
    [, direction])."""
    matches = [
        (key, order)
        for key, order in pending_orders.items()
        if order.get("trade_id") == trade_id
        and order.get("broker") == broker
        and (direction is None or order.get("direction") == direction)
    ]
    if not matches:
        return None
    matches.sort(
        key=lambda item: float(item[1].get("updated_at", 0.0) or 0.0),
        reverse=True,
    )
    return matches[0][0]


def add(trade_id: str, broker: str, direction: str,
        symbol: str, qty: int, price: float,
        bid: float = 0.0, ask: float = 0.0,
        pending_id: Optional[str] = None,
        source: str = "local",
        status: str = "submitted",
        started_at: Optional[float] = None,
        order_id: Optional[str] = None,
        phase: str = "") -> None:
    """Insert (or replace) a pending order. Persists immediately."""
    with state_lock:
        key = pending_id or pending_order_id(trade_id, broker, direction)
        now = time.time()
        pending_orders[key] = {
            "id": key,
            "trade_id": trade_id,
            "broker": broker,
            "direction": direction,
            "symbol": symbol,
            "qty": qty,
            "price": round(price, 2),
            "phase": phase,
            "status": status,
            "step": 0,
            "total_steps": 0,
            "bid": round(bid, 2),
            "ask": round(ask, 2),
            "rejection_reason": "",
            "started_at": float(started_at or now),
            "updated_at": now,
            "source": source,
            "order_id": order_id,
        }
        save_locked()


def update(trade_id: str, broker: str, status: str,
           price: Optional[float] = None,
           phase: Optional[str] = None,
           qty: Optional[int] = None,
           step: Optional[int] = None,
           total_steps: Optional[int] = None,
           bid: Optional[float] = None,
           ask: Optional[float] = None,
           rejection_reason: Optional[str] = None,
           direction: Optional[str] = None,
           pending_id: Optional[str] = None) -> None:
    """Mutate an existing pending order. No-op if the key isn't found."""
    with state_lock:
        key = pending_id or find_key(trade_id, broker, direction)
        order = pending_orders.get(key)
        if not order:
            return
        order["status"] = status
        order["updated_at"] = time.time()
        if price is not None:
            order["price"] = round(price, 2)
        if phase is not None:
            order["phase"] = phase
        if qty is not None:
            order["qty"] = qty
        if step is not None:
            order["step"] = step
        if total_steps is not None:
            order["total_steps"] = total_steps
        if bid is not None:
            order["bid"] = round(bid, 2)
        if ask is not None:
            order["ask"] = round(ask, 2)
        if rejection_reason is not None:
            order["rejection_reason"] = rejection_reason
        save_locked()


def clear(trade_id: Optional[str] = None) -> None:
    """Drop all (trade_id=None) or per-trade pending orders."""
    with state_lock:
        if trade_id is None:
            pending_orders.clear()
        else:
            to_remove = [
                k for k, v in pending_orders.items()
                if v.get("trade_id") == trade_id
            ]
            for k in to_remove:
                del pending_orders[k]
        save_locked()


def clear_terminal(trade_id: str) -> None:
    """Remove filled/failed pending orders for a trade; keep
    unconfirmed/submitted so we don't lose visibility."""
    with state_lock:
        to_remove = [
            k for k, v in pending_orders.items()
            if v.get("trade_id") == trade_id
            and v["status"] in ("filled", "failed")
        ]
        for k in to_remove:
            del pending_orders[k]
        if to_remove:
            save_locked()


def snapshot_all() -> list[dict]:
    """All pending orders, sorted by started_at."""
    with state_lock:
        orders = sorted(pending_orders.values(), key=lambda o: o["started_at"])
        return [dict(o) for o in orders]


def snapshot_buys() -> list[dict]:
    with state_lock:
        orders = sorted(
            (v for v in pending_orders.values() if v["direction"] == "buy"),
            key=lambda o: o["started_at"],
        )
        return [dict(o) for o in orders]


def snapshot_sells() -> list[dict]:
    with state_lock:
        orders = sorted(
            (v for v in pending_orders.values() if v["direction"] == "sell"),
            key=lambda o: o["started_at"],
        )
        return [dict(o) for o in orders]


def has_unconfirmed(trade_id: Optional[str] = None) -> bool:
    """True if any pending order is in `unconfirmed` state (optionally
    scoped to a specific trade_id)."""
    with state_lock:
        for _, v in pending_orders.items():
            if v["status"] == "unconfirmed":
                if trade_id is None or v.get("trade_id") == trade_id:
                    return True
        return False


def timeout_stale() -> None:
    """Force-fail unconfirmed orders that have been pending too long."""
    now = time.time()
    with state_lock:
        changed = False
        for k, v in pending_orders.items():
            if (v["status"] == "unconfirmed"
                    and (now - v["started_at"]) > PENDING_ORDER_TIMEOUT):
                v["status"] = "failed"
                v["updated_at"] = now
                changed = True
        if changed:
            save_locked()
