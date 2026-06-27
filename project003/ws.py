"""WebSocket transport for HFT-grade real-time UI updates.

The previous SSE stream rebuilt the entire state dict at 20Hz and pushed it
to every client regardless of what changed. That gives ~50ms server-side
latency on every screen update plus 50KB+ of bandwidth per tick.

This module replaces SSE with a single WebSocket that pushes typed,
diff-only events sourced directly from the IBKR tick callbacks. Each event
carries a server-side timestamp so the client can render latency.

Architecture:
  ConnectionManager   — holds the set of connected WS clients, each with
                        an asyncio.Queue. Background sender per client
                        drains the queue.
  EventBus            — fan-out hub. Producers call bus.emit(event_type,
                        data); the bus pushes to every queue. Producers
                        can be sync (called from IBKR callback threads —
                        we hop to the loop via call_soon_threadsafe) or
                        async (called from coroutines, fast path).
  Diff filter         — each event type keeps a small last-emitted cache.
                        emit() drops the event if the data hasn't changed.

Event types (initial set; extensible — every numerical value the UI
reads should flow through one of these):
  hello              — sent once on connect: server time, mode, event
                       types supported, replay buffer size
  quote              — TSLA L1 bid/ask/mid/last
  option_quote       — per-OSI bid/ask/mid + computed mid edge
  position           — manual + algo position state, including unrealized
  account            — buying power, NetLiq, today_pnl, today_change_pct
  regime             — regime label, score, components
  flow               — buy/sell vols, option flow %, ATM IV
  exit_engine        — active tranches + trail floors (or None if idle)
  day_signal         — model001 ensemble probas + agreement counts
  best_long          — current best long candidate + scoring
  best_short         — current best short candidate + scoring
  pending_orders     — list of active pending orders
  balances           — header pool/change pills
  system             — stream statuses, halt, time_et, daily lock
  l2                 — top-of-book + depth health
  alert              — push of new reliability alerts (boot/watchdog/etc.)
  heartbeat          — periodic from server, used by client to measure
                       round-trip and detect liveness
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import threading
import uuid
from typing import Any, Optional

log = logging.getLogger("project003.ws")


# ── Connection ──────────────────────────────────────────────────────────


class _Client:
    """One connected WebSocket client. Holds an asyncio.Queue that the
    sender coroutine drains. Bounded queue: if a client falls behind, we
    drop the oldest events rather than backing up the server."""

    __slots__ = ("id", "ws", "queue", "subscriptions", "connected_at",
                 "last_recv", "events_sent", "events_dropped")

    def __init__(self, ws):
        self.id = uuid.uuid4().hex[:8]
        self.ws = ws
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=512)
        self.subscriptions: Optional[set[str]] = None  # None = all
        self.connected_at = time.time()
        self.last_recv = time.time()
        self.events_sent = 0
        self.events_dropped = 0


# ── Event bus ───────────────────────────────────────────────────────────


class EventBus:
    """Single in-process pub/sub. Producers emit, clients receive.

    emit() is callable from any thread; an async task running on the
    server event loop is what actually delivers events to client queues.
    The loop reference is captured on first start() and is the bridge for
    sync producers (IBKR callback threads) to hand events to async code.

    Diff filter: by default, an event is dropped if its `data` equals the
    last `data` emitted for the same type. The producer can pass
    force=True to emit even if unchanged (heartbeats, position state on
    explicit recompute, etc.).
    """

    def __init__(self):
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._clients: dict[str, _Client] = {}
        self._clients_lock = threading.RLock()
        self._last: dict[str, Any] = {}
        self._last_lock = threading.RLock()
        self._stats: dict[str, dict] = {}  # event_type -> {emitted, dropped, last_ts}

    # ── lifecycle ──

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def register(self, client: _Client) -> None:
        with self._clients_lock:
            self._clients[client.id] = client

    def unregister(self, client_id: str) -> None:
        with self._clients_lock:
            self._clients.pop(client_id, None)

    def client_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    # ── emit ──

    def emit(self, event_type: str, data: Any, *, force: bool = False) -> None:
        """Fire an event of `event_type` with payload `data`. Thread-safe;
        called from any context. If running in a non-loop thread, the
        actual fan-out is dispatched via call_soon_threadsafe."""
        loop = self._loop
        if loop is None or not loop.is_running():
            return  # not bound yet, drop
        # Diff filter (sync, cheap)
        if not force:
            try:
                with self._last_lock:
                    prev = self._last.get(event_type)
                    if prev is not None and prev == data:
                        s = self._stats.setdefault(event_type, _stats_default())
                        s["dropped"] += 1
                        return
                    self._last[event_type] = _deepcopy_simple(data)
            except Exception:
                pass
        envelope = _envelope(event_type, data)
        # Hop to the loop thread. call_soon_threadsafe is cheap and lock-free.
        try:
            loop.call_soon_threadsafe(self._fanout, event_type, envelope)
        except RuntimeError:
            # loop closing
            return

    def _fanout(self, event_type: str, envelope: dict) -> None:
        """Runs on the event loop. Pushes the envelope into each client's
        queue. Drops oldest if queue is full."""
        s = self._stats.setdefault(event_type, _stats_default())
        s["emitted"] += 1
        s["last_ts"] = time.time()
        with self._clients_lock:
            clients = list(self._clients.values())
        for c in clients:
            # Filter by subscription if set
            if c.subscriptions is not None and event_type not in c.subscriptions:
                continue
            try:
                if c.queue.full():
                    # Drop the oldest to make room. We prefer freshness over
                    # completeness for tick data.
                    try:
                        _ = c.queue.get_nowait()
                        c.events_dropped += 1
                    except asyncio.QueueEmpty:
                        pass
                c.queue.put_nowait(envelope)
                c.events_sent += 1
            except Exception:
                pass

    # ── replay / introspection ──

    def last(self, event_type: str) -> Any:
        with self._last_lock:
            return self._last.get(event_type)

    def stats(self) -> dict:
        with self._last_lock:
            return {
                "clients": self.client_count(),
                "events": dict(self._stats),
                "types_known": list(self._last.keys()),
            }


def _envelope(event_type: str, data: Any) -> dict:
    return {"t": event_type, "ts": int(time.time() * 1000), "d": data}


def _stats_default() -> dict:
    return {"emitted": 0, "dropped": 0, "last_ts": 0.0}


def _deepcopy_simple(v: Any) -> Any:
    """Shallow-but-stable copy of JSON-shaped data for diff comparison.
    Avoids `copy.deepcopy` overhead on tick-hot paths."""
    if isinstance(v, dict):
        return {k: _deepcopy_simple(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_deepcopy_simple(x) for x in v]
    return v


# ── Producer registration helpers ───────────────────────────────────────

bus = EventBus()


def emit(event_type: str, data: Any, *, force: bool = False) -> None:
    """Module-level shortcut so producers don't need to import the bus."""
    bus.emit(event_type, data, force=force)


# ── WebSocket coroutines (called from the FastAPI handler) ──────────────


async def serve(websocket, *, replay_types: Optional[list[str]] = None) -> None:
    """Run one WebSocket connection. Accepts the socket, registers a
    client, sends `hello` + replay of last-known values for each type,
    then sender/receiver loops run concurrently until disconnect.
    """
    client = _Client(websocket)
    bus.register(client)
    try:
        # hello
        await _send_json(websocket, _envelope("hello", {
            "client_id": client.id,
            "server_ts": int(time.time() * 1000),
        }))
        # replay last-known per type so client has full state immediately
        if replay_types is None:
            replay_types = list(bus._last.keys())
        for t in replay_types:
            v = bus.last(t)
            if v is not None:
                await _send_json(websocket, _envelope(t, v))
        # sender + receiver run concurrently
        send_task = asyncio.create_task(_sender(client))
        recv_task = asyncio.create_task(_receiver(client))
        done, pending = await asyncio.wait(
            [send_task, recv_task], return_when=asyncio.FIRST_COMPLETED
        )
        for p in pending:
            p.cancel()
    except Exception:
        log.exception("ws.serve unexpected error")
    finally:
        bus.unregister(client.id)


async def _sender(client: _Client) -> None:
    """Drain the client's queue and write to the socket."""
    try:
        while True:
            envelope = await client.queue.get()
            await _send_json(client.ws, envelope)
    except Exception:
        # Connection dropped / send failed.
        return


async def _receiver(client: _Client) -> None:
    """Read client → server messages. Used for heartbeat pings + subscribe
    filter changes. The protocol is intentionally tiny."""
    try:
        while True:
            raw = await client.ws.receive_text()
            client.last_recv = time.time()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            kind = msg.get("t")
            if kind == "ping":
                # echo back as pong with server ts so client can compute RTT
                await _send_json(client.ws, _envelope("pong", {
                    "client_ts": msg.get("d", {}).get("client_ts"),
                    "server_ts": int(time.time() * 1000),
                }))
            elif kind == "subscribe":
                types = msg.get("d", {}).get("types")
                if isinstance(types, list):
                    client.subscriptions = set(types)
                elif types is None:
                    client.subscriptions = None  # all
    except Exception:
        return


async def _send_json(websocket, envelope: dict) -> None:
    try:
        await websocket.send_text(json.dumps(envelope, separators=(",", ":")))
    except Exception:
        raise


# ── Background heartbeat ────────────────────────────────────────────────


async def heartbeat_loop(interval_s: float = 5.0) -> None:
    """Periodic heartbeat so clients can detect server liveness and the
    UI's debug overlay has an event-rate floor. Force=True bypasses diff."""
    while True:
        try:
            bus.emit("heartbeat", {
                "server_ts": int(time.time() * 1000),
                "clients": bus.client_count(),
            }, force=True)
        except Exception:
            pass
        await asyncio.sleep(interval_s)
