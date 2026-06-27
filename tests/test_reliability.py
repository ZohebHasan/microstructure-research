"""Tests for the reliability primitives.

Covers:
  - alert log roundtrip + ring buffer cap
  - watchdog: tick keeps healthy, idle past timeout fires CRIT, recovery
    fires INFO
  - divergence monitor: matches stay quiet, brief mismatch within grace stays
    quiet, sustained mismatch fires CRIT, reconverge fires INFO
  - idempotency: lookup miss → None; store + lookup roundtrips; expiry by TTL
  - weight checksum: first call records baseline, second call returns OK,
    tampered file flips status to MISMATCH and emits CRIT alert
  - boot_banner: prints startup audit, records INFO alert
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest


@pytest.fixture
def reliability(monkeypatch, tmp_path):
    """Load reliability module with all paths redirected to a tmp dir."""
    from project003 import reliability as r
    monkeypatch.setattr(r, "_RUNTIME", tmp_path)
    monkeypatch.setattr(r, "_ALERT_LOG", tmp_path / "alerts.jsonl")
    monkeypatch.setattr(r, "_WEIGHTS_MANIFEST", tmp_path / "weights_manifest.json")
    # Reset module-level recent-alerts buffer for test isolation.
    r._recent_alerts.clear()
    return r


# ─── Alerts ────────────────────────────────────────────────────────────

def test_alert_writes_jsonl_and_buffers(reliability):
    rec = reliability.alert("WARN", "test", "hello", k="v")
    assert rec["level"] == "WARN"
    assert rec["source"] == "test"
    log = reliability._ALERT_LOG.read_text(encoding="utf-8").strip().splitlines()
    assert len(log) == 1
    parsed = json.loads(log[0])
    assert parsed["payload"] == {"k": "v"}
    assert reliability.get_recent_alerts(10)[-1]["message"] == "hello"


def test_recent_alerts_capped_at_max(reliability):
    cap = reliability._RECENT_ALERTS_MAX
    for i in range(cap + 50):
        reliability.alert("INFO", "t", f"m{i}")
    recent = reliability.get_recent_alerts(cap + 100)
    assert len(recent) == cap
    assert recent[-1]["message"] == f"m{cap + 49}"


# ─── Watchdog ──────────────────────────────────────────────────────────

def test_watchdog_quiet_when_ticking(reliability):
    wd = reliability.Watchdog("test", timeout_s=0.3, check_interval_s=0.05)
    wd.start()
    try:
        for _ in range(8):
            time.sleep(0.05)
            wd.tick()
        crits = [a for a in reliability.get_recent_alerts(50)
                 if a["source"] == "watchdog" and a["level"] == "CRIT"]
        assert crits == []
    finally:
        wd.stop()


def test_watchdog_alerts_when_stale_then_recovers(reliability):
    wd = reliability.Watchdog("stall_test", timeout_s=0.2, check_interval_s=0.05)
    wd.start()
    try:
        time.sleep(0.6)  # let it stall
        crits = [a for a in reliability.get_recent_alerts(50)
                 if a["level"] == "CRIT" and "stall_test" in a["message"]]
        assert len(crits) == 1
        wd.tick()  # recover
        time.sleep(0.1)
        infos = [a for a in reliability.get_recent_alerts(50)
                 if a["level"] == "INFO" and "stall_test" in a["message"]]
        assert len(infos) == 1
    finally:
        wd.stop()


# DivergenceMonitor removed 2026-05-15 — divergence detection consolidated
# into services/periodic_reconcile.py (single alert source).


# ─── Idempotency ───────────────────────────────────────────────────────

def test_idempotency_lookup_miss_returns_none(reliability):
    s = reliability.IdempotencyStore(ttl_s=10.0)
    assert s.lookup("missing") is None
    assert s.lookup("") is None


def test_idempotency_store_and_lookup_roundtrip(reliability):
    s = reliability.IdempotencyStore(ttl_s=10.0)
    s.store("k1", {"trade_id": "t1", "status": "working"})
    got = s.lookup("k1")
    assert got == {"trade_id": "t1", "status": "working"}


def test_idempotency_ttl_expiry(reliability):
    s = reliability.IdempotencyStore(ttl_s=0.05)
    s.store("k1", {"x": 1})
    assert s.lookup("k1") == {"x": 1}
    time.sleep(0.1)
    assert s.lookup("k1") is None


def test_idempotency_empty_key_no_op(reliability):
    s = reliability.IdempotencyStore(ttl_s=10.0)
    s.store("", {"x": 1})
    assert s.lookup("") is None


# ─── Weight checksums ──────────────────────────────────────────────────

def test_weights_first_call_records_baseline(reliability, tmp_path):
    f = tmp_path / "w.bin"
    f.write_bytes(b"weights v1")
    summary = reliability.verify_weights(f)
    assert summary[str(f)] == "RECORDED"
    manifest = json.loads(reliability._WEIGHTS_MANIFEST.read_text(encoding="utf-8"))
    assert str(f) in manifest


def test_weights_unchanged_returns_ok(reliability, tmp_path):
    f = tmp_path / "w.bin"
    f.write_bytes(b"weights v1")
    reliability.verify_weights(f)
    summary = reliability.verify_weights(f)
    assert summary[str(f)] == "OK"


def test_weights_tampered_alerts_crit(reliability, tmp_path):
    f = tmp_path / "w.bin"
    f.write_bytes(b"weights v1")
    reliability.verify_weights(f)
    f.write_bytes(b"TAMPERED")
    summary = reliability.verify_weights(f)
    assert summary[str(f)] == "MISMATCH"
    crits = [a for a in reliability.get_recent_alerts(50)
             if a["source"] == "weights" and a["level"] == "CRIT"]
    assert len(crits) == 1


def test_weights_missing_file_alerts_crit(reliability, tmp_path):
    f = tmp_path / "missing.bin"
    summary = reliability.verify_weights(f)
    assert summary[str(f)] == "MISSING"
    crits = [a for a in reliability.get_recent_alerts(50)
             if a["source"] == "weights" and a["level"] == "CRIT"]
    assert len(crits) == 1


# ─── Boot banner ───────────────────────────────────────────────────────

def test_boot_banner_records_alert_and_returns_info(reliability):
    info = reliability.boot_banner()
    assert info["mode"] in ("paper", "live")
    assert info["ibkr_port"] in (4001, 4002)
    boot_alerts = [a for a in reliability.get_recent_alerts(50)
                   if a["source"] == "boot"]
    assert len(boot_alerts) == 1
    assert boot_alerts[0]["level"] == "INFO"
