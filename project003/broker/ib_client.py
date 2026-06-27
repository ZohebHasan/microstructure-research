"""IBKR client lifecycle — worker thread + lazy connection + log filter.

All ib_insync calls run on a single persistent worker thread that owns
the asyncio event loop. This avoids conflicts with uvicorn's uvloop.

The trading clientId differs by mode (paper vs live) so the two flavors
can co-exist on the same Gateway. Mode is read dynamically from
`project003.config.IBKR_LIVE` at every connect so the `/api/system/mode`
toggle takes effect without a process restart.
"""
from __future__ import annotations

import logging
import queue as _queue
import threading
import time
from typing import Optional

from project003.config import (
    IBKR_HOST,
    IBKR_PORT_LIVE,
    IBKR_PORT_PAPER,
    IBKR_CLIENT_ID_TRADING_PAPER,
    IBKR_CLIENT_ID_TRADING_LIVE,
)

log = logging.getLogger("project003.services")


# ── ib_insync log filter ────────────────────────────────────────────────
# When the negotiation chase loop modifies an order microseconds after
# IBKR fills it, IBKR rejects the modify with Error 104 (Cannot modify a
# filled order) and 201 (Order is already filled). The fill itself is
# fine — the rejection is a stale modify hitting an already-terminal
# order. ib_insync logs each such event PLUS the entire Trade object,
# flooding journald and making the UI look like the order failed.
class _SuppressBenignIBErrors(logging.Filter):
    _PATTERNS = (
        "Error 104",          # Cannot modify a filled order
        "Error 201",          # Order rejected — already filled
        "Canceled order:",    # full Trade dump that follows the above
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(p in msg for p in self._PATTERNS)


def _install_ib_log_filter() -> None:
    """Idempotent — attach the filter to ib_insync's loggers once."""
    f = _SuppressBenignIBErrors()
    for name in ("ib_insync", "ib_insync.wrapper",
                 "ib_insync.client", "ib_insync.ib"):
        lg = logging.getLogger(name)
        if not any(isinstance(x, _SuppressBenignIBErrors) for x in lg.filters):
            lg.addFilter(f)


# ── ib_insync nextValidId patch ─────────────────────────────────────────
# 2026-05-15: ib_insync 0.9.86's `Wrapper.nextValidId` is literally `pass`
# — post-handshake `reqIds(-1)` calls send the request, IBKR replies, but
# ib_insync silently drops the response. `_reqIdSeq` is only ever set
# during the initial handshake snoop block (Client._onSocketHasData), so
# if that came back stale (rapid reconnect / gateway container recreation)
# there's no mechanism to recover. This is the gap behind the 2026-05-14
# orphan incident.
#
# The patch makes `nextValidId` actually call `updateReqId` (the
# documented max() math), so post-handshake `reqIds(-1)` resync works
# as the original `ib_client.py` code assumed. Each call also bumps a
# module-level counter so the resync code can confirm IBKR responded
# (vs. silently dropping the request).
_nvi_received_count = [0]   # mutable holder so the patch can ++ it


def _install_nextvalidid_patch() -> None:
    """Idempotent — wrap ib_insync's Wrapper.nextValidId once."""
    try:
        from ib_insync.wrapper import Wrapper as _IBWrapper
    except Exception:
        log.exception("could not import ib_insync.wrapper.Wrapper")
        return
    if getattr(_IBWrapper.nextValidId, "_mh_patched", False):
        return
    _original_nvi = _IBWrapper.nextValidId

    def _patched_nvi(self, reqId: int):
        try:
            self.ib.client.updateReqId(int(reqId))
            _nvi_received_count[0] += 1
        except Exception:
            log.exception("patched nextValidId failed")
        return _original_nvi(self, reqId)

    _patched_nvi._mh_patched = True
    _IBWrapper.nextValidId = _patched_nvi
    log.info(
        "ib_insync Wrapper.nextValidId patched to update _reqIdSeq "
        "(post-handshake resync now functional)"
    )


# Apply the patch at module import — before any IB instance exists.
_install_nextvalidid_patch()


# ── Persistent order-ID high-water-mark ─────────────────────────────────
# F-IDH-001 (2026-05-15, cash-test incident): the 2026-05-14 orphan and
# the 2026-05-15 cash-test rerun both surfaced Error 103 "Duplicate
# order id" on the FIRST exit after restart. Root cause: IBKR's
# server-side counter keeps growing across our process lifetime, but
# our local `_reqIdSeq` only knows what IBKR's connect-handshake
# `nextValidId` reports — which can come back STALE on a fast reconnect
# / container recreation. The post-handshake `reqIds(-1)` resync (with
# the wrapper patch above) is one defense, but IBKR can still lie. The
# belt-and-suspenders here is to persist EVERY reqId we hand out and
# force `_reqIdSeq` to be strictly above the persisted high-water-mark
# at boot. We never reuse an id we've already issued.
_HWM_FILE_NAME = "order_id_hwm.json"
_hwm_lock = threading.Lock()
_hwm_persisted: int = 0
_hwm_write_inflight: bool = False


def _hwm_path():
    from pathlib import Path
    runtime = Path(__file__).resolve().parent.parent / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    return runtime / _HWM_FILE_NAME


def _hwm_read() -> int:
    try:
        import json
        p = _hwm_path()
        if not p.exists():
            return 0
        return int(json.loads(p.read_text(encoding="utf-8")).get("hwm", 0))
    except Exception:
        log.exception("hwm read failed")
        return 0


def _hwm_write(value: int) -> None:
    try:
        import json
        _hwm_path().write_text(
            json.dumps({"hwm": int(value), "ts": time.time()}),
            encoding="utf-8",
        )
    except Exception:
        log.exception("hwm write failed")


def _install_getreqid_hwm_patch() -> None:
    """Wrap ib_insync's Client.getReqId so every issued id bumps an
    in-memory HWM and (on a coarse cadence) persists to disk."""
    try:
        from ib_insync.client import Client as _IBClient
    except Exception:
        log.exception("could not import ib_insync.client.Client")
        return
    if getattr(_IBClient.getReqId, "_mh_patched", False):
        return
    _original_getReqId = _IBClient.getReqId

    def _patched_getReqId(self):
        rid = _original_getReqId(self)
        global _hwm_persisted
        try:
            with _hwm_lock:
                if rid > _hwm_persisted:
                    _hwm_persisted = rid
                    # Persist every 25 ids to keep IO bounded but
                    # never lose more than a small batch on crash.
                    if rid % 25 == 0:
                        _hwm_write(rid)
        except Exception:
            pass
        return rid

    _patched_getReqId._mh_patched = True
    _IBClient.getReqId = _patched_getReqId
    log.info("ib_insync Client.getReqId patched for persistent HWM tracking")


_install_getreqid_hwm_patch()


def _reconcile_seq_with_persisted_hwm(ib) -> None:
    """Force `_reqIdSeq` above the persisted HWM. Called once after
    every fresh ib.connect() so a stale handshake `nextValidId` from
    IBKR cannot hand us an id we've already used today."""
    global _hwm_persisted
    persisted = _hwm_read()
    with _hwm_lock:
        _hwm_persisted = max(_hwm_persisted, persisted)
    if not persisted:
        return
    try:
        current = int(getattr(ib.client, "_reqIdSeq", 0) or 0)
        if current <= persisted:
            forced = persisted + 1
            ib.client._reqIdSeq = forced
            log.info(
                "post-connect HWM fence: persisted=%s current=%s → "
                "forced _reqIdSeq=%s (prevents Error 103 across reconnect)",
                persisted, current, forced,
            )
    except Exception:
        log.exception("HWM fence failed")


# ── Worker thread + work queue ──────────────────────────────────────────
_ib_client = None
_competing_session_state: Optional[dict] = None
_ib_work_queue: _queue.Queue = _queue.Queue()
_ib_thread: Optional[threading.Thread] = None
# Per-thread latency probe: callers can attribute time between "our
# code" and "IBKR round-trip" without instrumenting every layer.
_ib_call_latency = threading.local()


def _ib_worker_loop():
    """Persistent worker thread — owns the event loop for all IB calls."""
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    while True:
        fn, args, kwargs, result_q = _ib_work_queue.get()
        try:
            val = fn(*args, **kwargs)
            result_q.put(("ok", val))
        except Exception as e:
            result_q.put(("error", e))


def _ensure_ib_thread():
    global _ib_thread
    if _ib_thread is not None and _ib_thread.is_alive():
        return
    _ib_thread = threading.Thread(
        target=_ib_worker_loop, daemon=True, name="ib-worker",
    )
    _ib_thread.start()


# Connect-retry policy. After a process restart the IBKR gateway can
# keep holding the PREVIOUS session's clientId — `ib.connect()` then
# fails with Error 326 ("client id already in use", surfaced by
# ib_insync as a connect TimeoutError).
#
# Two flavors of this, both handled below:
#   - TRANSIENT: a back-to-back restart; the gateway frees the stale
#     clientId within a few seconds once the old socket is torn down →
#     a short backoff retry on the SAME clientId recovers.
#   - PERSISTENT: the gateway zombies the clientId (dead socket it
#     hasn't reaped — can take minutes). Retrying the same id is
#     futile; we must connect on a FRESH clientId. The zombie does
#     nothing and ages out on its own; the fresh id gets a working
#     connection immediately.
# Without this, a restart could leave the trading client permanently
# unable to connect until manual intervention (2026-05-14 R2 scenario).
_CONNECT_MAX_ATTEMPTS = 4
_CONNECT_BACKOFF_S = 2.0           # backoff between attempts: 2s, 4s, 6s
_CONNECT_CLIENTID_FALLBACK = 100   # offset for fallback clientIds


# ── Trading client (lazy, port + clientId vary by mode) ─────────────────
def _get_ib_client():
    """Get or create the ib_insync IB client for trading."""
    global _ib_client
    if _ib_client is not None and _ib_client.isConnected():
        return _ib_client

    from ib_insync import IB
    _install_ib_log_filter()
    import project003.config as _cfg
    is_live = bool(getattr(_cfg, "IBKR_LIVE", False))
    port = IBKR_PORT_LIVE if is_live else IBKR_PORT_PAPER
    base_client_id = (IBKR_CLIENT_ID_TRADING_LIVE if is_live
                      else IBKR_CLIENT_ID_TRADING_PAPER)

    # Candidate clientIds: the primary, then offset fallbacks for the
    # persistent-zombie case. Attempt 1 uses the primary; later attempts
    # walk the fallbacks so a stuck primary doesn't block us.
    client_ids = [base_client_id,
                  base_client_id + _CONNECT_CLIENTID_FALLBACK,
                  base_client_id + 2 * _CONNECT_CLIENTID_FALLBACK]
    ib = None
    last_err = None
    used_client_id = base_client_id
    for attempt in range(1, _CONNECT_MAX_ATTEMPTS + 1):
        cid = client_ids[min(attempt - 1, len(client_ids) - 1)]
        ib = IB()
        try:
            ib.connect(IBKR_HOST, port, clientId=cid, timeout=10)
            used_client_id = cid
            break
        except Exception as e:
            last_err = e
            try:
                ib.disconnect()
            except Exception:
                pass
            ib = None
            if attempt < _CONNECT_MAX_ATTEMPTS:
                backoff = _CONNECT_BACKOFF_S * attempt
                next_cid = client_ids[min(attempt, len(client_ids) - 1)]
                log.warning(
                    "IBKR connect attempt %d/%d failed on clientId=%d "
                    "(%r) — retrying in %.0fs on clientId=%d",
                    attempt, _CONNECT_MAX_ATTEMPTS, cid, e, backoff,
                    next_cid,
                )
                time.sleep(backoff)
    if ib is None or not ib.isConnected():
        log.error("IBKR connect FAILED after %d attempts: %r",
                  _CONNECT_MAX_ATTEMPTS, last_err)
        raise ConnectionError(
            f"IBKR connect failed after {_CONNECT_MAX_ATTEMPTS} "
            f"attempts (port={port}, clientIds tried={client_ids}): "
            f"{last_err!r}"
        )
    if used_client_id != base_client_id:
        log.warning("IBKR connected on FALLBACK clientId=%d (primary %d "
                    "was held by a zombie session)",
                    used_client_id, base_client_id)
    client_id = used_client_id

    # Silence benign post-fill artifacts (104, 201) and capture
    # competing-session signals (321, 1100, 1102, 1300, 2110) so the UI
    # can surface "another session is logged in" cleanly.
    _BENIGN_ERROR_CODES = {104, 201}
    _COMPETING_SESSION_CODES = {321, 1100, 1102, 1300, 2110}

    def _on_ib_error(reqId, errorCode, errorString, contract):
        if errorCode in _BENIGN_ERROR_CODES:
            return
        if errorCode in _COMPETING_SESSION_CODES:
            global _competing_session_state
            _competing_session_state = {
                "code": int(errorCode),
                "message": str(errorString or ""),
                "ts": time.time(),
            }
            log.warning("[IBKR] competing-session signal: code=%d msg=%s",
                        errorCode, errorString)
        else:
            log.warning("IBKR error %d (reqId=%s): %s",
                        errorCode, reqId, errorString)
    try:
        ib.errorEvent += _on_ib_error
    except Exception:
        pass

    # Order-ID resync — fixes IBKR Error 103 "Duplicate order id".
    # ib_insync's connect-handshake snoop block sets `_reqIdSeq` from
    # the first nextValidId IBKR sends, but that value can be stale
    # after a rapid reconnect / gateway container recreation: it may
    # come back BELOW the highest order id this clientId already used
    # today. Without a resync, `getReqId()` then hands out an id IBKR
    # has already seen → Error 103, order rejected, fill can still land
    # → orphan (2026-05-14 incident).
    #
    # ib_insync 0.9.86's Wrapper.nextValidId is a no-op, so post-
    # handshake `reqIds(-1)` responses are silently dropped. The patch
    # installed at module import (see `_install_nextvalidid_patch`)
    # wraps that handler to actually call `updateReqId` (max() math)
    # AND bump `_nvi_received_count` so this code can confirm IBKR
    # replied. Without the patch, the entire resync below is a no-op.
    try:
        # F-IDH-001: belt-and-suspenders FENCE — force `_reqIdSeq` above
        # the persisted HWM BEFORE we trust IBKR's response. Even if
        # IBKR's nextValidId comes back stale, this guarantees we don't
        # hand out an id we've already used today.
        _reconcile_seq_with_persisted_hwm(ib)

        seq_before = getattr(ib.client, "_reqIdSeq", None)
        nvi_before = _nvi_received_count[0]
        ib.client.reqIds(-1)
        # Poll up to 2s in 50ms slices for IBKR's nextValidId reply.
        # Usual latency is <100ms; slow gateways can take up to 1s.
        for _ in range(40):
            ib.sleep(0.05)
            if _nvi_received_count[0] > nvi_before:
                break
        seq_after = getattr(ib.client, "_reqIdSeq", None)
        if _nvi_received_count[0] > nvi_before:
            log.info(
                "post-connect reqIds resync: before=%s, after=%s — "
                "IBKR replied, seq at high-water-mark.",
                seq_before, seq_after,
            )
        else:
            log.error(
                "post-connect reqIds(-1) timed out — no nextValidId "
                "from IBKR within 2s (seq stuck at %s). Next order "
                "may hit Error 103 (Duplicate order id).", seq_before,
            )
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", "reqids_no_response",
                    f"reqIds(-1) timed out — IBKR did not return a "
                    f"nextValidId within 2s (seq stuck at "
                    f"{seq_before}). _reqIdSeq cannot be confirmed "
                    f"against IBKR's high-water-mark; next order may "
                    f"collide with an id IBKR already saw today and "
                    f"hit Error 103 (Duplicate order id) — the "
                    f"2026-05-14 orphan-class incident. Operator: "
                    f"bounce the gateway or restart the trading-server "
                    f"unit.",
                    seq_before=seq_before, client_id=used_client_id,
                )
            except Exception:
                pass
    except Exception:
        log.exception("post-connect order-id resync (reqIds) failed")

    # Bug 5 (Tier 1 safety, 2026-05-14): on a FALLBACK clientId connect,
    # orders we placed earlier today under the PRIMARY clientId are
    # invisible to this connection — `cancel_order` / `openTrades()`
    # only see orders bound to the current clientId, so a working order
    # under the now-zombie primary id is effectively orphaned. Mitigation:
    # `reqAllOpenOrders` is a one-shot RPC that returns ALL open orders
    # at IBKR across every clientId. Enumerate them post-connect, log
    # them, and page the operator if any exist — they may need a manual
    # cancel via the TWS desktop or a primary-id reconnect.
    #
    # T1.5: await IBKR's openOrderEndEvent instead of a blind 1s sleep.
    # On a slow gateway, 1s wasn't enough → `openTrades()` returned
    # empty → orphan alert silently no-op'd. Now we wait for the
    # end-of-stream sentinel up to 5s.
    enum_failed = False
    try:
        end_evt = threading.Event()
        def _on_end():
            end_evt.set()
        try:
            ib.client.openOrderEndEvent += _on_end
        except Exception:
            # Older ib_insync may not expose openOrderEndEvent; fall
            # back to a 1.5s sleep but log it so we know the wait was
            # less reliable than intended.
            log.warning("ib.client.openOrderEndEvent not available; "
                        "falling back to fixed sleep")
            end_evt = None
        ib.client.reqAllOpenOrders()
        if end_evt is not None:
            for _ in range(100):  # up to 5s total
                ib.sleep(0.05)
                if end_evt.is_set():
                    break
            try:
                ib.client.openOrderEndEvent -= _on_end
            except Exception:
                pass
            if not end_evt.is_set():
                log.warning("reqAllOpenOrders: openOrderEnd did NOT "
                            "fire within 5s — orphan visibility for "
                            "this connect cycle is best-effort")
                enum_failed = True
        else:
            ib.sleep(1.5)
        open_trades = list(ib.openTrades())
        if open_trades:
            details = []
            for t in open_trades:
                try:
                    px = getattr(t.order, "lmtPrice", None) or getattr(t.order, "auxPrice", None) or "?"
                    details.append(
                        f"id={t.order.orderId} clientId={getattr(t.order, 'clientId', '?')} "
                        f"{t.contract.symbol} {t.order.action} {t.order.totalQuantity} "
                        f"@ {px} status={t.orderStatus.status}"
                    )
                except Exception:
                    details.append(f"<trade describe failed: {t!r}>")
            on_fallback = (used_client_id != base_client_id)
            severity = "CRIT" if on_fallback else "HIGH"
            log.warning("[IBKR] %d open order(s) at IBKR after connect (clientId=%d, fallback=%s): %s",
                        len(open_trades), used_client_id, on_fallback, "; ".join(details))
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    severity, "ibkr_open_orders_at_connect",
                    f"Found {len(open_trades)} open order(s) at IBKR after "
                    f"connect on clientId={used_client_id} "
                    f"(primary={base_client_id}, on_fallback={on_fallback}). "
                    f"On a fallback connect, orders bound to the primary "
                    f"clientId are invisible to this connection's "
                    f"cancel_order/openTrades — they may be ORPHANED. "
                    f"Investigate via TWS desktop or wait for primary-id "
                    f"reconnect. Details: {'; '.join(details)}",
                    used_client_id=used_client_id,
                    primary_client_id=base_client_id,
                    on_fallback=on_fallback,
                    open_order_count=len(open_trades),
                )
            except Exception:
                pass
        elif enum_failed and used_client_id != base_client_id:
            # Enumeration didn't conclude AND we're on a fallback
            # clientId — exactly when orphan visibility matters most.
            # Surface the lack of confirmation so the operator knows
            # the post-connect orphan check is unreliable for this
            # cycle (not just "no orphans found").
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "HIGH", "ibkr_open_orders_enum_unconfirmed",
                    f"Post-connect reqAllOpenOrders enumeration did not "
                    f"complete (openOrderEnd never fired) on FALLBACK "
                    f"clientId={used_client_id} (primary={base_client_id}). "
                    f"Cannot confirm whether orphan orders exist under "
                    f"the zombie primary clientId. Operator: check TWS "
                    f"manually for any TSLA option orders.",
                    used_client_id=used_client_id,
                    primary_client_id=base_client_id,
                )
            except Exception:
                pass
    except Exception:
        log.exception("post-connect open-order enumeration failed (non-fatal)")
        # If enumeration RAISED on a fallback connect, that's strictly
        # worse than the silent no-op above — orphan visibility is zero.
        if used_client_id != base_client_id:
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", "ibkr_open_orders_enum_raised_on_fallback",
                    f"Post-connect reqAllOpenOrders enumeration RAISED "
                    f"on FALLBACK clientId={used_client_id} (primary="
                    f"{base_client_id}). Orphan-order visibility is "
                    f"ZERO for this connect cycle. Investigate immediately.",
                    used_client_id=used_client_id,
                    primary_client_id=base_client_id,
                )
            except Exception:
                pass

    _ib_client = ib
    log.info("Connected to IBKR on port %d (clientId=%d, mode=%s)",
             port, client_id, "live" if is_live else "paper")
    return _ib_client


def get_competing_session_state() -> Optional[dict]:
    """Most recent competing-session signal, or None when clean.

    A non-None return means another IBKR client (TWS desktop, IBKR
    Mobile, another API consumer) recently logged in and either kicked
    our gateway off or forced it into read-only API mode."""
    return _competing_session_state


def clear_competing_session_state() -> None:
    """Clear the competing-session flag after a successful reconnect."""
    global _competing_session_state
    _competing_session_state = None


def disconnect_ib_client() -> None:
    """Tear down the trading-side IB connection. Used by the central
    mode swap so the next ib call picks up the new gateway port +
    clientId.

    Marshalled through the worker thread because ib_insync raises on
    cross-thread disconnects."""
    global _ib_client

    def _inner():
        global _ib_client
        ib = _ib_client
        _ib_client = None
        if ib is None:
            return
        try:
            if ib.isConnected():
                ib.disconnect()
        except Exception:
            log.exception("ib_client disconnect failed")

    # Lazy import — `_ib_call` lives in ib_call.py which imports from us.
    from project003.broker.ib_call import _ib_call
    try:
        _ib_call(_inner)
    except Exception:
        _ib_client = None
