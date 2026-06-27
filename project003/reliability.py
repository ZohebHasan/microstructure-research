"""Reliability primitives — alerts, watchdog, idempotency, weight checksums.

This module is the single home for cross-cutting reliability code. It is
purposefully dependency-light so it can be imported from any layer.

Components:
  alerts        — append-only structured log of operationally interesting
                  events. The UI surfaces the last N. Each entry has level,
                  source, message, and optional structured payload.
  watchdog      — heartbeat tracker for the reconcile loop. If the loop
                  hasn't ticked in WATCHDOG_TIMEOUT_S seconds, we alert.
  divergence    — counts how long ibkr_qty != registry_qty. Sustained
                  mismatch fires an alert (the "silent disaster stop"
                  failure mode would have triggered this).
  idempotency   — request-key dedup with TTL. Prevents double-clicks /
                  network retries from creating duplicate entries.
  boot banner   — startup audit log: mode, port, weight checksum status.
  weight check  — record-once, verify-always SHA256 of model weight files.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from project003 import state_paths as _state_paths

ET = ZoneInfo("America/New_York")
_PROJECT_ROOT = Path(__file__).resolve().parent
_RUNTIME = _PROJECT_ROOT / "runtime"
_ALERT_LOG = _RUNTIME / "alerts.jsonl"
_RECENT_ALERTS_MAX = 100
_WEIGHTS_MANIFEST = _RUNTIME / "weights_manifest.json"

_lock = threading.RLock()
_recent_alerts: list[dict] = []

# F48 fix (2026-05-14 audit): rotate alerts.jsonl at 5 MB so it can't
# grow unbounded (a runaway alert loop could 1000x it overnight).
_ALERT_LOG_MAX_BYTES = 5 * 1024 * 1024
_ALERT_LOG_ROTATIONS = 5

# F49 fix (2026-05-14 audit): source-side dedup. Each caller used to
# track its own dedup; a new caller that forgets (e.g. a per-tick
# retry loop) would flood the file + spawn one notifier thread per
# CRIT. We suppress an identical (level, source, message) within a
# short TTL and count the suppressions.
_ALERT_DEDUP_TTL_S = 5.0
_alert_dedup: dict[tuple, float] = {}   # (level,source,message) → last_ts
_alert_suppressed: dict[tuple, int] = {}  # → suppressed count


def _rotate_alert_log_if_needed() -> None:
    """Caller holds _lock. Rotate alerts.jsonl when it exceeds the cap."""
    try:
        if not _ALERT_LOG.exists():
            return
        if _ALERT_LOG.stat().st_size < _ALERT_LOG_MAX_BYTES:
            return
        # Shift .N → .N+1, drop the oldest.
        for i in range(_ALERT_LOG_ROTATIONS - 1, 0, -1):
            src = _ALERT_LOG.with_suffix(f".jsonl.{i}")
            dst = _ALERT_LOG.with_suffix(f".jsonl.{i + 1}")
            if src.exists():
                src.replace(dst)
        _ALERT_LOG.replace(_ALERT_LOG.with_suffix(".jsonl.1"))
    except Exception:
        pass

# F-OBS-001: external notifier registry. Each notifier is a callable
# `f(record_dict) -> None`. The `alert()` function fans CRIT records out
# to every registered notifier on a daemon thread so a slow remote call
# (Slack timeout, SMS gateway hang) doesn't block the caller. Notifiers
# are app-level wiring (e.g. webhook, SMTP). Register at startup via
# `register_notifier(callable)`. Default ships empty — the caller's
# environment controls what gets paged.
_notifiers: list = []


def register_notifier(notifier) -> None:
    """Append an external notifier `f(record_dict)`. Called from a daemon
    thread per CRIT/HIGH alert; must be exception-safe."""
    with _lock:
        if notifier not in _notifiers:
            _notifiers.append(notifier)


def _fan_out_to_notifiers(rec: dict) -> None:
    """Internal: run every notifier in a daemon thread. Swallow per-
    notifier exceptions so one broken integration can't suppress the rest."""
    with _lock:
        notifiers = list(_notifiers)
    if not notifiers:
        return
    def _runner():
        for n in notifiers:
            try:
                n(rec)
            except Exception:
                # Don't recurse — print only, no alert.
                print(f"[reliability] notifier {n!r} raised — ignoring",
                      flush=True)
    threading.Thread(target=_runner, daemon=True,
                     name=f"alert-fanout-{rec.get('source','?')}").start()


# ── Alerts ─────────────────────────────────────────────────────────────

def alert(level: str, source: str, message: str, **payload: Any) -> dict:
    """Record a structured alert. `level` is INFO/WARN/CRIT. Caller is
    expected to pass `source` as a short identifier (e.g. "watchdog",
    "divergence", "boot"). Returns the recorded dict so the caller can
    log it themselves."""
    _now = _dt.datetime.now(_dt.timezone.utc).timestamp()
    _level = str(level).upper()
    _dedup_key = (_level, source, message)
    rec = {
        "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds"),
        "ts_et": _dt.datetime.now(ET).isoformat(timespec="seconds"),
        "level": _level,
        "source": source,
        "message": message,
        "mode": _state_paths.mode_suffix(),
        "payload": payload or {},
    }
    with _lock:
        # F49: dedup identical alerts within the TTL. Suppressed dups
        # are counted; the first alert after the TTL expires carries a
        # `suppressed_since_last` payload field so the operator sees
        # the burst was throttled.
        last = _alert_dedup.get(_dedup_key, 0.0)
        if (_now - last) < _ALERT_DEDUP_TTL_S:
            _alert_suppressed[_dedup_key] = _alert_suppressed.get(_dedup_key, 0) + 1
            _alert_dedup[_dedup_key] = _now
            return rec  # suppressed — do NOT write/print/fan-out
        suppressed = _alert_suppressed.pop(_dedup_key, 0)
        if suppressed:
            rec["payload"]["suppressed_since_last"] = suppressed
        _alert_dedup[_dedup_key] = _now

        _RUNTIME.mkdir(parents=True, exist_ok=True)
        # F48: rotate before appending.
        _rotate_alert_log_if_needed()
        try:
            with _ALERT_LOG.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        except Exception:
            pass
        _recent_alerts.append(rec)
        if len(_recent_alerts) > _RECENT_ALERTS_MAX:
            del _recent_alerts[: len(_recent_alerts) - _RECENT_ALERTS_MAX]
    sup_note = (f" (+{rec['payload']['suppressed_since_last']} suppressed)"
                if rec["payload"].get("suppressed_since_last") else "")
    print(f"[ALERT/{rec['level']}] {source}: {message}{sup_note}", flush=True)
    # Fan out HIGH and CRIT alerts to external notifiers. INFO/WARN stay
    # local (the issues feed surfaces them) to keep external traffic
    # focused on actionable signals.
    if rec["level"] in ("HIGH", "CRIT", "CRITICAL"):
        _fan_out_to_notifiers(rec)
    return rec


def get_recent_alerts(limit: int = 20) -> list[dict]:
    with _lock:
        return list(_recent_alerts[-max(int(limit), 0):])


# ── Reconcile watchdog ─────────────────────────────────────────────────

class Watchdog:
    """Heartbeat tracker. The reconcile loop calls `tick()` every iteration.
    A separate timer thread checks `last_tick` periodically and alerts
    if it's stale."""

    def __init__(self, name: str, *, timeout_s: float = 10.0,
                 check_interval_s: float = 5.0):
        self.name = name
        self.timeout_s = float(timeout_s)
        self.check_interval_s = float(check_interval_s)
        self._last_tick = time.time()
        self._stale_alerted = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()

    def tick(self) -> None:
        with self._lock:
            self._last_tick = time.time()
            if self._stale_alerted:
                # Came back to life
                self._stale_alerted = False
                alert("INFO", "watchdog",
                      f"{self.name} heartbeat resumed",
                      idle_for_s=None)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"watchdog-{self.name}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.check_interval_s)
            with self._lock:
                idle = time.time() - self._last_tick
                if idle > self.timeout_s and not self._stale_alerted:
                    self._stale_alerted = True
                    alert("CRIT", "watchdog",
                          f"{self.name} stalled — no tick for {idle:.1f}s",
                          idle_for_s=round(idle, 2),
                          timeout_s=self.timeout_s)


# Single global watchdog for the reconcile loop.
reconcile_watchdog = Watchdog("reconcile_loop", timeout_s=10.0,
                              check_interval_s=5.0)


# Divergence detection now lives entirely in services/periodic_reconcile.py
# (10s loop with 12s drift tolerance, comparing IBKR / registry / scheduler
# state / allocator claims in one pass). The previous DivergenceMonitor
# was a per-tick alert source on the same condition — removed 2026-05-15
# to consolidate to a single alert path.


# ── Idempotency keys ───────────────────────────────────────────────────

class IdempotencyStore:
    """In-memory request-key dedup with TTL. Returns the cached response
    if a key is replayed within `ttl_s`."""

    def __init__(self, *, ttl_s: float = 60.0, max_entries: int = 4096):
        self.ttl_s = float(ttl_s)
        self.max_entries = int(max_entries)
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()

    def _gc(self, now: float) -> None:
        if len(self._store) <= self.max_entries:
            cutoff = now - self.ttl_s
            self._store = {k: v for k, v in self._store.items() if v[0] > cutoff}
            return
        # Hard cap exceeded — drop oldest half.
        items = sorted(self._store.items(), key=lambda x: x[1][0], reverse=True)
        keep = items[: self.max_entries // 2]
        self._store = dict(keep)

    def lookup(self, key: str) -> Optional[Any]:
        if not key:
            return None
        now = time.time()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            ts, value = entry
            if now - ts > self.ttl_s:
                del self._store[key]
                return None
            return value

    def store(self, key: str, value: Any) -> None:
        if not key:
            return
        now = time.time()
        with self._lock:
            self._store[key] = (now, value)
            self._gc(now)


idempotency = IdempotencyStore(ttl_s=60.0)


# ── Boot banner ────────────────────────────────────────────────────────

def boot_banner() -> dict:
    """Run at startup. Prints the startup audit and records an alert."""
    import project003.config as _cfg
    info: dict[str, Any] = {}
    info["mode"] = "live" if getattr(_cfg, "IBKR_LIVE", False) else "paper"
    info["ibkr_port"] = (getattr(_cfg, "IBKR_PORT_LIVE", None)
                        if info["mode"] == "live"
                        else getattr(_cfg, "IBKR_PORT_PAPER", None))

    banner_lines = [
        "=" * 70,
        f"  PROJECT003 BOOT — mode={info['mode']} port={info['ibkr_port']}",
        "=" * 70,
    ]
    print("\n" + "\n".join(banner_lines) + "\n", flush=True)
    alert("INFO", "boot", f"started in {info['mode']} mode",
          port=info["ibkr_port"])
    return info


# ── Weight file checksums ──────────────────────────────────────────────

def _sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(64 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def verify_weights(*paths: Path) -> dict:
    """Load `weights_manifest.json`. For any tracked file, verify SHA256
    matches. For untracked files, record current hash as the trusted
    baseline. Alerts CRIT on mismatch.
    """
    _RUNTIME.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, str] = {}
    if _WEIGHTS_MANIFEST.exists():
        try:
            manifest = json.loads(_WEIGHTS_MANIFEST.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}

    summary: dict[str, str] = {}
    dirty = False
    for path in paths:
        p = Path(path)
        if not p.exists():
            summary[str(p)] = "MISSING"
            alert("CRIT", "weights", f"weight file missing: {p}")
            continue
        h = _sha256_file(p)
        if h is None:
            summary[str(p)] = "UNREADABLE"
            alert("CRIT", "weights", f"weight file unreadable: {p}")
            continue
        prev = manifest.get(str(p))
        if prev is None:
            manifest[str(p)] = h
            summary[str(p)] = "RECORDED"
            dirty = True
        elif prev == h:
            summary[str(p)] = "OK"
        else:
            summary[str(p)] = "MISMATCH"
            alert("CRIT", "weights",
                  f"weight file checksum changed: {p}",
                  expected=prev, actual=h)
    if dirty:
        try:
            _WEIGHTS_MANIFEST.write_text(
                json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
            )
        except Exception:
            pass
    return summary
