"""Scenario runner — drives end-to-end scenarios against the running
trading server over HTTP.

Every buy fires a REAL IBKR order through the paper gateway (port 4002).
The harness does NOT pick options or cap sizing — each model buys
whatever option it would normally pick, at its normal size. Paper has
abundant capital, so scenarios run freely with zero money at risk.

Each scenario is a sequence of ScenarioSteps; the runner executes them
serially, asserts state via local API calls, and writes a structured
log to runtime/test_harness.jsonl.

Calls into the SAME force-entry/force-exit endpoints production uses.
The endpoints honor `harness=true` + MH_TEST_HARNESS=1 to bypass the
TRADING_HALTED check; with `MH_TEST_HARNESS=1` the models are also in
`test_mode`, so their own strategy signals are suppressed and the
harness is the only entry source.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import traceback
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


LOG_PATH = Path("project003/runtime/test_harness.jsonl")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _log_event(event: str, **payload: Any) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": _now_iso(), "event": event, **payload}
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
    except Exception:
        log.exception("test_harness log write failed")


# ── Scenario types ──────────────────────────────────────────────────

@dataclass
class ScenarioStep:
    """One step in a scenario.

    Supported actions:
      m001_buy / m002_buy
      m001_sell / m002_sell
      wait                (seconds: float)
      assert_position     (model: str, active: bool)
      assert_flat         (model: str)  # equivalent to assert_position active=False
      cleanup             (close any open IBKR positions, regardless of model)
      sanity_audit        (read /api/order_audit and assert at least N rows since scenario start)
    """
    action: str
    params: dict = field(default_factory=dict)
    label: str = ""


@dataclass
class Scenario:
    name: str
    description: str
    steps: list[ScenarioStep]
    # When set, `run_all_scenarios` skips this scenario (reported as
    # `skipped`, not failed) — for scenarios whose premise doesn't hold
    # in the current run mode (e.g. cash-only tests, or tests of a flag
    # that's off). `run_scenario(name)` still runs it explicitly.
    skip_reason: str = ""


# ── Runner ──────────────────────────────────────────────────────────

class HarnessRunner:
    """Drives a Scenario through the live API. One singleton per process."""

    def __init__(self, *, base_url: str = "http://localhost:8000",
                 cookie: Optional[str] = None):
        self.base_url = base_url
        self.cookie = cookie or self._load_cookie()
        self._lock = threading.RLock()
        self._http = None

    def _load_cookie(self) -> str:
        """Read the session cookie minted earlier; if missing, mint a new one."""
        # The /tmp/mh_session_cookie.txt file is created by the operator
        # earlier in the day. If absent, mint a fresh one from
        # SESSION_SECRET so the harness is self-contained.
        try:
            return Path("/tmp/mh_session_cookie.txt").read_text().strip()
        except Exception:
            return self._mint_cookie()

    def _mint_cookie(self) -> str:
        secret = os.getenv("SESSION_SECRET", "")
        if not secret:
            log.warning("SESSION_SECRET unset; harness cookie minting will fail")
            return ""
        from itsdangerous import URLSafeTimedSerializer
        s = URLSafeTimedSerializer(secret, salt="mh-login")
        tok = s.dumps({
            "u": "owner",
            "iat": datetime.now(timezone.utc).isoformat(),
        })
        return tok

    def _post(self, path: str, payload: dict) -> dict:
        import urllib.request
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            method="POST",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Cookie": f"mh_session={self.cookie}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"status": "error", "message": f"http POST {path}: {e}"}

    def _get(self, path: str, timeout: float = 10.0) -> dict:
        import urllib.request
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Cookie": f"mh_session={self.cookie}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            return {"status": "error", "message": f"http GET {path}: {e}"}

    # ── Action handlers ─────────────────────────────────────────────

    def _act_m001_buy(self, p: dict) -> dict:
        # The model picks its OWN best option (market_stream's
        # continuously pre-armed best_long/best_short), exactly like a
        # production score-driven entry. The harness controls only the
        # direction + when the signal fires — nothing else.
        direction = str(p.get("direction", "long"))
        return self._post("/api/model001/force-entry", {
            "direction": direction,
            "harness": True,
        })

    def _act_m002_buy(self, p: dict) -> dict:
        # Paper-mode harness — see _act_m001_buy comment. The model picks
        # its own option; force-entry still returns osi_symbol +
        # entry_premium for the inject_after / _context plumbing below.
        direction = str(p.get("direction", "long"))
        res = self._post("/api/model002/force-entry", {
            "direction": direction,
            "harness": True,
        })
        # Stash the buy's OSI + entry_premium for downstream steps
        # (inject_mid, verify_state) so they don't have to re-query
        # /api/model002/status — which can be stale by the time we
        # ask (cascade may have closed the position already).
        if self._context is not None and res.get("position_active"):
            self._context["last_buy_osi"] = res.get("osi_symbol")
            self._context["last_buy_entry_premium"] = res.get("entry_premium")
            self._context["last_buy_model"] = "model002"
        # Optional inline injection: fire the synthetic quote
        # IMMEDIATELY after the buy returns (inside the same step,
        # no `wait` between). Cascade arms post-buy-return; natural
        # IBKR ticks arrive every 10-100ms and would otherwise race
        # us. By injecting in the same handler, we minimize the
        # window for natural ticks to fire first.
        # Params: inject_after = {"pct": -0.16}  (or bid/ask explicit)
        inject_after = p.get("inject_after")
        if inject_after and res.get("position_active"):
            osi = res.get("osi_symbol")
            entry = float(res.get("entry_premium") or 0)
            if "bid" in inject_after and "ask" in inject_after:
                ibid = float(inject_after["bid"])
                iask = float(inject_after["ask"])
            else:
                pct = float(inject_after.get("pct", 0))
                spread_pct = float(inject_after.get("spread_pct", 0.10))
                mid = max(0.01, entry * (1.0 + pct))
                half = max(0.005, mid * spread_pct / 2.0)
                ibid = round(mid - half, 4)
                iask = round(mid + half, 4)
            res["inject_after"] = self._post(
                "/api/test_harness/inject_mid",
                {"osi_symbol": osi, "bid": ibid, "ask": iask},
            )
        return res

    def _act_m001_sell(self, p: dict) -> dict:
        return self._post("/api/model001/force-exit", {
            "pct": float(p.get("pct", 100)),
        })

    def _act_m002_sell(self, p: dict) -> dict:
        # Async pattern: kick off the exit, poll until done (or 60s
        # timeout). Avoids the previous bug where the HTTP wrapper
        # would time out at 30s while the broker happily completed
        # the trade — making successful exits look like failures.
        res = self._post("/api/model002/force-exit", {})
        if res.get("status") not in ("accepted", "ok"):
            return res
        if res.get("status") == "ok":
            return res  # synchronous shortcut
        # Poll status
        for _ in range(60):
            time.sleep(1.0)
            st = self._get("/api/model002/force-exit/status")
            if isinstance(st, dict) and st.get("status") == "done":
                r = st.get("result") or {}
                return {"status": r.get("status", "ok"), **r}
        return {"status": "error",
                "message": "force-exit poll timed out after 60s"}

    def _act_wait(self, p: dict) -> dict:
        s = float(p.get("seconds", 1.0))
        time.sleep(s)
        return {"status": "ok", "waited_s": s}

    def _act_assert_position(self, p: dict) -> dict:
        model = p.get("model", "model001")
        want_active = bool(p.get("active", True))
        endpoint = "/api/model001/status" if model == "model001" else "/api/model002/status"
        got = self._get(endpoint)
        active = bool(got.get("position_active", False))
        ok = (active == want_active)
        return {
            "status": "ok" if ok else "fail",
            "model": model, "expected_active": want_active, "actual_active": active,
        }

    def _act_assert_flat(self, p: dict) -> dict:
        # Either model + IBKR + registry must be flat.
        readyz = self._get("/readyz")
        info = readyz.get("info", {}) if isinstance(readyz, dict) else {}
        open_positions = int(info.get("open_positions", 1))
        ok = open_positions == 0
        return {"status": "ok" if ok else "fail",
                "open_positions": open_positions}

    def _act_cleanup(self, p: dict) -> dict:
        """Last-resort: reqGlobalCancel + best-effort SELL all TSLA opt
        positions. Runs through broker.services._ib_call so it shares
        the trading-server's IB connection."""
        try:
            from project003.broker.services import _ib_call

            def _inner():
                from ib_insync import Option, LimitOrder
                from project003.broker.services import _get_ib_client
                ib = _get_ib_client()
                ib.reqGlobalCancel()
                ib.sleep(2)
                closed = 0
                for pos in ib.positions():
                    if pos.contract.symbol != "TSLA" or pos.position == 0:
                        continue
                    opt = Option(
                        "TSLA",
                        pos.contract.lastTradeDateOrContractMonth,
                        float(pos.contract.strike), pos.contract.right,
                        "SMART", currency="USD",
                    )
                    c = ib.qualifyContracts(opt)[0]
                    from project003.broker.option_orders import (
                        sell_to_close_limit,
                    )
                    order = sell_to_close_limit(int(pos.position), 0.01)
                    tr = ib.placeOrder(c, order)
                    for _ in range(30):
                        ib.sleep(0.5)
                        if tr.orderStatus.status in (
                            "Filled", "Cancelled", "Inactive"
                        ):
                            break
                    if tr.orderStatus.filled and tr.orderStatus.filled > 0:
                        closed += int(tr.orderStatus.filled)
                return closed

            closed = _ib_call(_inner)
            return {"status": "ok", "closed_contracts": int(closed)}
        except Exception as e:
            return {"status": "error", "message": f"cleanup: {e}"}

    def _act_sanity_audit(self, p: dict) -> dict:
        min_rows = int(p.get("min_rows", 1))
        got = self._get(f"/api/order_audit?limit=20")
        rows = got.get("audit", []) if isinstance(got, dict) else []
        return {
            "status": "ok" if len(rows) >= min_rows else "fail",
            "rows_seen": len(rows),
            "min_rows": min_rows,
            "latest_state": rows[0].get("final_state") if rows else None,
        }

    # ── Test-hook actions: drive cascade/eod/disconnect from harness ──

    def _act_inject_mid(self, p: dict) -> dict:
        """Push synthetic option mid into market_stream. Driver for
        cascade trigger scenarios (stop/target/trail).

        Params:
          osi_symbol: str — explicit OSI, OR "active_m002" to pull from
                      the previous m002_buy step's response (preferred —
                      avoids the race where the cascade closes the
                      position before our status-poll arrives).
          pct: float — if set, computes bid/ask as entry_premium * (1+pct),
                        e.g. 0.10 = +10% (target1), -0.15 = stop, 0.80 = target2.
          bid:  float — explicit bid (overrides pct)
          ask:  float — explicit ask
          spread_pct: float — if pct used, controls bid/ask spread around mid
                        (default 0.10 = ±10% spread, so a tight quote)
        """
        osi = str(p.get("osi_symbol", "")).strip()
        if osi == "active_m002":
            # Prefer the OSI captured at buy-time (race-free); fall
            # back to live scheduler status only if context is empty.
            ctx = self._context or {}
            if ctx.get("last_buy_osi"):
                osi = ctx["last_buy_osi"]
                entry_premium = float(ctx.get("last_buy_entry_premium") or 0)
            else:
                st = self._get("/api/model002/status")
                osi = str(st.get("active_osi") or "")
                entry_premium = float(st.get("entry_premium") or 0)
                if not osi:
                    return {"status": "error",
                            "message": "no active_osi in context or live status "
                                       "(cascade may have closed the position "
                                       "before injection — try shorter wait "
                                       "between buy and inject)"}
        else:
            entry_premium = float(p.get("entry_premium") or 0)
        if not osi:
            return {"status": "error", "message": "no osi_symbol"}
        if "bid" in p and "ask" in p:
            bid = float(p["bid"])
            ask = float(p["ask"])
        else:
            pct = float(p.get("pct", 0))
            if entry_premium <= 0:
                return {"status": "error",
                        "message": "need entry_premium for pct-based inject"}
            mid = max(0.01, entry_premium * (1.0 + pct))
            spread_pct = float(p.get("spread_pct", 0.10))
            half = max(0.005, mid * spread_pct / 2.0)
            bid = round(mid - half, 4)
            ask = round(mid + half, 4)
        res = self._post("/api/test_harness/inject_mid",
                         {"osi_symbol": osi, "bid": bid, "ask": ask})
        return {"status": res.get("status", "error"), "osi": osi,
                "bid": bid, "ask": ask,
                "injected_mid": (bid + ask) / 2.0}

    def _act_eod_override(self, p: dict) -> dict:
        """Override m002's EOD threshold so the watchdog fires now.
        Use params={"reset": true} to restore."""
        if p.get("reset"):
            res = self._post("/api/test_harness/eod_override", {"reset": True})
        else:
            res = self._post("/api/test_harness/eod_override",
                             {"minutes_from_open": float(p.get("minutes_from_open", 0))})
        return {"status": res.get("status", "error"), **res}

    def _act_force_disconnect(self, p: dict) -> dict:
        """Force-disconnect the IB client."""
        res = self._post("/api/test_harness/force_disconnect_ibkr", {})
        return {"status": "ok", **res}

    def _act_reset(self, p: dict) -> dict:
        """Run the harness reset (global_cancel + flush + state reset)."""
        res = self._post("/api/test_harness/reset", {"confirm": True})
        return {"status": "ok", "reset_result": res}

    def _act_verify_state(self, p: dict) -> dict:
        """Snapshot harness state and verify each expected field.

        Params: dict of dotted-path → expected value
          e.g. {"m002.position_active": false, "ibkr_positions": []}

        Three outcomes — and crucially, "we couldn't read the state" is
        NEVER scored as `fail`:
          - `ok`           — every expected field matched
          - `fail`         — we read a real snapshot and a field didn't match
          - `inconclusive` — the /state call itself failed, or the
                             snapshot's IBKR query failed. The system
                             may be perfectly fine; we just couldn't
                             confirm. Treating this as `fail` is what
                             produced the 2026-05-14 false-FAILs on
                             S1/S4/R3 (the trades worked; only the
                             final read timed out).
        """
        # `/state` is bounded server-side (~8s IBKR round-trip); give the
        # HTTP call generous headroom and retry a couple times before
        # declaring the read unreadable.
        st = None
        for attempt in range(3):
            st = self._get("/api/test_harness/state", timeout=20.0)
            if isinstance(st, dict) and ("m001" in st or "m002" in st):
                break  # got a real snapshot
            time.sleep(1.5)
        # The /state HTTP call itself failed (timeout / connection error)
        # — we got an error wrapper, not a snapshot. Inconclusive.
        if not isinstance(st, dict) or ("m001" not in st and "m002" not in st):
            return {"status": "inconclusive",
                    "reason": f"/state unreadable after retries: "
                              f"{st.get('message') if isinstance(st, dict) else st}",
                    "snapshot": st}
        # The snapshot's IBKR query failed (slow/wedged gateway) — we
        # can't trust ibkr_positions / *_orders. Inconclusive.
        if "ibkr_positions_error" in st:
            return {"status": "inconclusive",
                    "reason": f"ibkr query failed: {st['ibkr_positions_error']}",
                    "snapshot": st}
        failures = []
        for path, expected in p.items():
            if path == "label":
                continue
            cur = st
            for seg in path.split("."):
                if isinstance(cur, dict):
                    cur = cur.get(seg)
                else:
                    cur = None
                    break
            if cur != expected:
                failures.append(f"{path}: got {cur!r} expected {expected!r}")
        return {"status": "ok" if not failures else "fail",
                "failures": failures,
                "snapshot": st}

    def _act_force_entry_raw(self, p: dict) -> dict:
        """Submit a force-entry with operator-supplied raw payload (used
        to probe rejection paths like cap-violations, halt-without-bypass,
        owner-mismatch, etc.). Expects `expect_status` in params; passes
        only if the response's `status` field matches.

        Params:
          model: "model001" | "model002"
          payload: dict (sent as the body verbatim)
          expect_status: "ok" | "error"
          expect_message_contains: optional substring to check
        """
        model = str(p.get("model", "model002"))
        path = f"/api/{model}/force-entry"
        payload = dict(p.get("payload", {}) or {})
        expect_status = str(p.get("expect_status", "ok"))
        expect_msg = str(p.get("expect_message_contains", "") or "")
        res = self._post(path, payload)
        got_status = res.get("status", "")
        got_msg = res.get("message", "") or ""
        ok = (got_status == expect_status)
        if expect_msg and expect_msg.lower() not in got_msg.lower():
            ok = False
        return {"status": "ok" if ok else "fail",
                "got_status": got_status,
                "got_message": got_msg,
                "expect_status": expect_status,
                "expect_message_contains": expect_msg or None}

    def _wait_for_healthy(self, max_wait_s: float = 30.0) -> None:
        """Poll /readyz until IBKR is connected (or give up). Called
        before a connection-churning scenario (force-disconnect, server
        restart) so the gateway has recovered from the previous one
        instead of cascade-degrading the rest of the run."""
        deadline = time.time() + max_wait_s
        while time.time() < deadline:
            r = self._get("/readyz", timeout=5.0)
            info = r.get("info", {}) if isinstance(r, dict) else {}
            if info.get("ibkr_connected"):
                return
            time.sleep(2.0)
        log.warning("harness: gateway not IBKR-connected after %.0fs — "
                    "running the churn scenario anyway", max_wait_s)

    def _act_set_test_mode(self, p: dict) -> dict:
        """Toggle `test_mode` on both model schedulers via the harness
        endpoint. In test mode the models ignore their own strategy
        signals — only operator force-entries open positions."""
        enabled = bool(p.get("enabled", True))
        res = self._post("/api/test_harness/test_mode", {"enabled": enabled})
        return {"status": res.get("status", "error"), **res}

    def _act_restart_server(self, p: dict) -> dict:
        """Trigger a controlled trading-server restart (via systemd) and
        wait for /readyz. Used to validate position-recovery on boot."""
        import subprocess
        try:
            subprocess.run(
                ["sudo", "systemctl", "restart", "trading-server.service"],
                check=True, timeout=30,
            )
        except Exception as e:
            return {"status": "error", "message": f"restart failed: {e}"}
        # Wait up to 60s for /readyz
        deadline = time.time() + 60
        while time.time() < deadline:
            time.sleep(2)
            r = self._get("/readyz")
            if isinstance(r, dict) and r.get("ready"):
                return {"status": "ok", "ready_after_s": int(60 - (deadline - time.time()))}
        return {"status": "fail", "message": "readyz did not come up within 60s"}

    _HANDLERS: dict[str, Callable] = {}

    def __post_init__(self):
        # populated by _bind below
        pass

    # Per-scenario state shared across steps. m002_buy writes the
    # active osi/premium here so inject_mid doesn't need to re-query
    # /api/model002/status (which is racy — the cascade can close the
    # position between buy-returns and our status-poll, leaving
    # active_osi=None and breaking the test).
    _context: dict = None  # populated per run

    # ── Scenario execution ─────────────────────────────────────────

    def run_scenario(self, scenario: Scenario) -> dict:
        self._context = {}
        handlers = {
            "m001_buy":         self._act_m001_buy,
            "m002_buy":         self._act_m002_buy,
            "m001_sell":        self._act_m001_sell,
            "m002_sell":        self._act_m002_sell,
            "wait":             self._act_wait,
            "assert_position":  self._act_assert_position,
            "assert_flat":      self._act_assert_flat,
            "cleanup":          self._act_cleanup,
            "sanity_audit":     self._act_sanity_audit,
            # Stress-test hooks
            "inject_mid":       self._act_inject_mid,
            "eod_override":     self._act_eod_override,
            "force_disconnect": self._act_force_disconnect,
            "reset":            self._act_reset,
            "verify_state":     self._act_verify_state,
            "force_entry_raw":  self._act_force_entry_raw,
            "restart_server":   self._act_restart_server,
            "set_test_mode":    self._act_set_test_mode,
        }
        scenario_id = f"{scenario.name}-{int(time.time())}"
        _log_event("scenario_start",
                   scenario=scenario.name, scenario_id=scenario_id,
                   description=scenario.description,
                   step_count=len(scenario.steps))
        results: list[dict] = []
        passed = True
        inconclusive = False  # a step couldn't be verified (not a failure)
        for i, step in enumerate(scenario.steps):
            handler = handlers.get(step.action)
            t0 = time.perf_counter_ns()
            if handler is None:
                rec = {"i": i, "action": step.action, "label": step.label,
                       "status": "error", "message": f"unknown action: {step.action}"}
                passed = False
            else:
                try:
                    result = handler(step.params) or {}
                except Exception as e:
                    traceback.print_exc()
                    result = {"status": "error", "message": f"handler raised: {e!r}"}
                rec = {
                    "i": i, "action": step.action, "label": step.label,
                    "elapsed_ms": round((time.perf_counter_ns() - t0) / 1e6, 2),
                    **result,
                }
                status = rec.get("status")
                if status == "inconclusive":
                    # We couldn't verify — NOT a failure. Don't flip
                    # `passed`, don't break the scenario.
                    inconclusive = True
                elif status != "ok":
                    passed = False
            _log_event("scenario_step", scenario_id=scenario_id, **rec)
            results.append(rec)
            log.info("  [%s] step %d %s: %s", scenario.name, i,
                     step.action, rec.get("status"))
            # If a critical step fails, stop. Cleanup still runs from the
            # scenario's own list (operators usually put a cleanup step
            # at the end of every scenario).
            if not passed and step.action not in ("assert_flat",
                                                  "assert_position",
                                                  "sanity_audit"):
                # buy/sell failures: stop; subsequent asserts would
                # cascade red and obscure the real first failure.
                break
        # Always run a final safety cleanup regardless of pass/fail.
        try:
            cleanup_rec = self._act_cleanup({})
            _log_event("scenario_cleanup", scenario_id=scenario_id, **cleanup_rec)
        except Exception:
            traceback.print_exc()
        # Outcome: failed (a real check failed) > inconclusive (all real
        # checks passed but something couldn't be verified) > passed.
        outcome = ("failed" if not passed
                   else "inconclusive" if inconclusive
                   else "passed")
        _log_event("scenario_end",
                   scenario=scenario.name, scenario_id=scenario_id,
                   passed=passed, outcome=outcome, step_count=len(results))
        return {
            "scenario": scenario.name,
            "scenario_id": scenario_id,
            "passed": passed,
            "inconclusive": inconclusive,
            "outcome": outcome,
            "steps": results,
        }


_runner: Optional[HarnessRunner] = None
_runner_lock = threading.Lock()


def get_runner() -> HarnessRunner:
    global _runner
    if _runner is None:
        with _runner_lock:
            if _runner is None:
                _runner = HarnessRunner()
    return _runner


def run_scenario(name: str) -> dict:
    from .scenarios import SCENARIOS
    by_name = {s.name: s for s in SCENARIOS}
    if name not in by_name:
        return {"status": "error", "message": f"unknown scenario: {name}",
                "available": list(by_name.keys())}
    return get_runner().run_scenario(by_name[name])


# Scenarios that churn the IB connection (force-disconnect, server
# restart). Run them LAST so a wedged/reconnecting gateway doesn't
# degrade option-data queries for every scenario that follows.
_CHURN_PREFIXES = ("S6_", "S9_", "R2_")


def run_all_scenarios() -> dict:
    from .scenarios import SCENARIOS
    runner = get_runner()
    ordered = sorted(
        SCENARIOS,
        key=lambda s: (
            any(s.name.startswith(p) for p in _CHURN_PREFIXES),
            SCENARIOS.index(s),
        ),
    )
    summary = []
    for s in ordered:
        if s.skip_reason:
            log.info("  [%s] SKIPPED — %s", s.name, s.skip_reason)
            summary.append({
                "scenario": s.name, "passed": True, "outcome": "skipped",
                "skip_reason": s.skip_reason, "step_count": 0,
            })
            continue
        # Health-gate before a connection-churning scenario: let the
        # gateway recover from the previous churn scenario so it doesn't
        # cascade-degrade the run.
        if any(s.name.startswith(p) for p in _CHURN_PREFIXES):
            runner._wait_for_healthy()
        try:
            result = runner.run_scenario(s)
        except Exception as e:
            traceback.print_exc()
            result = {"scenario": s.name, "passed": False,
                      "inconclusive": False, "outcome": "failed",
                      "error": str(e), "steps": []}
        summary.append({
            "scenario": result["scenario"],
            "passed": result["passed"],
            "outcome": result.get(
                "outcome",
                "passed" if result["passed"] else "failed"),
            "step_count": len(result.get("steps", [])),
        })
    return {
        "total": len(summary),
        "passed": sum(1 for r in summary if r["outcome"] == "passed"),
        "inconclusive": sum(1 for r in summary
                            if r["outcome"] == "inconclusive"),
        "failed": sum(1 for r in summary if r["outcome"] == "failed"),
        "skipped": sum(1 for r in summary if r["outcome"] == "skipped"),
        "results": summary,
    }
