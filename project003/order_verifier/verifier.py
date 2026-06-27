"""Order audit + watchdog + drift reconciler.

One singleton per process. Threadsafe.

Audit table (SQLite, in `project003/runtime/order_audit.db`):
    id INTEGER PK
    intent_ts_ns INTEGER         -- monotonic ns at intent record
    intent_ts_iso TEXT           -- wall clock for humans
    owner TEXT NOT NULL          -- model001 / model002 / live_test / broker_stop / manual
    intent TEXT NOT NULL         -- ENTRY / EXIT / CANCEL / DISASTER_STOP
    side TEXT NOT NULL           -- BUY / SELL
    osi_symbol TEXT NOT NULL
    qty_intended INTEGER NOT NULL
    limit_price REAL
    trade_id TEXT                -- caller's logical trade id

    placed_ts_iso TEXT           -- when we got an IBKR orderId back
    ibkr_order_id INTEGER        -- IBKR transient (per-client)
    ibkr_perm_id INTEGER         -- IBKR permanent (across reconnects)

    last_status TEXT             -- IBKR last observed status
    last_status_ts_iso TEXT
    filled_qty INTEGER DEFAULT 0
    avg_fill_price REAL
    error TEXT                   -- IBKR error code/message if rejected

    terminal_ts_iso TEXT         -- when audit moved to a final state
    final_state TEXT             -- FILLED / PARTIAL_FILLED / CANCELLED / REJECTED / TIMED_OUT
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

# --- Tuneables ---------------------------------------------------------------
STUCK_TIMEOUT_S = 30.0          # cancel orders stuck in non-terminal state for this long
# DRIFT_INTERVAL_S was the cadence of the deleted drift reconciler.
DRIFT_GRACE_S = 8.0             # tolerate brief drift during fills propagating
WATCHDOG_TICK_S = 5.0           # how often the stuck-order watchdog wakes

TERMINAL_STATES = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
NON_TERMINAL_PLACEABLE_STATES = {
    "PendingSubmit", "PreSubmitted", "Submitted", "ApiPending",
}


# --- Data --------------------------------------------------------------------
@dataclass
class OrderIntent:
    audit_id: int
    owner: str
    intent: str       # ENTRY / EXIT / CANCEL / DISASTER_STOP
    side: str         # BUY / SELL
    osi_symbol: str
    qty_intended: int
    limit_price: Optional[float]
    trade_id: Optional[str]
    intent_ts_ns: int
    placed: bool = False
    terminal: bool = False
    ibkr_order_id: Optional[int] = None
    ibkr_perm_id: Optional[int] = None


# --- Verifier core -----------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_audit (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_ts_ns      INTEGER NOT NULL,
    intent_ts_iso     TEXT    NOT NULL,
    owner             TEXT    NOT NULL,
    intent            TEXT    NOT NULL,
    side              TEXT    NOT NULL,
    osi_symbol        TEXT    NOT NULL,
    qty_intended      INTEGER NOT NULL,
    limit_price       REAL,
    trade_id          TEXT,

    placed_ts_iso     TEXT,
    ibkr_order_id     INTEGER,
    ibkr_perm_id      INTEGER,

    last_status       TEXT,
    last_status_ts_iso TEXT,
    filled_qty        INTEGER NOT NULL DEFAULT 0,
    avg_fill_price    REAL,
    error             TEXT,

    terminal_ts_iso   TEXT,
    final_state       TEXT
);
CREATE INDEX IF NOT EXISTS idx_order_audit_terminal ON order_audit(final_state);
CREATE INDEX IF NOT EXISTS idx_order_audit_ibkr_order_id ON order_audit(ibkr_order_id);
CREATE INDEX IF NOT EXISTS idx_order_audit_owner ON order_audit(owner);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class OrderVerifier:
    """Singleton — get via `get_verifier()`. NOT instantiated by callers."""

    def __init__(self, db_path: Optional[Path] = None):
        # F1 fix (2026-05-14 audit): default to the mode-aware path so
        # paper and live audit data NEVER share a DB. Without this, the
        # watchdog could fire `reqGlobalCancel` against the live account
        # because a paper-side stuck-order row exceeded the timeout.
        if db_path is None:
            from project003 import state_paths
            db_path = state_paths.order_audit_db()
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._watchdog_thread: Optional[threading.Thread] = None
        # `_drift_thread` was deleted with the drift reconciler.
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            c = sqlite3.connect(str(self._db_path), check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout = 5000")
            self._local.conn = c
        return self._local.conn

    def _init_db(self):
        c = self._conn()
        c.executescript(_SCHEMA)
        c.commit()

    def reset_state(self) -> None:
        """Truncate the `order_audit` table. Paper-mode daily-reset only.

        Callers verify a flat system before calling; this method only
        enforces the paper-mode guard. Used by
        `services/paper_daily_reset.py`.
        """
        from project003 import state_paths
        if state_paths.mode_suffix() != "paper":
            raise RuntimeError(
                "OrderVerifier.reset_state called outside paper mode"
            )
        with self._lock:
            c = self._conn()
            c.execute("DELETE FROM order_audit")
            c.commit()

    # ── Lifecycle API ────────────────────────────────────────────────

    def record_intent(self, *, owner: str, intent: str, side: str,
                      osi_symbol: str, qty: int,
                      limit_price: Optional[float] = None,
                      trade_id: Optional[str] = None) -> int:
        """Record the INTENT to place an order, BEFORE the broker call.
        Returns the audit_id — caller must pass this to record_placed/etc.
        """
        intent_ts_ns = time.perf_counter_ns()
        intent_ts_iso = _now_iso()
        with self._lock:
            c = self._conn()
            cur = c.execute(
                "INSERT INTO order_audit "
                "(intent_ts_ns, intent_ts_iso, owner, intent, side, "
                " osi_symbol, qty_intended, limit_price, trade_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (intent_ts_ns, intent_ts_iso, owner, intent.upper(),
                 side.upper(), osi_symbol, int(qty), limit_price, trade_id),
            )
            audit_id = int(cur.lastrowid)
            c.commit()
        log.info("OV intent#%d owner=%s %s %s %s qty=%d lmt=%s",
                 audit_id, owner, intent, side, osi_symbol, qty, limit_price)
        return audit_id

    def record_placed(self, audit_id: int, *,
                      ibkr_order_id: Optional[int],
                      ibkr_perm_id: Optional[int] = None) -> None:
        """Caller got an IBKR orderId back. Audit row now waits for status."""
        with self._lock:
            c = self._conn()
            c.execute(
                "UPDATE order_audit SET "
                "placed_ts_iso=?, ibkr_order_id=?, ibkr_perm_id=? "
                "WHERE id=?",
                (_now_iso(), ibkr_order_id, ibkr_perm_id, audit_id),
            )
            c.commit()

    def record_status(self, audit_id: int, status: str, *,
                      filled_qty: int = 0,
                      avg_fill_price: Optional[float] = None) -> None:
        """Updated mid-flight status (PendingSubmit / Submitted / etc.)."""
        with self._lock:
            c = self._conn()
            c.execute(
                "UPDATE order_audit SET "
                "last_status=?, last_status_ts_iso=?, "
                "filled_qty=COALESCE(?, filled_qty), "
                "avg_fill_price=COALESCE(?, avg_fill_price) "
                "WHERE id=?",
                (status, _now_iso(),
                 int(filled_qty) if filled_qty else None,
                 avg_fill_price, audit_id),
            )
            c.commit()

    def record_terminal(self, audit_id: int, final_state: str, *,
                        filled_qty: Optional[int] = None,
                        avg_fill_price: Optional[float] = None,
                        error: Optional[str] = None) -> None:
        """Audit row is done. final_state in
        {FILLED, PARTIAL_FILLED, CANCELLED, REJECTED, TIMED_OUT}."""
        with self._lock:
            c = self._conn()
            c.execute(
                "UPDATE order_audit SET "
                "terminal_ts_iso=?, final_state=?, "
                "filled_qty=COALESCE(?, filled_qty), "
                "avg_fill_price=COALESCE(?, avg_fill_price), "
                "error=COALESCE(?, error) "
                "WHERE id=?",
                (_now_iso(), final_state.upper(),
                 int(filled_qty) if filled_qty is not None else None,
                 avg_fill_price, error, audit_id),
            )
            c.commit()
        log.info("OV terminal#%d state=%s filled=%s err=%s",
                 audit_id, final_state, filled_qty, error)

    # ── Queries ──────────────────────────────────────────────────────

    def get_recent(self, limit: int = 50) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT * FROM order_audit ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_non_terminal(self) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT * FROM order_audit WHERE final_state IS NULL "
            "ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Watchdog: hung orders ────────────────────────────────────────

    def _watchdog_loop(self):
        """Cancel orders stuck in non-terminal state for STUCK_TIMEOUT_S.

        This is the watcher that would have caught today's afternoon bug:
        a PendingSubmit from the broker-stop manager that locked the
        account against new SELLs.
        """
        log.info("OV watchdog started (timeout=%ss)", STUCK_TIMEOUT_S)
        while not self._stop.wait(WATCHDOG_TICK_S):
            try:
                self._watchdog_sweep_once()
            except Exception:
                log.exception("OV watchdog sweep raised")

    def _watchdog_sweep_once(self):
        rows = self.get_non_terminal()
        if not rows:
            return
        now_iso = _now_iso()
        now_dt = datetime.now(timezone.utc)
        stuck_audit_ids: list[int] = []
        for r in rows:
            placed_iso = r.get("placed_ts_iso") or r.get("intent_ts_iso")
            try:
                placed_dt = datetime.fromisoformat(placed_iso)
                age_s = (now_dt - placed_dt).total_seconds()
            except Exception:
                continue
            last_status = r.get("last_status") or ""
            if age_s > STUCK_TIMEOUT_S and last_status not in TERMINAL_STATES:
                stuck_audit_ids.append(int(r["id"]))
                # Mark TIMED_OUT in audit; broker cancel is best-effort.
                self.record_terminal(
                    int(r["id"]), "TIMED_OUT",
                    error=f"non-terminal for {age_s:.1f}s last_status={last_status!r}",
                )
                log.warning(
                    "OV stuck order #%d owner=%s %s %s age=%.1fs last_status=%s → TIMED_OUT",
                    r["id"], r["owner"], r["side"], r["osi_symbol"],
                    age_s, last_status or "(none)",
                )
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", "order_stuck",
                        f"order intent #{r['id']} stuck >{STUCK_TIMEOUT_S}s "
                        f"in {last_status or '(no status)'} — timed out by verifier",
                        audit_id=int(r["id"]),
                        owner=r["owner"],
                        osi_symbol=r["osi_symbol"],
                        age_s=round(age_s, 1),
                    )
                except Exception:
                    pass
        if stuck_audit_ids:
            # F2 fix (2026-05-14 audit): per-order cancel rather than
            # reqGlobalCancel. Wiping every working order on the
            # account because one paper-side row got stuck was the
            # exact account-flatten risk that paired with the F1
            # mode-leak issue. Now we cancel only the specific stuck
            # orderId(s); reqGlobalCancel remains available as a manual
            # operator action via the system route.
            try:
                from project003.broker.services import _get_ib_client, _ib_call
                # BF1 (2026-05-14 pass-3): the original F2 read
                # `broker_order_id`/`perm_id` — columns that DO NOT
                # exist in the `order_audit` schema (they're
                # `ibkr_order_id` / `ibkr_perm_id`). `dict.get` returned
                # None for both, so `stuck_keys` was always empty and
                # the targeted-cancel was dead code. Fixed to the real
                # column names.
                stuck_keys: list = []
                for r in rows:
                    if int(r["id"]) in stuck_audit_ids:
                        oid = r.get("ibkr_order_id") or r.get("ibkr_perm_id")
                        if oid:
                            stuck_keys.append(int(oid))

                if stuck_keys:
                    def _targeted_cancel():
                        ib = _get_ib_client()
                        cancelled = 0
                        # Walk open trades; cancel only ones we care about.
                        for tr in list(ib.openTrades() or []):
                            try:
                                oid = int(getattr(tr.order, "orderId", 0))
                                pid = int(getattr(tr.order, "permId", 0))
                            except Exception:
                                continue
                            if oid in stuck_keys or pid in stuck_keys:
                                try:
                                    ib.cancelOrder(tr.order)
                                    cancelled += 1
                                except Exception:
                                    pass
                        return cancelled
                    n = _ib_call(_targeted_cancel)
                    log.info("OV targeted-cancel issued for %d order(s); "
                             "audit_rows=%d", n or 0, len(stuck_audit_ids))
                else:
                    log.warning(
                        "OV stuck rows have no ibkr_order_id/ibkr_perm_id "
                        "to target-cancel (audit_ids=%s) — leaving orders "
                        "alone; operator must reqGlobalCancel manually",
                        stuck_audit_ids,
                    )
            except Exception:
                log.exception("OV targeted-cancel failed")

    # ── Drift reconciler — DELETED 2026-05-15 ─────────────────────────
    # The periodic IBKR-vs-audit check was deleted along with the
    # phantom-row closer. Reasoning: it overlapped with
    # `services/periodic_reconcile.py`, which already compares IBKR
    # positions/orders to registry/scheduler/allocator state. Two
    # alerters watching the same condition produced false noise
    # (`ibkr_orders_outside_audit`, 18× during the 2026-05-15 cash
    # test, every one a false positive because audit rows lacked
    # perm_id). The audit DB itself is kept — `record_intent`,
    # `record_placed`, `record_terminal` still write rows so we have
    # the per-order trail for forensics. Just no periodic comparison.

    # ── Start/stop ───────────────────────────────────────────────────

    def start_watchdog(self):
        if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
            return
        self._stop.clear()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, daemon=True, name="ov-watchdog",
        )
        self._watchdog_thread.start()

    def stop_watchdog(self):
        self._stop.set()


# ── Module-level singleton + facade ──────────────────────────────────

_verifier: Optional[OrderVerifier] = None
_verifier_lock = threading.Lock()


def get_verifier() -> OrderVerifier:
    global _verifier
    if _verifier is None:
        with _verifier_lock:
            if _verifier is None:
                _verifier = OrderVerifier()
                # F1 fix: register cache invalidator so mode-swap flushes
                # the singleton and the next get_verifier() rebinds to
                # the new mode's audit DB.
                try:
                    from project003 import state_paths
                    state_paths.register_invalidator(_reset_verifier_cache)
                except Exception:
                    pass
    return _verifier


def _reset_verifier_cache() -> None:
    """Called by state_paths.reset_caches() on mode swap."""
    global _verifier
    with _verifier_lock:
        if _verifier is not None:
            try:
                _verifier.stop_watchdog()
            except Exception:
                pass
        _verifier = None


def record_intent(**kwargs) -> int:
    return get_verifier().record_intent(**kwargs)


def record_placed(audit_id: int, **kwargs) -> None:
    get_verifier().record_placed(audit_id, **kwargs)


def record_status(audit_id: int, status: str, **kwargs) -> None:
    get_verifier().record_status(audit_id, status, **kwargs)


def record_terminal(audit_id: int, final_state: str, **kwargs) -> None:
    get_verifier().record_terminal(audit_id, final_state, **kwargs)


def start_watchdog():
    get_verifier().start_watchdog()


def stop_watchdog():
    get_verifier().stop_watchdog()


def get_recent(limit: int = 50) -> list[dict]:
    return get_verifier().get_recent(limit)
